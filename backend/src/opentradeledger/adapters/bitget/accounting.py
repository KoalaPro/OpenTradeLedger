"""Independent actuarial accounting engine for Bitget (`venue_id = 'bitget'`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.bitget.balances import funding_units
from opentradeledger.adapters.earn import earn_rows
from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueLedgerBundle,
)
from opentradeledger.adapters.bitget.copy_trading import _build_copy_statement, _copy_funding_activity
from opentradeledger.adapters.bitget.executions import (
    BG_PENDING_REBATE_WINDOW_SEC as BG_PENDING_REBATE_WINDOW_SEC,
)
from opentradeledger.adapters.bitget.executions import _build_bitget_closed_records
from opentradeledger.adapters.bitget.executions import bitget_principal_flows as bitget_principal_flows
from opentradeledger.adapters.bitget.stock_flows import (
    cash_receipts,
    native_cash_rows,
    stock_fills,
    token_cash_rows,
    token_movements,
)
from opentradeledger.adapters.bitget.stocks import _build_bitget_stock_section
from opentradeledger.adapters.family_read import verified_peers
from opentradeledger.adapters.transfer_valuation import PRICE_KEY
from opentradeledger.core.position_lifecycle import trade_daily_amounts
from opentradeledger.core.venue_primitives import (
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


def _available_amount(account: Mapping[str, Any], *fields: str) -> Decimal | None:
    for field in fields:
        value = account.get(field)
        if value not in (None, ""):
            return dec(value)
    return None


def bitget_uta_equity(assets: Any) -> Decimal:
    """Read the supported aggregate or per-account representation, preserving explicit zero."""
    rows = assets if isinstance(assets, list) else [assets]
    total = Decimal("0")
    for row in rows:
        if isinstance(row, Mapping):
            for field in ("accountEquity", "usdtEquity", "totalEquity", "equity"):
                if row.get(field) not in (None, ""):
                    total += dec(row[field])
                    break
    return total


def bitget_classic_equity(live: Mapping[str, Any]) -> Decimal:
    balances = live.get("classic_balances") or []
    if balances:
        return sum((dec(row.get("usdtBalance")) for row in balances), Decimal(0))
    return sum((dec(row.get("usdtEquity") or row.get("accountEquity"))
                for row in live.get("futures_accounts") or []), Decimal(0))


def extract_bitget_spot_prices(store: "LedgerStore") -> dict[str, float]:
    lb = store.venue_scope("bitget").get_kv("live_bundle", {}) or {}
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


def build_bitget_venue_ledger(
    store: "LedgerStore",
    meta: AdapterMeta,
    *,
    journals: Mapping[str, Mapping[str, Any]],
    now_s: float,
    global_spot_prices: Mapping[str, float] | None = None,
) -> VenueLedgerBundle | None:
    scope = store.venue_scope("bitget")
    bg_lb = scope.get_kv("live_bundle", None)
    pos_hist = scope.load_records("positions_history", desc=True)
    fills = scope.load_records("fills", desc=False)
    orders = scope.load_records("orders", desc=False)
    bills = scope.load_records("bills", desc=False)
    archived_stock_fills = scope.load_records("stock_token_fills")
    archived_stock_cash = scope.load_records("stockplus_cashflows")
    if not any((bg_lb, pos_hist, bills, archived_stock_fills, archived_stock_cash)):
        return None
    bg_lb = bg_lb if isinstance(bg_lb, dict) else {}

    coverage = scope.get_kv("transfer_history_v1", {})
    bg_uid = str(bg_lb.get("uid") or "")
    bg_spot_tickers = bg_lb.get("spot_tickers") or {}
    bg_fee_rates = scope.get_kv("fee_rates", {})
    bg_observed_leverages = scope.get_kv("observed_leverages", [])

    bg_closed_records, bg_meta = _build_bitget_closed_records(
        bitget_positions_history=pos_hist,
        open_positions=bg_lb.get("futures_positions") or (),
        bitget_fills=fills,
        bitget_orders=orders,
        bitget_bills=bills,
        peer_uids=verified_peers(store, "bitget"),
        transfer_prices=scope.get_kv(PRICE_KEY, {}),
        bitget_fee_rates=bg_fee_rates,
        spot_tickers=bg_spot_tickers,
        observed_leverages=bg_observed_leverages if isinstance(bg_observed_leverages, list) else (),
        journals=journals,
        now_f=now_s,
    )
    copy_activity = _copy_funding_activity(bills, meta, scope.get_kv(PRICE_KEY, {}))

    stock_bundle, bg_spot_stk_val, bg_iso_stk_eq, bg_stock_net_usd = _build_bitget_stock_section(bg_lb, meta)
    stock_bundle.cash_ledger.extend(native_cash_rows(meta, [
        *archived_stock_cash,
        *cash_receipts((bg_lb.get("stock_bundle") or {}).get("stockplus_cashflows") or []),
    ]))
    stock_bundle.cash_ledger.extend(token_cash_rows(meta, [
        *archived_stock_fills, *stock_fills(bg_lb),
    ]))
    stock_bundle.cash_ledger.extend(token_movements(meta, bills))

    bg_uta_equity_usd = Decimal("0")
    bg_futures_available_usd = Decimal("0")
    bg_unrealized_usd = sum(
        (dec(p.get("unrealizedPL") or p.get("unrealisedPnl") or 0) for p in (bg_lb.get("futures_positions") or [])),
        Decimal("0"),
    )
    bg_non_usdt_tokens_usd = Decimal("0")
    raw_spot_rows: list[tuple[str, float, float, str]] = []
    uta_assets = bg_lb.get("uta_assets")
    if isinstance(uta_assets, Mapping) and uta_assets:
        bg_uta_equity_usd = bitget_uta_equity(uta_assets)
        uta_available = _available_amount(uta_assets, "available", "usdtAvailable")
        bg_futures_available_usd = uta_available if uta_available is not None else bg_uta_equity_usd
        assets_arr = uta_assets.get("assets") or uta_assets.get("list") or []
        if isinstance(assets_arr, list):
            for ca in assets_arr:
                c_nm = str(ca.get("coin") or "").upper()
                q_c = float(ca.get("equity") or ca.get("balance") or ca.get("available") or 0.0)
                raw_spot_rows.append((c_nm, q_c, float(ca.get("usdtEquity") or 0.0), "UTA"))
                if bg_uta_equity_usd == 0:
                    eq_v = dec(ca.get("usdtEquity") or ca.get("equity"))
                    if c_nm in ("USDT", "USDC", "USD1", "USD"):
                        bg_uta_equity_usd += eq_v
                        if uta_available is None:
                            coin_available = _available_amount(ca, "available")
                            bg_futures_available_usd += coin_available if coin_available is not None else eq_v
                    else:
                        px_c = dec(bg_spot_tickers.get(c_nm), "1" if eq_v > 0 and ca.get("usdtEquity") else "0")
                        val_c = dec(ca.get("usdtEquity")) or (dec(ca.get("equity")) * px_c)
                        bg_uta_equity_usd += val_c
                        bg_non_usdt_tokens_usd += val_c
    elif isinstance(uta_assets, list):
        bg_uta_equity_usd = bitget_uta_equity(uta_assets)
        for asset in uta_assets:
            symbol = str(asset.get("coin") or "").upper()
            units = dec(asset.get("equity") or asset.get("balance") or asset.get("available"))
            raw_spot_rows.append((symbol, float(units), float(dec(asset.get("usdtEquity"))), "UTA"))
    else:
        # These token quantities break down the existing classic account total.
        # Do not add their USD values again to equity or reconciliation streams.
        for asset in bg_lb.get("spot_assets") or []:
            if not isinstance(asset, Mapping):
                continue
            qty = sum((dec(asset.get(k)) for k in ("available", "frozen", "locked")), Decimal("0"))
            raw_spot_rows.append((str(asset.get("coin") or ""), float(qty), 0.0, "SPOT"))
        # Simple Earn is a breakdown of the classic all-account balance.
        raw_spot_rows.extend(earn_rows(bg_lb, bg_spot_tickers))
        bg_uta_equity_usd = bitget_classic_equity(bg_lb)
        for fa_bg in bg_lb.get("futures_accounts") or []:
            available = _available_amount(fa_bg, "available", "crossedMaxAvailable")
            if available is not None:
                bg_futures_available_usd += available

    bg_funding_usd = Decimal("0")
    for fa_row in bg_lb.get("funding_assets") or []:
        c_f = str(fa_row.get("coin") or "").upper()
        q_f = funding_units(fa_row)
        if q_f <= 0:
            continue
        raw_spot_rows.append((c_f, float(q_f), 0.0, "FUNDING"))
        if c_f in ("USDT", "USDC", "FDUSD", "USD1", "USD"):
            bg_funding_usd += q_f
        else:
            val_f = q_f * dec(bg_spot_tickers.get(c_f))
            bg_funding_usd += val_f
            bg_non_usdt_tokens_usd += val_f

    bg_non_usdt_tokens_usd = max(Decimal("0"), bg_non_usdt_tokens_usd - bg_spot_stk_val)
    bg_total_equity_usd = bg_uta_equity_usd + bg_funding_usd + bg_iso_stk_eq
    has_bitget = bool(bg_uid or bg_total_equity_usd > 0 or bg_closed_records or bills or stock_bundle.cash_ledger)
    if not has_bitget:
        return None

    bg_book_raw_sum = sum((dec(r.get("_raw_book_pnl", r["gate_book_pnl_usd"])) for r in bg_closed_records), Decimal("0"))
    family = scope.get_kv("bitget_subaccounts", {}) or {}
    family_evidence = bool(family.get("accounts") or scope.get_kv("account_role") == "subaccount"
                           or scope.count_records("bitget_subaccount_transfers"))
    estimate_principal = not family_evidence and not bg_meta["has_ext_flow"]
    if not estimate_principal:
        bg_principal_usd = bg_meta["ext_net_principal_usd"]
    else:
        bg_principal_usd = max(
            Decimal("0"),
            bg_total_equity_usd - bg_unrealized_usd - bg_book_raw_sum - bg_meta["total_rebate_pool_usd"] - bg_stock_net_usd,
        )

    # Portfolio cash uses the receiving account's own ledger. Per-trade allocations are descriptive.
    bg_futures_book_usd = bg_book_raw_sum + bg_unrealized_usd
    bg_wallet_rebates = bg_meta["total_rebate_pool_usd"]
    reconcile_to_equity = bg_meta["has_ext_flow"] or (estimate_principal and (bg_total_equity_usd > 0 or bg_principal_usd != 0))
    if reconcile_to_equity:
        bg_net_pnl_usd = bg_total_equity_usd - bg_principal_usd
        bg_raw_adj_usd = bg_net_pnl_usd - (bg_futures_book_usd + bg_wallet_rebates + bg_stock_net_usd + bg_non_usdt_tokens_usd)
    else:
        bg_net_pnl_usd = bg_futures_book_usd + bg_wallet_rebates + bg_stock_net_usd
        bg_raw_adj_usd = Decimal("0")

    public_trades = [
        normalize_internal_record_to_public_trade(
            r,
            venue_id="bitget",
            venue_name=meta.display_name,
            venue_name_zh=meta.display_name_zh,
            color_token=meta.color_token,
        )
        for r in bg_closed_records
    ]
    stock_bundle.perpetuals = build_venue_stock_perpetuals(
        public_trades,
        venue_id="bitget",
        venue_name=meta.display_name,
        venue_name_zh=meta.display_name_zh,
    )

    open_positions: list[dict[str, Any]] = []
    for bgp in bg_lb.get("futures_positions") or []:
        bg_q = abs(dec(bgp.get("total") or bgp.get("size") or bgp.get("pos")))
        if bg_q == 0:
            continue
        bg_c = normalize_contract_symbol(str(bgp.get("symbol") or ""))
        h_side = str(bgp.get("holdSide") or bgp.get("posSide") or "long").lower()
        is_sh_bg = "short" in h_side
        en_px_bg = dec(bgp.get("openPriceAvg") or bgp.get("avgPrice"))
        mk_px_bg = dec(bgp.get("markPrice")) or en_px_bg
        lq_px_bg = dec(bgp.get("liquidationPrice"))
        unr_bg = dec(bgp.get("unrealizedPL") or bgp.get("unrealisedPnl"))
        not_bg = f2(bg_q * mk_px_bg, 2)
        upnl_2dp = f2(unr_bg, 2)
        try:
            lev = max(1.0, float(bgp.get("leverage") or 1.0))
        except (TypeError, ValueError):
            lev = 1.0
        uroi = round((upnl_2dp / (not_bg / lev)) * 100.0, 2) if not_bg > 0 else 0.0
        open_positions.append(
            {
                "venue_id": "bitget",
                "venue_name": meta.display_name,
                "color_token": meta.color_token,
                "symbol": bg_c,
                "side": "SHORT" if is_sh_bg else "LONG",
                "leverage": lev,
                "qty": f2(bg_q, 6),
                "notional_usd": not_bg,
                "entry_price": f2(en_px_bg, 4),
                "mark_price": f2(mk_px_bg, 4),
                "liq_price": f2(lq_px_bg, 4),
                "unrealized_pnl_usd": upnl_2dp,
                "unrealized_roi_pct": uroi,
                "has_stop_order": dec(bgp.get("stopLoss")) > 0,
            }
        )

    eq_2dp = f2(bg_total_equity_usd, 2)
    prin_2dp = f2(bg_principal_usd, 2)
    pnl_2dp = round(eq_2dp - prin_2dp, 2) if reconcile_to_equity else f2(bg_net_pnl_usd, 2)

    reconcile_streams: list[dict[str, Any]] = [
        {
            "key": "bitget_futures",
            "label": "Bitget Futures Book PnL",
            "label_zh": "Bitget 合约账面盈亏",
            "detail_zh": f"Bitget {len(bg_closed_records)} 笔平仓结算 {bg_book_raw_sum:+.2f} U，持仓浮盈 {bg_unrealized_usd:+.2f} U",
            "detail": f"{len(bg_closed_records)} closed trades {bg_book_raw_sum:+.2f} U, open positions {bg_unrealized_usd:+.2f} U",
            "amount_usd": f2(bg_futures_book_usd, 2),
        }
    ]
    if bg_wallet_rebates > 0:
        reconcile_streams.insert(0, {
            "key": "bitget_account_rebates",
            "label": "Bitget Wallet Rebates Received",
            "label_zh": "Bitget 钱包实收返佣",
            "detail": "Wallet rebates on their posting dates, including amounts allocated across trades.",
            "detail_zh": "按钱包入账日期统计，包含已经分摊到交易的金额。",
            "amount_usd": f2(bg_wallet_rebates, 2),
        })
    if abs(bg_stock_net_usd) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "bitget_stock",
                "title_zh": "Bitget 美股与 rStock 净损益",
                "label_zh": "Bitget 美股与 rStock 净损益",
                "detail_zh": f"Stock+ 与 1:1 美股代币净损益 {bg_stock_net_usd:+.2f} U",
                "amount_usd": f2(bg_stock_net_usd, 2),
            }
        )
    bg_rem_adj = bg_raw_adj_usd + bg_non_usdt_tokens_usd
    if abs(bg_rem_adj) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "bitget_other_net",
                "label": "Bitget Other Equity Changes",
                "label_zh": "Bitget 其他净值变动",
                "detail": "Remaining equity change after futures, equities and wallet rebates.",
                "detail_zh": "账户净值扣除合约、股票和钱包实收返佣后的差额。",
                "amount_usd": f2(bg_rem_adj, 2),
            }
        )
    reconcile_streams = clamp_reconcile_streams_to_target(
        reconcile_streams,
        pnl_2dp,
        fallback_key="bitget_other_net",
        fallback_label_zh="Bitget 账户净值变动",
        fallback_detail_zh="统一账户余额与估值净变动",
    )

    today_bj_str = fmt_bj(now_s, "%Y-%m-%d")
    bg_first_day = min((r["close_date_bj"] for r in bg_closed_records if r.get("close_date_bj")), default=today_bj_str)
    daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for bg_r in bg_closed_records:
        book = dec(bg_r.get("_raw_book_pnl", bg_r["gate_book_pnl_usd"]))
        for day, amount in trade_daily_amounts(bg_r, book, include_rebates=False).items():
            daily_pnl[day] += amount
            daily_comp[day]["bitget_futures"] += amount
    for when, amount in bg_meta["rebate_events"]:
        day = fmt_bj(when, "%Y-%m-%d")
        daily_pnl[day] += amount
        daily_comp[day]["bitget_account_rebates"] += amount
    if bg_unrealized_usd != 0:
        daily_pnl[today_bj_str] += bg_unrealized_usd
        daily_comp[today_bj_str]["bitget_futures"] += bg_unrealized_usd
    if bg_stock_net_usd != 0:
        daily_pnl[bg_first_day] += bg_stock_net_usd
        daily_comp[bg_first_day]["bitget_stock"] += bg_stock_net_usd
    if bg_rem_adj != 0:
        daily_pnl[bg_first_day] += bg_rem_adj
        daily_comp[bg_first_day]["bitget_other_net"] += bg_rem_adj

    px_float_map = {**(global_spot_prices or {}), **extract_bitget_spot_prices(store)}
    wallet_balances = build_spot_wallet_balances(
        raw_spot_rows,
        venue_id="bitget",
        venue_name=meta.display_name,
        color_token=meta.color_token,
        spot_prices=px_float_map,
        excluded_symbols={h["symbol"] for h in stock_bundle.holdings},
    )

    if isinstance(uta_assets, Mapping) and uta_assets:
        bg_futures_equity_usd = max(Decimal("0"), bg_uta_equity_usd - bg_non_usdt_tokens_usd - bg_spot_stk_val)
    else:
        bg_futures_equity_usd = sum(
            (dec(fa_bg.get("usdtEquity") or fa_bg.get("accountEquity")) for fa_bg in (bg_lb.get("futures_accounts") or [])),
            Decimal("0"),
        )

    return VenueLedgerBundle(
        venue_id="bitget",
        exchange_card={
            "venue_id": "bitget",
            "display_name": meta.display_name,
            "display_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "connected": True,
            "equity_usd": eq_2dp,
            "net_principal_usd": prin_2dp,
            "net_principal_basis": "equity_estimate" if estimate_principal else "observed_transfers",
            "net_principal_incomplete": (not bg_meta["has_ext_flow"] or bool(bg_meta["unpriced_assets"])
                                         or not coverage.get("complete")
                                         or coverage.get("account_mode") != (bg_lb.get("account_mode") or "UTA")),
            "net_principal_unpriced_assets": bg_meta["unpriced_assets"],
            "net_pnl_usd": pnl_2dp,
            "futures_equity_usd": f2(bg_futures_equity_usd, 2),
            "available_margin_usd": f2(bg_futures_available_usd, 2),
            "trade_count": len(public_trades),
            "rebate_rate_pct": f2(bg_meta["live_rebate_rate"] * Decimal("100"), 1),
            "discount_rate_pct": 0.0,
            "capabilities": meta.capabilities.model_dump(),
        },
        trades=public_trades,
        open_positions=open_positions,
        spot_holdings=spot_holdings_from_wallets(wallet_balances),
        spot_wallet_balances=wallet_balances,
        reconcile_streams=reconcile_streams,
        daily_pnl=dict(daily_pnl),
        daily_components={d: dict(c) for d, c in daily_comp.items()},
        copy_statement=_build_copy_statement(bills, meta),
        copy_trading=copy_activity,
        stocks=stock_bundle,
        fee_context={"live_rebate_rate": bg_meta["live_rebate_rate"], "_rebate_cash": {"USD": bg_wallet_rebates},
                     "_allocated_cash": bg_meta["allocated_rebate_usd"]},
    )


def build_bitget_fee_matrix_row(
    bundle: VenueLedgerBundle,
    range_trades: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    ex = bundle.exchange_card
    bg_live_rebate_rate: Decimal = bundle.fee_context.get("live_rebate_rate", Decimal("0"))
    bg_all = aggregate_trade_legs_decimal(range_trades)
    bg_m_gross_bps = (bg_all["m_fee"] / bg_all["m_not"] * Decimal("10000")) if bg_all["m_not"] > 0 else Decimal("0")
    bg_t_gross_bps = (bg_all["t_fee"] / bg_all["t_not"] * Decimal("10000")) if bg_all["t_not"] > 0 else Decimal("0")
    bg_t_net_bps = (bg_all["t_net"] / bg_all["t_not"] * Decimal("10000")) if bg_all["t_not"] > 0 else Decimal("0")
    bg_m_net_rate = (bg_all["m_net"] / bg_all["m_not"]) if bg_all["m_not"] > 0 else Decimal("0")
    bg_savings = max(Decimal("0"), bg_all["t_net"] - bg_all["t_not"] * bg_m_net_rate) if bg_all["m_not"] > 0 else Decimal("0")
    bg_overall_reb_pct = (
        (bg_all["tot_reb"] / bg_all["g_fee"] * Decimal("100"))
        if bg_all["g_fee"] > 0
        else (bg_live_rebate_rate * Decimal("100"))
    )
    disc_saved = f2(bg_all["disc_saved"], 2)
    base_fee = bg_all["g_fee"] + bg_all["disc_saved"]
    relief = (bg_all["tot_reb"] + bg_all["disc_saved"]) / base_fee * Decimal("100") if base_fee > 0 else Decimal("0")
    reb_pct_f = f2(bg_overall_reb_pct, 1)
    m_gross_f = f2(bg_m_gross_bps, 2)

    blended_gross_bps = (bg_all["g_fee"] / bg_all["tot_not"] * Decimal("10000")) if bg_all["tot_not"] > 0 else Decimal("0")
    blended_net_bps = (max(Decimal("0"), bg_all["tot_net"]) / bg_all["tot_not"] * Decimal("10000")) if bg_all["tot_not"] > 0 else Decimal("0")

    return {
        "venue_id": "bitget",
        "display_name": ex["display_name"],
        "display_name_zh": ex["display_name_zh"],
        "color_token": ex["color_token"],
        "trade_count": len(range_trades),
        "maker_gross_bps": m_gross_f,
        "maker_net_bps": f2(bg_m_net_rate * Decimal("10000"), 2),
        "taker_gross_bps": f2(bg_t_gross_bps, 2),
        "taker_net_bps": f2(bg_t_net_bps, 2),
        "maker_bps_known": bool(bg_all["m_not"] > 0),
        "taker_bps_known": bool(bg_all["t_not"] > 0),
        "blended_gross_bps": f2(blended_gross_bps, 2),
        "blended_net_bps": f2(blended_net_bps, 2),
        "gross_fee_usd": f2(bg_all["g_fee"], 2),
        "discount_saved_usd": disc_saved,
        "discount_label": "BGB" if disc_saved > 0 else "",
        "rebate_usd": f2(bg_all["tot_reb"], 2),
        "rebate_pct": reb_pct_f,
        "net_fee_usd": f2(bg_all["tot_net"], 2),
        "combined_relief_pct": f2(relief, 1),
        "potential_maker_savings_usd": f2(bg_savings, 2),
    }
