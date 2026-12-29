"""Independent actuarial accounting engine for Binance (`venue_id = 'binance'`)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.binance.earn import wallet_units
from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
    VenueLedgerBundle,
)
from opentradeledger.adapters.binance.copy_activity import copy_account_activity
from opentradeledger.adapters.binance.copy_trading import _build_binance_copy_trading, _build_copy_statement
from opentradeledger.adapters.binance.executions import _build_binance_closed_records
from opentradeledger.adapters.binance.family_rebates import cash_key, distinct_rebate_income
from opentradeledger.adapters.binance.fees import (
    BN_FALLBACK_BNB_DISCOUNT_FACTOR as BN_FALLBACK_BNB_DISCOUNT_FACTOR,
)
from opentradeledger.adapters.binance.fees import (
    BN_PENDING_REBATE_WINDOW_SEC as BN_PENDING_REBATE_WINDOW_SEC,
)
from opentradeledger.adapters.binance.fees import _bnb_usd_at
from opentradeledger.adapters.binance.fees import (
    build_binance_fee_matrix_row as build_binance_fee_matrix_row,
)
from opentradeledger.adapters.binance.stocks import _build_binance_stock_section
from opentradeledger.adapters.family_read import verified_peers
from opentradeledger.adapters.fiat_purchases import fiat_order_usd, reported_fiat_buys
from opentradeledger.adapters.transfer_valuation import PRICE_KEY, transfer_usd
from opentradeledger.core.position_lifecycle import trade_daily_amounts
from opentradeledger.core.venue_primitives import (
    build_spot_wallet_balances,
    build_venue_stock_perpetuals,
    clamp_reconcile_streams_to_target,
    dec,
    f2,
    fmt_bj,
    norm_sec,
    normalize_contract_symbol,
    normalize_internal_record_to_public_trade,
    spot_holdings_from_wallets,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


def extract_binance_spot_prices(store: "LedgerStore") -> dict[str, float]:
    scope = store.venue_scope("binance")
    lb = scope.get_kv("live_bundle", {}) or {}
    out: dict[str, float] = {}
    if isinstance(lb, dict) and isinstance(lb.get("spot_tickers"), dict):
        for sym, raw_px in (lb.get("spot_tickers") or {}).items():
            try:
                px = float(raw_px)
                if px > 0:
                    out[str(sym).strip().upper()] = px
            except (TypeError, ValueError):
                continue
    bnb_px_map = scope.get_kv("bnb_prices", {})
    if isinstance(bnb_px_map, dict) and bnb_px_map:
        latest_day = sorted(bnb_px_map.keys())[-1]
        try:
            bnb_px = float(bnb_px_map[latest_day])
            if bnb_px > 0:
                out.setdefault("BNB", bnb_px)
        except (TypeError, ValueError):
            pass
    return out


def _reconcile_binance_principal(
    *,
    binance_cashflows: Sequence[Mapping[str, Any]],
    transfer_prices: Mapping[str, Any],
    bnb_daily_prices: Mapping[str, Any],
    now_s: float,
    c2c_backfilled: bool,
    family_peers: set[str],
) -> tuple[Decimal, Decimal, bool, bool, bool]:
    fiat_buy_usd = Decimal("0")
    net_flow_usd = Decimal("0")
    fiat_buy_incomplete = net_incomplete = not c2c_backfilled

    has_valued_flow = False
    for cf in binance_cashflows:
        tp = str(cf.get("cf_type") or "").upper()
        asset = str(cf.get("asset") or "").upper()
        amt = dec(cf.get("amount"))
        if tp == "PAY" and amt < 0:
            raw = cf.get("raw") or {}
            recipient = raw.get("receiverInfo") if isinstance(raw, Mapping) else None
            if isinstance(recipient, Mapping) and str(recipient.get("binanceId") or "") in family_peers:
                continue
        ts_s = norm_sec(cf.get("time_ms"))
        if tp in ("C2C_BUY", "C2C_SELL") and amt > 0:
            raw = cf.get("raw") if isinstance(cf.get("raw"), Mapping) else {}
            bnb_price = None
            if asset == "BNB" and ts_s > 0:
                order_day = datetime.fromtimestamp(ts_s, timezone.utc).date()
                if order_day < datetime.fromtimestamp(now_s, timezone.utc).date():
                    bnb_price = bnb_daily_prices.get(order_day.isoformat())
            value = fiat_order_usd(
                asset, amt, fiat_currency=str(raw.get("fiat") or cf.get("fiat") or ""),
                fiat_total=raw.get("totalPrice") or cf.get("fiat_price"),
                fiat_unit_price=raw.get("unitPrice"), historical_asset_price=bnb_price,
            )
            if tp == "C2C_BUY":
                if value is None:
                    fiat_buy_incomplete = True
                else:
                    fiat_buy_usd += value
        elif (tp in ("WITHDRAW", "DEPOSIT") and amt > 0) or (tp == "PAY" and amt < 0):
            value = transfer_usd(asset, abs(amt), cf.get("time_ms"), transfer_prices)
        else:
            continue
        if value is None:
            net_incomplete = True
        else:
            has_valued_flow = True
            net_flow_usd += value if tp in ("C2C_BUY", "DEPOSIT") else -value

    return net_flow_usd, fiat_buy_usd, fiat_buy_incomplete, net_incomplete, has_valued_flow


def build_binance_venue_ledger(
    store: "LedgerStore",
    meta: AdapterMeta,
    *,
    journals: Mapping[str, Mapping[str, Any]],
    now_s: float,
    global_spot_prices: Mapping[str, float] | None = None,
) -> VenueLedgerBundle | None:
    scope = store.venue_scope("binance")
    bn_lb = scope.get_kv("live_bundle", None)
    binance_income = list(distinct_rebate_income(scope.load_records("income", desc=False)))
    # Capture local cash before family matching imports another wallet's evidence.
    rebate_cash = defaultdict(Decimal)
    for row in binance_income:
        asset = str(row.get("asset") or "").strip().upper()
        if (str(row.get("incomeType")).upper() == "COMMISSION_REBATE" and asset
                and norm_sec(row.get("time")) > 0 and dec(row.get("income")) > 0):
            rebate_cash[asset] += dec(row["income"])
    binance_fills = scope.load_records("fills", desc=False)
    binance_orders = scope.load_records("orders", desc=True)
    binance_cashflows = scope.load_records("cashflows", desc=False)
    if not bn_lb and not binance_income and not binance_fills and not binance_cashflows:
        return None
    bn_lb = bn_lb if isinstance(bn_lb, dict) else {}

    bn_uid = str(bn_lb.get("uid") or "") if bn_lb.get("uid") else ""
    bn_spot_tickers = bn_lb.get("spot_tickers") or {}
    bn_bnb_prices = scope.get_kv("bnb_prices", {})
    bn_commission_rates = scope.get_kv("commission_rates", {})
    bn_observed_leverages = scope.get_kv("observed_leverages", [])

    account_id = getattr(store, "account_id", "binance")
    family = getattr(store, "family_rebate_context", {})
    suppressed = family.get("suppress_local_claim", set())
    linked = family.get("linked_elsewhere", set())
    if suppressed:
        binance_income = [
            {**row, "_original_trade_id": row.get("tradeId"), "tradeId": "", "_linked_elsewhere": cash_key(row) in linked}
            if row.get("incomeType") == "COMMISSION_REBATE" and cash_key(row) in suppressed else row for row in binance_income
        ]
    position_inputs = dict(
        account_id=account_id,
        binance_fills=binance_fills,
        binance_orders=binance_orders,
        binance_cashflows=binance_cashflows,
        binance_bnb_prices=bn_bnb_prices,
        binance_commission_rates=bn_commission_rates,
        observed_leverages=bn_observed_leverages if isinstance(bn_observed_leverages, list) else (),
        journals=journals,
        now_f=now_s,
    )

    bn_closed_records, bn_meta = _build_binance_closed_records(binance_income=binance_income, **position_inputs)

    stock_bundle, bn_spot_stk_val, bn_iso_stk_eq, bn_stock_net_usd = _build_binance_stock_section(bn_lb, meta, binance_cashflows)

    bn_pm_acc = bn_lb.get("pm_account") or {}
    bn_futures_equity_usd = dec(bn_pm_acc.get("accountEquity"))
    bn_futures_available_usd = dec(bn_pm_acc.get("totalAvailableBalance"))
    bn_unrealized_usd = sum((dec(p.get("unRealizedProfit")) for p in (bn_lb.get("futures_positions") or [])), Decimal("0"))

    bn_spot_usdt_usd = Decimal("0")
    bn_raw_spot_tokens_usd = Decimal("0")
    raw_spot_rows: list[tuple[str, float, float, str]] = []
    for asset_b, qty_b, wallet in wallet_units(bn_lb):
        raw_spot_rows.append((asset_b, float(qty_b), 0.0, wallet))
        if asset_b in ("USDT", "USDC", "FDUSD", "USD1", "BUSD", "USD"):
            bn_spot_usdt_usd += qty_b
        else:
            px_b = (
                _bnb_usd_at(now_s, bn_meta["px_by_day"], bn_meta["dated_bnb"])
                if asset_b == "BNB"
                else dec(bn_spot_tickers.get(asset_b))
            )
            bn_raw_spot_tokens_usd += qty_b * px_b

    bn_non_usdt_tokens_usd = max(Decimal("0"), bn_raw_spot_tokens_usd - bn_spot_stk_val)
    bn_wallet_rows = bn_lb.get("wallet_balances") or []
    if bn_wallet_rows:
        bn_total_equity_usd = sum((dec(w.get("balance")) for w in bn_wallet_rows), Decimal("0")) + bn_iso_stk_eq
    else:
        bn_total_equity_usd = bn_futures_equity_usd + bn_spot_usdt_usd + bn_raw_spot_tokens_usd + bn_iso_stk_eq

    has_binance = bool(bn_uid or bn_total_equity_usd > 0 or bn_closed_records or binance_income or binance_cashflows)
    if not has_binance:
        return None

    bn_principal_usd, fiat_buy_usd, fiat_buy_incomplete, net_incomplete, has_valued_flow = _reconcile_binance_principal(
        binance_cashflows=binance_cashflows,
        transfer_prices=scope.get_kv(PRICE_KEY, {}),
        bnb_daily_prices=bn_bnb_prices if isinstance(bn_bnb_prices, Mapping) else {},
        now_s=now_s,
        c2c_backfilled=bn_lb.get("_c2c_history_backfilled") is True,
        family_peers=verified_peers(store, "binance"),
    )
    net_incomplete |= bn_lb.get("_capital_history_verified") is False or (not has_valued_flow and bn_total_equity_usd != 0)
    bn_copy = _build_binance_copy_trading(
        bn_wallet_rows=bn_wallet_rows,
        binance_cashflows=binance_cashflows,
        binance_income=binance_income,
        bn_spot_usdt_usd=bn_spot_usdt_usd,
    )
    has_bn_copy = bool(bn_copy["has_copy_trading"])
    bn_non_copy_unmatched_reb_usd = bn_meta["unmatched_rebate_usd"]
    bn_non_copy_unmatched_by_sym = bn_meta["unmatched_rebate_by_sym"]

    # BNB live discount %
    bn_bnb_paid_fees = Decimal("0")
    for r_bn in bn_closed_records:
        for lk_bn in ("entry_leg", "exit_leg"):
            lg_bn = r_bn.get(lk_bn) or {}
            if dec(lg_bn.get("bnb_discount_saved_usd")) > 0:
                bn_bnb_paid_fees += dec(lg_bn.get("gross_fee_usd"))
    bn_bnb_saved_total_usd = bn_meta["bnb_discount_saved_usd"]
    bn_bnb_base_fees = bn_bnb_paid_fees + bn_bnb_saved_total_usd
    bn_live_bnb_discount_pct = (
        (bn_bnb_saved_total_usd / bn_bnb_base_fees * Decimal("100"))
        if bn_bnb_base_fees > 0
        else Decimal("0")
    )

    # Conservation Law (pop _raw_* before public trade conversion)
    bn_raw_closed_sum = sum((dec(r.pop("_raw_realized_net", r["realized_net_pnl_usd"])) for r in bn_closed_records), Decimal("0"))
    bn_book_sum_usd = sum((dec(r.pop("_raw_book_pnl", r["gate_book_pnl_usd"])) for r in bn_closed_records), Decimal("0")) + bn_meta["unmatched_funding_usd"]
    bn_manual_reb_usd = sum((dec(r.pop("_raw_settled_rebate", r["settled_rebate_usd"])) for r in bn_closed_records), Decimal("0")) + bn_non_copy_unmatched_reb_usd
    bn_futures_net_usd = bn_raw_closed_sum + bn_non_copy_unmatched_reb_usd + bn_meta["unmatched_funding_usd"] + bn_unrealized_usd
    bn_copy_net_usd = bn_copy["_raw_combined_pnl"] if has_bn_copy else Decimal("0")

    if has_valued_flow:
        bn_net_pnl_usd = bn_total_equity_usd - bn_principal_usd
        bn_raw_adj_usd = bn_net_pnl_usd - (bn_futures_net_usd + bn_copy_net_usd + bn_stock_net_usd + bn_non_usdt_tokens_usd)
    else:
        bn_net_pnl_usd = bn_futures_net_usd + bn_copy_net_usd + bn_stock_net_usd
        bn_raw_adj_usd = Decimal("0")

    has_bn_early_adj = (not has_bn_copy) and abs(bn_raw_adj_usd) >= Decimal("1.0")
    bn_early_adj_usd = bn_raw_adj_usd if has_bn_early_adj else Decimal("0")
    bn_small_adj_usd = Decimal("0") if has_bn_early_adj else bn_raw_adj_usd

    # A separately credited execution changes trade economics; each wallet keeps its own dated cash flow.
    execution_records = bn_closed_records
    if family.get("incoming"):
        execution_records, _ = _build_binance_closed_records(
            binance_income=[*binance_income, *family["incoming"]], **position_inputs)
    public_trades = [
        normalize_internal_record_to_public_trade(
            r,
            venue_id="binance",
            venue_name=meta.display_name,
            venue_name_zh=meta.display_name_zh,
            color_token=meta.color_token,
        )
        for r in execution_records
    ]
    for trade, record in zip(public_trades, execution_records, strict=True):
        if record["rebate_attributions"]:
            trade["rebate_attributions"] = record["rebate_attributions"]
    stock_bundle.perpetuals = build_venue_stock_perpetuals(
        public_trades,
        venue_id="binance",
        venue_name=meta.display_name,
        venue_name_zh=meta.display_name_zh,
        extra_rebate_by_sym=bn_non_copy_unmatched_by_sym,
    )

    # Open positions
    bn_sl_protected: set[str] = set()
    for boo in bn_lb.get("futures_open_orders") or []:
        bn_c = normalize_contract_symbol(str(boo.get("symbol") or ""))
        if str(boo.get("origType") or boo.get("type") or "").upper() in ("STOP", "STOP_MARKET", "TRAILING_STOP_MARKET") and bn_c:
            bn_sl_protected.add(bn_c)

    open_positions: list[dict[str, Any]] = []
    for bp in bn_lb.get("futures_positions") or []:
        raw_amt = dec(bp.get("positionAmt"))
        if raw_amt == 0:
            continue
        bn_c = normalize_contract_symbol(str(bp.get("symbol") or ""))
        ps_raw = str(bp.get("positionSide") or "BOTH").upper()
        is_short_bn = (ps_raw == "SHORT") or (ps_raw == "BOTH" and raw_amt < 0)
        qty_bn = abs(raw_amt)
        entry_px_bn = dec(bp.get("entryPrice"))
        mark_px_bn = dec(bp.get("markPrice")) or entry_px_bn
        liq_px_bn = dec(bp.get("liquidationPrice"))
        unreal_bn = dec(bp.get("unRealizedProfit"))
        notional_bn = f2(qty_bn * mark_px_bn, 2)
        upnl_2dp = f2(unreal_bn, 2)
        try:
            lev = max(1.0, float(bp.get("leverage") or 1.0))
        except (TypeError, ValueError):
            lev = 1.0
        uroi = round((upnl_2dp / (notional_bn / lev)) * 100.0, 2) if notional_bn > 0 else 0.0
        open_positions.append(
            {
                "venue_id": "binance",
                "venue_name": meta.display_name,
                "color_token": meta.color_token,
                "symbol": bn_c,
                "side": "SHORT" if is_short_bn else "LONG",
                "leverage": lev,
                "qty": f2(qty_bn, 6),
                "notional_usd": notional_bn,
                "entry_price": f2(entry_px_bn, 4),
                "mark_price": f2(mark_px_bn, 4),
                "liq_price": f2(liq_px_bn, 4),
                "unrealized_pnl_usd": upnl_2dp,
                "unrealized_roi_pct": uroi,
                "has_stop_order": bn_c in bn_sl_protected,
            }
        )

    eq_2dp = f2(bn_total_equity_usd, 2)
    prin_2dp = f2(bn_principal_usd, 2)
    pnl_2dp = round(eq_2dp - prin_2dp, 2) if has_valued_flow else f2(bn_net_pnl_usd, 2)

    reconcile_streams: list[dict[str, Any]] = [
        {
            "key": "binance_futures",
            "title_zh": "币安 (Binance) 手操合约实收净盈亏" if has_bn_copy else "币安 (Binance) 统一账户合约实收净盈亏",
            "label_zh": "币安 (Binance) 手操合约实收净盈亏" if has_bn_copy else "币安 (Binance) 统一账户合约实收净盈亏",
            "detail_zh": (
                f"币安 {len(bn_closed_records)} 笔平仓单账面 {(bn_book_sum_usd + bn_unrealized_usd):+.2f} U"
                f" + 手操实时返佣 +{bn_manual_reb_usd:.2f} U（另 BNB抵扣已省 +{bn_bnb_saved_total_usd:.2f} U）"
            ),
            "amount_usd": f2(bn_futures_net_usd, 2),
        }
    ]
    if has_bn_copy:
        reconcile_streams.append(
            {
                "key": "binance_copy_trading",
                "title_zh": f"币安 (Binance) 历史合约跟单综合净损益（{bn_copy['status_zh']}）",
                "label_zh": f"币安 (Binance) 历史合约跟单综合净损益（{bn_copy['status_zh']}）",
                "detail_zh": (
                    f"{bn_copy['period_zh']} 累计投入 {bn_copy['total_invested_usd']:.2f} U"
                    + (
                        f" → 结清赎回 {bn_copy['redeemed_usd']:.2f} U"
                        if bn_copy["status"] == "SETTLED"
                        else f" → 当前净值 {bn_copy['current_equity_usd']:.2f} U"
                    )
                    + f"（池账面 {bn_copy['book_pnl_usd']:+.2f} U + {bn_copy['rebate_count']} 笔跟单返佣 +{bn_copy['rebate_total_usd']:.2f} U）"
                ),
                "amount_usd": f2(bn_copy_net_usd, 2),
            }
        )
    if abs(bn_stock_net_usd) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "binance_stock",
                "title_zh": "币安 (Binance) 美股与代币净损益",
                "label_zh": "币安 (Binance) 美股与代币净损益",
                "detail_zh": f"币安正股与 bStock 净损益 {bn_stock_net_usd:+.2f} U",
                "amount_usd": f2(bn_stock_net_usd, 2),
            }
        )
    if has_bn_early_adj:
        reconcile_streams.append(
            {
                "key": "binance_early_adj",
                "title_zh": "币安升级统一账户前经典合约及汇兑损益",
                "label_zh": "币安升级统一账户前经典合约及汇兑损益",
                "detail_zh": "早期经典合约损益及汇兑/提币费校准",
                "amount_usd": f2(bn_early_adj_usd + bn_non_usdt_tokens_usd, 2),
            }
        )
    elif abs(bn_non_usdt_tokens_usd + bn_small_adj_usd) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "binance_fx_spot_adj",
                "title_zh": "币安 (Binance) BNB汇兑、尾仓与提币费校准",
                "label_zh": "币安 (Binance) BNB汇兑、尾仓与提币费校准",
                "detail_zh": f"币安现货尾仓 {bn_non_usdt_tokens_usd:.2f} U + 币安 BNB 闪兑升值与提币费净差 {bn_small_adj_usd:+.2f} U",
                "amount_usd": f2(bn_non_usdt_tokens_usd + bn_small_adj_usd, 2),
            }
        )
    reconcile_streams = clamp_reconcile_streams_to_target(
        reconcile_streams,
        pnl_2dp,
        fallback_key="binance_fx_spot_adj",
        fallback_label_zh="币安 (Binance) 账户净值变动",
        fallback_detail_zh="币安现货与合约账户净值变动",
    )

    today_bj_str = fmt_bj(now_s, "%Y-%m-%d")
    bn_first_day = bn_meta["earliest_day_bj"] or today_bj_str
    daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for bn_r in bn_closed_records:
        for day, amount in trade_daily_amounts(bn_r, dec(bn_r["realized_net_pnl_usd"])).items():
            daily_pnl[day] += amount
            daily_comp[day]["binance_futures"] += amount
    if has_bn_copy:
        for d_uf, v_uf in bn_meta["daily_extra_pnl"].items():
            daily_pnl[d_uf] += v_uf
            daily_comp[d_uf]["binance_futures"] += v_uf
        for d_cr, v_cr in bn_copy["_daily_rebates"].items():
            daily_pnl[d_cr] += v_cr
            daily_comp[d_cr]["binance_copy_trading"] += v_cr
        bn_copy_settle_day = bn_copy["settle_date_bj"] or bn_first_day
        if bn_copy["_raw_book_pnl"] != 0:
            daily_pnl[bn_copy_settle_day] += bn_copy["_raw_book_pnl"]
            daily_comp[bn_copy_settle_day]["binance_copy_trading"] += bn_copy["_raw_book_pnl"]
    else:
        for d_ex, v_ex in bn_meta["daily_extra_pnl"].items():
            daily_pnl[d_ex] += v_ex
            daily_comp[d_ex]["binance_futures"] += v_ex
    if bn_unrealized_usd != 0:
        daily_pnl[today_bj_str] += bn_unrealized_usd
        daily_comp[today_bj_str]["binance_futures"] += bn_unrealized_usd
    if bn_stock_net_usd != 0:
        daily_pnl[bn_first_day] += bn_stock_net_usd
        daily_comp[bn_first_day]["binance_stock"] += bn_stock_net_usd
    if bn_non_usdt_tokens_usd != 0:
        daily_pnl[bn_first_day] += bn_non_usdt_tokens_usd
        daily_comp[bn_first_day]["binance_early_adj" if has_bn_early_adj else "binance_fx_spot_adj"] += bn_non_usdt_tokens_usd
    if has_bn_early_adj:
        daily_pnl[bn_first_day] += bn_early_adj_usd
        daily_comp[bn_first_day]["binance_early_adj"] += bn_early_adj_usd
    elif bn_small_adj_usd != 0:
        daily_pnl[bn_first_day] += bn_small_adj_usd
        daily_comp[bn_first_day]["binance_fx_spot_adj"] += bn_small_adj_usd

    px_float_map = {**(global_spot_prices or {}), **extract_binance_spot_prices(store)}
    wallet_balances = build_spot_wallet_balances(
        raw_spot_rows,
        venue_id="binance",
        venue_name=meta.display_name,
        color_token=meta.color_token,
        spot_prices=px_float_map,
        excluded_symbols={h["symbol"] for h in stock_bundle.holdings},
    )

    excluded_copy_fills = {(str(r.get("symbol") or "").strip().upper(), str(r.get("id") or ""))
                           for r in binance_fills}
    excluded_copy_fills.update((str(r.get("symbol") or "").strip().upper(), str(r["_original_trade_id"]))
                               for r in binance_income if r.get("_original_trade_id"))
    bn_copy_platform = (
        {
            "venue_id": "binance",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "status": bn_copy["status"] if has_bn_copy else "WALLET_ONLY",
            "invested_usd": bn_copy["total_invested_usd"] if has_bn_copy and bn_copy["total_invested_usd"] > 0 else None,
            "equity_usd": bn_copy["reported_equity_usd"],
            "book_pnl_usd": bn_copy["book_pnl_usd"] if has_bn_copy and bn_copy["total_invested_usd"] > 0 else None,
            "account_activity": copy_account_activity(binance_cashflows, binance_income, bn_meta["unassigned_rebate_receipts"], excluded_copy_fills),
            "rebate_usd": bn_copy["rebate_total_usd"] if bn_copy["rebates"] else None,
            "combined_pnl_usd": bn_copy["combined_pnl_usd"] if bn_copy["rebates"] else None,
            "rebate_count": bn_copy["rebate_count"],
        }
        if bn_copy["wallet_enabled"]
        else None
    )

    bn_wallet_fut_eq = sum(
        (
            dec(w.get("balance"))
            for w in bn_wallet_rows
            if any(k in str(w.get("walletName") or "").lower() for k in ("future", "portfolio margin"))
        ),
        Decimal("0"),
    )
    bn_eff_futures_eq = bn_futures_equity_usd if bn_futures_equity_usd > 0 else bn_wallet_fut_eq

    return VenueLedgerBundle(
        venue_id="binance",
        exchange_card={
            "venue_id": "binance",
            "display_name": meta.display_name,
            "display_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "connected": True,
            "equity_usd": eq_2dp,
            "fiat_buy_usd": reported_fiat_buys(fiat_buy_usd, fiat_buy_incomplete),
            "fiat_buy_incomplete": fiat_buy_incomplete,
            "net_principal_incomplete": net_incomplete,
            "net_principal_basis": "observed_transfers" if has_valued_flow else None,
            "net_principal_usd": prin_2dp,
            "net_pnl_usd": pnl_2dp,
            "futures_equity_usd": f2(bn_eff_futures_eq, 2),
            "available_margin_usd": f2(bn_futures_available_usd, 2),
            "trade_count": len(public_trades),
            "rebate_rate_pct": f2(bn_meta["live_rebate_rate"] * Decimal("100"), 1),
            "discount_rate_pct": f2(bn_live_bnb_discount_pct, 1),
            "capabilities": meta.capabilities.model_dump(),
        },
        trades=public_trades,
        open_positions=open_positions,
        spot_holdings=spot_holdings_from_wallets(wallet_balances),
        spot_wallet_balances=wallet_balances,
        reconcile_streams=reconcile_streams,
        daily_pnl=dict(daily_pnl),
        daily_components={d: dict(c) for d, c in daily_comp.items()},
        copy_statement=_build_copy_statement(
            bn_wallet_rows=bn_wallet_rows, binance_cashflows=binance_cashflows, binance_income=binance_income,
            binance_fills=binance_fills, px_by_day=bn_meta["px_by_day"], dated_bnb=bn_meta["dated_bnb"],
            bn_spot_usdt_usd=bn_spot_usdt_usd, meta=meta,
        ),
        copy_trading=VenueCopyBundle(
            has_copy_trading=bn_copy_platform is not None,
            invested_usd=bn_copy["total_invested_usd"] if has_bn_copy else 0.0,
            active_equity_usd=bn_copy["current_equity_usd"] if has_bn_copy else 0.0,
            book_pnl_usd=bn_copy["book_pnl_usd"] if has_bn_copy else 0.0,
            rebate_usd=bn_copy["rebate_total_usd"] if has_bn_copy else 0.0,
            combined_pnl_usd=bn_copy["combined_pnl_usd"] if has_bn_copy else 0.0,
            platform=bn_copy_platform,
            transfers=bn_copy["transfers"] if has_bn_copy else [],
            rebates=bn_copy["rebates"] if has_bn_copy else [],
        ),
        stocks=stock_bundle,
        fee_context={"live_rebate_rate": bn_meta["live_rebate_rate"], "_native_rebate_evidence": True,
                     "_rebate_cash": dict(rebate_cash),
                     "unassigned_rebate_receipts": bn_meta["unassigned_rebate_receipts"]},
    )
