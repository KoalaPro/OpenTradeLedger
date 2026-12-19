"""Independent actuarial accounting engine for MEXC (`venue_id = 'mexc'`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
    VenueLedgerBundle,
)
from opentradeledger.adapters.mexc.executions import _build_mexc_closed_records
from opentradeledger.adapters.mexc.executions import mexc_principal_flow as mexc_principal_flow
from opentradeledger.adapters.mexc.stocks import _build_mexc_stock_section
from opentradeledger.adapters.transfer_valuation import PRICE_KEY
from opentradeledger.core.position_lifecycle import trade_daily_amounts
from opentradeledger.core.venue_primitives import (
    DEFAULT_CONTRACTS_MULTIPLIER,
    aggregate_trade_legs_decimal,
    build_spot_wallet_balances,
    build_venue_stock_perpetuals,
    clamp_reconcile_streams_to_target,
    dec,
    f2,
    fmt_bj,
    normalize_contract_symbol,
    normalize_internal_record_to_public_trade,
    spot_holdings_from_wallets,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


def extract_mexc_spot_prices(store: "LedgerStore") -> dict[str, float]:
    lb = store.venue_scope("mexc").get_kv("live_bundle", {}) or {}
    out: dict[str, float] = {}
    if isinstance(lb, dict) and isinstance(lb.get("spot_tickers"), dict):
        for sym, raw_px in (lb.get("spot_tickers") or {}).items():
            try:
                px = float(raw_px)
                if px > 0:
                    out[str(sym).strip().upper()] = px
            except (TypeError, ValueError):
                continue
    return out


def build_mexc_venue_ledger(
    store: "LedgerStore",
    meta: AdapterMeta,
    *,
    journals: Mapping[str, Mapping[str, Any]],
    now_s: float,
    global_spot_prices: Mapping[str, float] | None = None,
) -> VenueLedgerBundle | None:
    scope = store.venue_scope("mexc")
    mx_lb = scope.get_kv("live_bundle", None)
    pos_hist = scope.load_records("positions_history", desc=True)
    deals = scope.load_records("deals", desc=False)
    orders = scope.load_records("orders", desc=False)
    transfers = scope.load_records("transfers", desc=False)
    if not mx_lb and not pos_hist and not transfers:
        return None
    mx_lb = mx_lb if isinstance(mx_lb, dict) else {}

    mx_uid = str(mx_lb.get("refer_code") or "")
    mx_spot_tickers = {**(global_spot_prices or {}), **(mx_lb.get("spot_tickers") or {})}
    mx_contract_specs = scope.get_kv("contract_specs", {})

    mx_closed_records, mx_meta = _build_mexc_closed_records(
        mexc_positions_history=pos_hist,
        open_positions=mx_lb.get("futures_positions") or (),
        mexc_deals=deals,
        mexc_orders=orders,
        mexc_transfers=transfers,
        transfer_prices=scope.get_kv(PRICE_KEY, {}),
        mexc_contract_specs=mx_contract_specs,
        spot_tickers=mx_spot_tickers,
        journals=journals,
    )
    stock_bundle, mx_spot_stk_val, mx_iso_stk_eq, mx_stock_net_usd = _build_mexc_stock_section(mx_lb, transfers, meta)

    mx_futures_equity_usd = Decimal("0")
    mx_futures_available_usd = Decimal("0")
    mx_unrealized_usd = sum((dec(p.get("unrealized") or 0) for p in (mx_lb.get("futures_positions") or [])), Decimal("0"))
    mx_non_usdt_tokens_usd = Decimal("0")
    raw_spot_rows: list[tuple[str, float, float, str]] = []

    for fa_mx in mx_lb.get("futures_assets") or []:
        c_mx = str(fa_mx.get("currency") or "").upper()
        eq_mx = dec(fa_mx.get("equity") or fa_mx.get("cashBalance"))
        av_mx = dec(fa_mx.get("availableBalance") or eq_mx)
        if eq_mx <= 0 and av_mx <= 0:
            continue
        if c_mx in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
            mx_futures_equity_usd += eq_mx
            mx_futures_available_usd += av_mx
        else:
            px_mx = dec(mx_spot_tickers.get(c_mx)) or (mx_meta["avg_mx_fee_px"] if c_mx == "MX" else Decimal("0"))
            val_mx = eq_mx * px_mx
            mx_futures_equity_usd += val_mx
            mx_non_usdt_tokens_usd += val_mx

    mx_spot_equity_usd = Decimal("0")
    for sb_mx in mx_lb.get("spot_balances") or []:
        c_sm = str(sb_mx.get("asset") or "").upper()
        q_sm = dec(sb_mx.get("free")) + dec(sb_mx.get("locked"))
        if q_sm <= 0:
            continue
        raw_spot_rows.append((c_sm, float(q_sm), 0.0, "SPOT"))
        if c_sm in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
            mx_spot_equity_usd += q_sm
        else:
            px_sm = dec(mx_spot_tickers.get(c_sm)) or (mx_meta["avg_mx_fee_px"] if c_sm == "MX" else Decimal("0"))
            val_sm = q_sm * px_sm
            mx_spot_equity_usd += val_sm
            mx_non_usdt_tokens_usd += val_sm

    mx_non_usdt_tokens_usd = max(Decimal("0"), mx_non_usdt_tokens_usd - mx_spot_stk_val)
    mx_total_equity_usd = mx_futures_equity_usd + mx_spot_equity_usd + mx_iso_stk_eq
    has_mexc = bool(mx_uid or mx_total_equity_usd > 0 or mx_closed_records or transfers)
    if not has_mexc:
        return None

    mx_real_raw_sum = sum((dec(r.get("_raw_realized_net", r["realized_net_pnl_usd"])) for r in mx_closed_records), Decimal("0"))
    family = scope.get_kv("mexc_subaccounts", {}) or {}
    family_without_receipts = bool(family.get("accounts")) and not mx_meta["has_ext_flow"]
    if family_without_receipts:
        mx_principal_usd = Decimal("0")
    elif mx_meta["has_ext_flow"]:
        mx_principal_usd = mx_meta["ext_net_principal_usd"]
    else:
        mx_principal_usd = max(
            Decimal("0"),
            mx_total_equity_usd - mx_unrealized_usd - mx_real_raw_sum - mx_meta["contract_hold_earn_usd"] - mx_stock_net_usd,
        )

    mx_raw_closed_sum = sum((dec(r.pop("_raw_realized_net", r["realized_net_pnl_usd"])) for r in mx_closed_records), Decimal("0"))
    mx_book_sum_usd = sum((dec(r.pop("_raw_book_pnl", r["gate_book_pnl_usd"])) for r in mx_closed_records), Decimal("0"))
    mx_manual_reb_usd = sum((dec(r.pop("_raw_settled_rebate", r["settled_rebate_usd"])) for r in mx_closed_records), Decimal("0"))
    mx_saved_total_usd = mx_meta["mx_discount_saved_usd"]
    mx_futures_net_usd = mx_raw_closed_sum + mx_unrealized_usd + mx_meta["kickback_rebate_usd"]

    use_equity_difference = not family_without_receipts and not mx_meta["unpriced_assets"] and (
        mx_total_equity_usd > 0 or mx_principal_usd != 0 or mx_meta["has_ext_flow"]
    )
    if use_equity_difference:
        mx_net_pnl_usd = mx_total_equity_usd - mx_principal_usd
        mx_raw_adj_usd = mx_net_pnl_usd - (mx_futures_net_usd + mx_stock_net_usd + mx_non_usdt_tokens_usd)
    else:
        mx_net_pnl_usd = mx_futures_net_usd + mx_stock_net_usd + mx_meta["contract_hold_earn_usd"]
        mx_raw_adj_usd = mx_meta["contract_hold_earn_usd"]

    public_trades = [
        normalize_internal_record_to_public_trade(
            r,
            venue_id="mexc",
            venue_name=meta.display_name,
            venue_name_zh=meta.display_name_zh,
            color_token=meta.color_token,
        )
        for r in mx_closed_records
    ]
    stock_bundle.perpetuals = build_venue_stock_perpetuals(
        public_trades,
        venue_id="mexc",
        venue_name=meta.display_name,
        venue_name_zh=meta.display_name_zh,
    )

    open_positions: list[dict[str, Any]] = []
    for mxp in mx_lb.get("futures_positions") or []:
        mx_hv = abs(dec(mxp.get("holdVol")))
        if mx_hv <= 0:
            continue
        mx_c = normalize_contract_symbol(str(mxp.get("symbol") or ""))
        mx_cs = dec(((mx_contract_specs or {}).get(mx_c) or {}).get("contractSize"), "0") or DEFAULT_CONTRACTS_MULTIPLIER.get(mx_c, Decimal("1"))
        mx_qb = mx_hv * mx_cs
        is_sh_mx = int(float(mxp.get("positionType") or 1)) == 2
        en_px_mx = dec(mxp.get("openAvgPrice") or mxp.get("holdAvgPrice"))
        mk_px_mx = dec(mxp.get("fairPrice") or mxp.get("markPrice")) or en_px_mx
        lq_px_mx = dec(mxp.get("liquidatePrice"))
        unr_mx = dec(mxp.get("unrealized"))
        not_mx = f2(mx_qb * mk_px_mx, 2)
        upnl_2dp = f2(unr_mx, 2)
        try:
            lev = max(1.0, float(mxp.get("leverage") or 1.0))
        except (TypeError, ValueError):
            lev = 1.0
        uroi = round((upnl_2dp / (not_mx / lev)) * 100.0, 2) if not_mx > 0 else 0.0
        open_positions.append(
            {
                "venue_id": "mexc",
                "venue_name": meta.display_name,
                "color_token": meta.color_token,
                "symbol": mx_c,
                "side": "SHORT" if is_sh_mx else "LONG",
                "leverage": lev,
                "qty": f2(mx_qb, 6),
                "notional_usd": not_mx,
                "entry_price": f2(en_px_mx, 4),
                "mark_price": f2(mk_px_mx, 4),
                "liq_price": f2(lq_px_mx, 4),
                "unrealized_pnl_usd": upnl_2dp,
                "unrealized_roi_pct": uroi,
                "has_stop_order": False,
            }
        )

    eq_2dp = f2(mx_total_equity_usd, 2)
    prin_2dp = f2(mx_principal_usd, 2)
    pnl_2dp = round(eq_2dp - prin_2dp, 2) if use_equity_difference else f2(mx_net_pnl_usd, 2)

    reconcile_streams: list[dict[str, Any]] = [
        {
            "key": "mexc_futures",
            "title_zh": "MEXC 合约实收净盈亏",
            "label_zh": "MEXC 合约实收净盈亏",
            "detail_zh": (f"MEXC {len(mx_closed_records)} 笔平仓及浮盈 {(mx_book_sum_usd + mx_unrealized_usd):+.2f} U，"
                          f"点数抵扣 {mx_manual_reb_usd:+.2f} U，账户返佣 {mx_meta['kickback_rebate_usd']:+.2f} U，"
                          f"手续费已含 MX 折扣 {mx_saved_total_usd:.2f} U"),
            "detail": (f"{len(mx_closed_records)} closed trades plus open PnL {(mx_book_sum_usd + mx_unrealized_usd):+.2f} U, "
                       f"point fee offsets {mx_manual_reb_usd:+.2f} U, wallet rebates {mx_meta['kickback_rebate_usd']:+.2f} U. "
                       f"Fees include {mx_saved_total_usd:.2f} U in MX discounts."),
            "amount_usd": f2(mx_futures_net_usd, 2),
        }
    ]
    if abs(mx_stock_net_usd) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "mexc_stock",
                "title_zh": "MEXC 美股与代币净损益",
                "label_zh": "MEXC 美股与代币净损益",
                "detail_zh": f"MEXC 美股与 1:1 代币净损益 {mx_stock_net_usd:+.2f} U",
                "amount_usd": f2(mx_stock_net_usd, 2),
            }
        )
    mx_rem_adj = mx_raw_adj_usd + mx_non_usdt_tokens_usd
    if abs(mx_rem_adj) >= Decimal("0.01") or mx_meta["contract_hold_earn_usd"] > 0:
        reconcile_streams.append(
            {
                "key": "mexc_other_net",
                "title_zh": "MEXC 持币生息、赠金及未归因净值变动",
                "label_zh": "MEXC 持币生息、赠金及未归因净值变动",
                "detail_zh": (
                    f"已识别合约持币生息 {mx_meta['contract_hold_earn_usd']:+.2f} U，"
                    f"其余 {mx_rem_adj - mx_meta['contract_hold_earn_usd']:+.2f} U 尚未归因。"
                    "现货充提历史的可查范围会影响这一差额。"
                ),
                "amount_usd": f2(mx_rem_adj, 2),
            }
        )
    reconcile_streams = clamp_reconcile_streams_to_target(
        reconcile_streams,
        pnl_2dp,
        fallback_key="mexc_other_net",
        fallback_label_zh="MEXC 账户净值变动",
        fallback_detail_zh="现货与合约账户净值变动",
    )

    today_bj_str = fmt_bj(now_s, "%Y-%m-%d")
    mx_first_day = min((r["close_date_bj"] for r in mx_closed_records if r.get("close_date_bj")), default=today_bj_str)
    daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for mx_r in mx_closed_records:
        for day, amount in trade_daily_amounts(mx_r, dec(mx_r["realized_net_pnl_usd"])).items():
            daily_pnl[day] += amount
            daily_comp[day]["mexc_futures"] += amount
    if mx_unrealized_usd != 0:
        daily_pnl[today_bj_str] += mx_unrealized_usd
        daily_comp[today_bj_str]["mexc_futures"] += mx_unrealized_usd
    if mx_stock_net_usd != 0:
        daily_pnl[mx_first_day] += mx_stock_net_usd
        daily_comp[mx_first_day]["mexc_stock"] += mx_stock_net_usd
    for d_ch, v_ch in mx_meta["daily_contract_hold"].items():
        daily_pnl[d_ch] += v_ch
        daily_comp[d_ch]["mexc_other_net"] += v_ch
    rem_after_ch = mx_rem_adj - mx_meta["contract_hold_earn_usd"]
    if rem_after_ch != 0:
        daily_pnl[mx_first_day] += rem_after_ch
        daily_comp[mx_first_day]["mexc_other_net"] += rem_after_ch

    px_float_map = {**(global_spot_prices or {}), **extract_mexc_spot_prices(store)}
    wallet_balances = build_spot_wallet_balances(
        raw_spot_rows,
        venue_id="mexc",
        venue_name=meta.display_name,
        color_token=meta.color_token,
        spot_prices=px_float_map,
        excluded_symbols={h["symbol"] for h in stock_bundle.holdings},
    )

    mx_all_agg = aggregate_trade_legs_decimal(public_trades)
    mx_offset_rate = mx_all_agg["tot_reb"] / mx_all_agg["g_fee"] * Decimal("100") if mx_all_agg["g_fee"] > 0 else Decimal("0")

    return VenueLedgerBundle(
        venue_id="mexc",
        exchange_card={
            "venue_id": "mexc",
            "display_name": meta.display_name,
            "display_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "connected": True,
            "equity_usd": eq_2dp,
            "net_principal_usd": prin_2dp,
            # The spot API only exposes the most recent 90 days. Local rows
            # beyond that window survive syncs, but cannot establish lifetime coverage.
            "net_principal_incomplete": True,
            "net_principal_basis": None if family_without_receipts else (
                "observed_transfers" if mx_meta["has_ext_flow"] else "equity_estimate"
            ),
            "net_principal_unpriced_assets": mx_meta["unpriced_assets"],
            "net_pnl_usd": pnl_2dp,
            "futures_equity_usd": f2(mx_futures_equity_usd, 2),
            "available_margin_usd": f2(mx_futures_available_usd, 2),
            "trade_count": len(public_trades),
            "rebate_rate_pct": f2(mx_offset_rate, 1),
            "discount_rate_pct": f2(mx_meta["mx_live_discount_pct"], 1),
            "capabilities": meta.capabilities.model_dump(),
        },
        trades=public_trades,
        open_positions=open_positions,
        spot_holdings=spot_holdings_from_wallets(wallet_balances),
        spot_wallet_balances=wallet_balances,
        reconcile_streams=reconcile_streams,
        daily_pnl=dict(daily_pnl),
        daily_components={d: dict(c) for d, c in daily_comp.items()},
        copy_trading=VenueCopyBundle(),
        stocks=stock_bundle,
        fee_context={"mx_live_discount_pct": mx_meta["mx_live_discount_pct"],
                     "_rebate_cash": {"USD": mx_meta["kickback_rebate_usd"]}},
    )


def build_mexc_fee_matrix_row(
    bundle: VenueLedgerBundle,
    range_trades: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    ex = bundle.exchange_card
    mx_all = aggregate_trade_legs_decimal(range_trades)
    mx_m_gross_bps = (mx_all["m_fee"] / mx_all["m_not"] * Decimal("10000")) if mx_all["m_not"] > 0 else Decimal("0")
    mx_t_gross_bps = (mx_all["t_fee"] / mx_all["t_not"] * Decimal("10000")) if mx_all["t_not"] > 0 else Decimal("0")
    mx_t_net_bps = (mx_all["t_net"] / mx_all["t_not"] * Decimal("10000")) if mx_all["t_not"] > 0 else Decimal("0")
    mx_m_net_rate = (mx_all["m_net"] / mx_all["m_not"]) if mx_all["m_not"] > 0 else Decimal("0")
    mx_savings = max(Decimal("0"), mx_all["t_net"] - mx_all["t_not"] * mx_m_net_rate) if mx_all["m_not"] > 0 else Decimal("0")
    mx_base_before_disc = mx_all["g_fee"] + mx_all["disc_saved"]
    mx_combined_relief_pct = (
        ((mx_all["disc_saved"] + mx_all["tot_reb"]) / mx_base_before_disc * Decimal("100"))
        if mx_base_before_disc > 0
        else Decimal("0")
    )
    m_gross_f = f2(mx_m_gross_bps, 2)
    comb_f = f2(mx_combined_relief_pct, 1)

    blended_gross_bps = (mx_all["g_fee"] / mx_all["tot_not"] * Decimal("10000")) if mx_all["tot_not"] > 0 else Decimal("0")
    blended_net_bps = (max(Decimal("0"), mx_all["tot_net"]) / mx_all["tot_not"] * Decimal("10000")) if mx_all["tot_not"] > 0 else Decimal("0")

    return {
        "venue_id": "mexc",
        "display_name": ex["display_name"],
        "display_name_zh": ex["display_name_zh"],
        "color_token": ex["color_token"],
        "trade_count": len(range_trades),
        "maker_gross_bps": m_gross_f,
        "maker_net_bps": f2(mx_m_net_rate * Decimal("10000"), 2),
        "taker_gross_bps": f2(mx_t_gross_bps, 2),
        "taker_net_bps": f2(mx_t_net_bps, 2),
        "maker_bps_known": bool(mx_all["m_not"] > 0),
        "taker_bps_known": bool(mx_all["t_not"] > 0),
        "blended_gross_bps": f2(blended_gross_bps, 2),
        "blended_net_bps": f2(blended_net_bps, 2),
        "gross_fee_usd": f2(mx_all["g_fee"], 2),
        "discount_saved_usd": f2(mx_all["disc_saved"], 2),
        "discount_label": "MX" if mx_all["disc_saved"] else "",
        "rebate_usd": f2(mx_all["tot_reb"], 2),
        "rebate_pct": f2(mx_all["tot_reb"] / mx_all["g_fee"] * Decimal("100"), 1) if mx_all["g_fee"] > 0 else 0,
        "net_fee_usd": f2(mx_all["tot_net"], 2),
        "combined_relief_pct": comb_f,
        "potential_maker_savings_usd": f2(mx_savings, 2),
    }
