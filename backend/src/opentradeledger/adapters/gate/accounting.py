"""Independent actuarial accounting engine for Gate (`venue_id = 'gate'`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
    VenueLedgerBundle,
)
from opentradeledger.adapters.fiat_purchases import fiat_order_usd, reported_fiat_buys
from opentradeledger.adapters.gate.cashflows import (
    book_status_ok,
    external_flow_kind,
    is_subaccount_transfer,
)
from opentradeledger.adapters.gate.copy_trading import _build_copy_statement, value_copy_pool
from opentradeledger.adapters.gate.daily import GateDailyTotals, build_gate_daily_pnl
from opentradeledger.adapters.gate.family_rebates import account_uids, prepare_gate_family_rebate_context
from opentradeledger.adapters.gate.fees import PENDING_REBATE_WINDOW_SEC as PENDING_REBATE_WINDOW_SEC
from opentradeledger.adapters.gate.fees import build_gate_fee_matrix_row as build_gate_fee_matrix_row
from opentradeledger.adapters.gate.fees import pair_futures_trades_with_rebates
from opentradeledger.adapters.gate.futures import (
    _build_gate_futures_records,
    _gate_open_positions,
    _group_receipt,
)
from opentradeledger.adapters.gate.stock_flows import (
    IPO_CODES,
    distinct_transactions,
    stock_fills,
    token_cash_rows,
    token_movements,
    unbooked_ipo_postings,
)
from opentradeledger.adapters.gate.stocks import _build_gate_stock_section
from opentradeledger.adapters.transfer_valuation import PRICE_KEY, transfer_usd
from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import (
    USD_CASH_ASSETS,
    build_spot_wallet_balances,
    build_venue_stock_perpetuals,
    clamp_reconcile_streams_to_target,
    dec,
    f2,
    fmt_bj,
    norm_ms,
    norm_sec,
    spot_holdings_from_wallets,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


def extract_gate_spot_prices(store: "LedgerStore") -> dict[str, float]:
    lb = store.venue_scope("gate").get_kv("live_bundle", {}) or {}
    out: dict[str, float] = {}
    if isinstance(lb, dict):
        sp_tickers = ((lb.get("spot_stock_bundle") or {}).get("tickers")) or {}
        if isinstance(sp_tickers, dict):
            for sym, raw_px in sp_tickers.items():
                try:
                    px = float(raw_px)
                    if px > 0:
                        out[str(sym).strip().upper()] = px
                except (TypeError, ValueError):
                    continue
        uni_bals = ((lb.get("unified") or {}).get("balances")) or {}
        if isinstance(uni_bals, dict):
            for coin, row in uni_bals.items():
                if not isinstance(row, dict):
                    continue
                q = float(row.get("equity") or 0.0) or (float(row.get("available") or 0.0) + float(row.get("freeze") or 0.0))
                eq_u = float(row.get("equity_usd") or 0.0)
                if q > 0 and eq_u > 0:
                    out.setdefault(str(coin).strip().upper(), eq_u / q)
    return out


def build_gate_venue_ledger(
    store: "LedgerStore",
    meta: AdapterMeta,
    *,
    journals: Mapping[str, Mapping[str, Any]],
    now_s: float,
    global_spot_prices: Mapping[str, float] | None = None,
    family_capital: Mapping[str, Any] | None = None,
) -> VenueLedgerBundle | None:
    scope = store.venue_scope("gate")
    live_bundle = scope.get_kv("live_bundle", None)
    futures_closes = scope.load_records("futures_closes", desc=True)
    spot_account_book = scope.load_records("spot_account_book", desc=True)
    archived_stock_fills = scope.load_records("stock_token_fills")
    # Keep pre-upgrade rows, including ones that have aged out at Gate. Prefer a
    # newly fetched copy when both archives contain the same posting.
    stock_transactions = distinct_transactions(
        row for stream in ("stock_transactions", "stock_transaction_legs") for row in scope.load_records(stream)
    )
    if not any((live_bundle, futures_closes, spot_account_book, stock_transactions, archived_stock_fills)):
        return None
    live_bundle = live_bundle if isinstance(live_bundle, dict) else {}

    futures_trades = scope.load_records("futures_trades", desc=True)
    futures_orders = scope.load_records("futures_orders", desc=True)
    partner_rebates = scope.load_records("partner_rebates", desc=True)
    stock_deals = scope.load_records("stock_deals", desc=False)
    contract_specs = scope.get_kv("contract_specs", {}) or {}
    eod_snapshots = scope.load_records("eod_snapshots", desc=False)

    recipient_account = getattr(store, "account_id", "gate")
    rebate_context = getattr(store, "family_rebate_context", {})
    has_wallet_rebates = any(r.get("type") == "pu_rebate" for r in spot_account_book)
    if not rebate_context and has_wallet_rebates:
        rebate_context = prepare_gate_family_rebate_context(store, [recipient_account]).get(recipient_account, {})
    if rebate_context:
        paired_rebates = dict(rebate_context["paired"])
        # Only a confirmed receipt settles a fee. Cross-account attribution alone
        # does not establish a pending rebate rate for the source wallet.
        historical_rates = {}
        for role in ("maker", "taker"):
            own = [m for m in paired_rebates.values() if m["role"] == role
                   and m["attribution"]["recipient_account_id"] == recipient_account]
            if own:
                historical_rates[role] = sum(m["rebate_usd"] for m in own) / sum(m["fee"] for m in own)
        maker_reb_rate = historical_rates.get("maker", Decimal(0))
        taker_reb_rate = historical_rates.get("taker", Decimal(0))
    else:
        paired_rebates = {}
        maker_reb_rate = taker_reb_rate = Decimal(0)
    if not has_wallet_rebates and partner_rebates:
        # Preserve existing figures for local archives predating wallet collection.
        # These estimates have no credited recipient and may not consume peer cash.
        identities = account_uids(scope)
        peer_receipts = rebate_context.get("peer_receipts", set())
        archive = [r for r in partner_rebates if (norm_ms(r.get("commission_time")),
                   dec(r.get("commission_amount"))) not in peer_receipts]
        if len(identities) <= 1:
            legacy, _, maker_reb_rate, taker_reb_rate = pair_futures_trades_with_rebates(
                futures_trades, archive, account_uid=next(iter(identities), ""),
            )
            for fill_id, estimate in legacy.items():
                paired_rebates.setdefault(fill_id, estimate)

    internal_records, public_trades, booked_groups = _build_gate_futures_records(
        futures_orders=futures_orders, futures_trades=futures_trades, futures_closes=futures_closes,
        live_bundle=live_bundle, contract_specs=contract_specs, journals=journals,
        paired_rebates=paired_rebates, rebate_context=rebate_context,
        maker_reb_rate=maker_reb_rate, taker_reb_rate=taker_reb_rate, meta=meta, now_s=now_s,
    )

    # Live balances & open positions
    wt = live_bundle.get("wallet_total") or {}
    wt_total = wt.get("total") if isinstance(wt, Mapping) else None
    has_valid_wt_total = isinstance(wt_total, Mapping) and wt_total.get("amount") is not None
    wt_total = wt_total if isinstance(wt_total, Mapping) else {}
    wt_details = (wt.get("details") or {}) if isinstance(wt, Mapping) else {}
    fa = live_bundle.get("futures_account") or {}
    uni = live_bundle.get("unified") or {}
    stk_assets = live_bundle.get("stock_assets") or {}

    unified_equity_usd = dec(
        uni.get("unified_account_total_equity")
        or uni.get("total_equity_usd")
        or (wt_details.get("spot") or {}).get("amount")
    )
    if unified_equity_usd <= 0 and isinstance(uni, Mapping) and isinstance(uni.get("balances"), Mapping):
        bal_sum = Decimal("0")
        for ccy_k, b_row in uni["balances"].items():
            if not isinstance(b_row, Mapping):
                continue
            eq_u_dec = dec(b_row.get("equity_usd"))
            if eq_u_dec > 0:
                bal_sum += eq_u_dec
            elif str(ccy_k).strip().upper() in USD_CASH_ASSETS:
                q_dec = dec(b_row.get("equity"))
                if q_dec <= 0:
                    q_dec = dec(b_row.get("available")) + dec(b_row.get("freeze") or b_row.get("locked"))
                bal_sum += q_dec
        unified_equity_usd = bal_sum
    gate_futures_available_usd = dec(fa.get("available"))
    reported_quant_equity = reported_amount((wt_details.get("quant") or {}).get("amount"))
    quant_equity_usd = reported_quant_equity or Decimal("0")
    stock_equity_usd = dec(
        stk_assets.get("equity")
        or stk_assets.get("total_equity")
        or (wt_details.get("tradfi_spot") or {}).get("amount")
    )
    finance_equity_usd = dec((wt_details.get("finance") or {}).get("amount"))
    if has_valid_wt_total:
        gate_total_equity_usd = dec(wt_total.get("amount"))
    else:
        fa_fallback_eq = (
            dec(fa.get("total")) + dec(fa.get("unrealised_pnl"))
            if (isinstance(fa, Mapping) and fa.get("total") is not None)
            else gate_futures_available_usd
        )
        uni_is_credit = bool(
            (isinstance(fa, Mapping) and fa.get("enable_credit"))
            or str(uni.get("mode") or "").strip().lower() in {"multi_currency", "portfolio", "single_currency"}
        )
        base_core_eq = (
            max(unified_equity_usd, fa_fallback_eq)
            if (uni_is_credit or unified_equity_usd > 0)
            else (unified_equity_usd + fa_fallback_eq)
        )
        gate_total_equity_usd = base_core_eq + quant_equity_usd + stock_equity_usd + finance_equity_usd

    open_positions, gate_open_upl = _gate_open_positions(live_bundle, contract_specs, meta)

    pool = value_copy_pool(meta, spot_account_book, quant_equity_usd, reported_quant_equity)
    copy_book_pnl = pool.copy_book_pnl
    gate_copy_platform = pool.gate_copy_platform
    has_gate_copy = pool.has_gate_copy

    # Gate Stocks & Perpetuals
    stock_bundle, gate_spot_stk_val, gate_spot_stk_net = _build_gate_stock_section(
        live_bundle, scope.load_records("stock_orders"), stock_deals, list(stock_transactions.values()), partner_rebates, meta
    )
    stock_bundle.cash_ledger.extend(token_cash_rows(meta, [
        *archived_stock_fills, *stock_fills(live_bundle),
    ]))
    stock_bundle.cash_ledger.extend(token_movements(meta, spot_account_book))
    stock_bundle.perpetuals = build_venue_stock_perpetuals(
        public_trades,
        venue_id="gate",
        venue_name=meta.display_name,
        venue_name_zh=meta.display_name_zh,
    )

    # Gate Whole-Account Conservation Law
    px_map = {**(global_spot_prices or {}), **extract_gate_spot_prices(store)}

    transfer_prices = scope.get_kv(PRICE_KEY, {})

    gate_net_principal_usd = Decimal("0")
    internal_net = Decimal("0")
    internal_priced = True
    has_internal = False
    has_valued_external_flow = False
    c2c_in_usd = Decimal("0")
    unpriced_principal_assets: set[str] = set()
    unclassified_credits: list[dict[str, str]] = []
    fiat_buy_incomplete = net_incomplete = scope.get_kv("spot_window_backfill_v3") is not True
    daily_ext_flow: dict[str, Decimal] = defaultdict(Decimal)
    launchpad_net_usdt = Decimal("0")
    has_launchpad_flow = False
    ipo_spot_postings = []
    earn_ledger_usdt = Decimal("0")
    cv_net_usdt = Decimal("0")

    capital = family_capital or {}
    receipts = capital.get("receipts") or []
    covered = capital.get("windows") or []
    receipt_keys = set()
    for receipt in receipts:
        ts_ms, currency, change = receipt["time_ms"], receipt["currency"], receipt["change"]
        # Old caches can contain verified receipts without a recorded coverage window.
        receipt_keys.add((ts_ms // 1000, currency, abs(change)))
        value = receipt["value"]
        if value is None:
            value = transfer_usd(currency, change, ts_ms, transfer_prices)
        has_internal = True
        if value is None:
            internal_priced = False
            unpriced_principal_assets.add(currency)
            net_incomplete = True
        else:
            internal_net += value
            daily_ext_flow[fmt_bj(norm_sec(ts_ms), "%Y-%m-%d")] += value

    for sb_row in spot_account_book:
        ccy_sb = str(sb_row.get("currency") or "").strip().upper()
        tp = str(sb_row.get("type") or "")
        cd = str(sb_row.get("code") or "")
        chg = dec(sb_row.get("change"))
        if is_subaccount_transfer(tp, cd):
            if book_status_ok(sb_row):
                ts_ms = norm_ms(sb_row.get("time"))
                if (ts_ms // 1000, ccy_sb, abs(chg)) in receipt_keys or any(left <= ts_ms <= right for left, right in covered):
                    continue
                has_internal = True
                value = transfer_usd(ccy_sb, chg, sb_row.get("time"), transfer_prices)
                if value is None:
                    internal_priced = False
                    unpriced_principal_assets.add(ccy_sb)
                    net_incomplete = True
                else:
                    internal_net += value
                    ts = norm_sec(sb_row.get("time"))
                    if ts > 0:
                        daily_ext_flow[fmt_bj(ts, "%Y-%m-%d")] += value
            continue
        kind = external_flow_kind(tp, cd, chg)
        if kind:
            if not book_status_ok(sb_row):
                continue
            if kind in {"buy", "sell"}:
                # The spot book records the delivered currency and quantity only.
                value = fiat_order_usd(ccy_sb, chg)
            else:
                value = transfer_usd(ccy_sb, chg, sb_row.get("time"), transfer_prices)
            if value is None:
                unpriced_principal_assets.add(ccy_sb)
                net_incomplete = True
                if kind == "buy":
                    fiat_buy_incomplete = True
                continue
            if kind == "buy":
                c2c_in_usd += value
            flow = -abs(value) if kind in {"out", "sell"} else value
            gate_net_principal_usd += flow
            if flow:
                has_valued_external_flow = True
            ts = norm_sec(sb_row.get("time"))
            if ts > 0:
                daily_ext_flow[fmt_bj(ts, "%Y-%m-%d")] += flow
            continue
        if cd == "3503" and tp in {"unknown", ""} and chg > 0 and book_status_ok(sb_row):
            # The public AccountBook code table does not identify this credit.
            ts = norm_sec(sb_row.get("time"))
            unclassified_credits.append({
                "date": fmt_bj(ts, "%Y-%m-%d") if ts > 0 else "",
                "amount": format(chg, "f"), "asset": ccy_sb, "code": cd,
            })
            net_incomplete = True

        if ccy_sb != "USDT":
            continue
        if cd in IPO_CODES:
            ipo_spot_postings.append(sb_row)
            launchpad_net_usdt += chg
            has_launchpad_flow = True
        elif tp in ("lend", "redeem") or cd in ("686", "687", "688", "150349"):
            earn_ledger_usdt += chg
        elif tp in ("cv_buy", "cv_sell"):
            cv_net_usdt += chg

    if has_launchpad_flow:
        unmatched = unbooked_ipo_postings(ipo_spot_postings, stock_transactions.values())
        missing_net = sum((dec(r.get("change")) for r in unmatched), Decimal("0"))
        if missing_net:
            latest_ipo_ms = max(norm_ms(r.get("time")) for r in unmatched)
            stock_bundle.cash_ledger.append(
                {
                    "venue_id": "gate",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_ms": latest_ipo_ms,
                    "time_str": fmt_bj(norm_sec(latest_ipo_ms), "%Y-%m-%d %H:%M"),
                    "flow_id": "gate:ipo:spot-net",

                    "type": "IPO Subscription Net Debit",
                    "type_zh": "股票打新认购净扣款",
                    "symbol": "USDT",
                    "change": f"{missing_net:+.2f} USDT",
                }
            )

    gate_manual_book_usd = sum((dec(r["gate_book_pnl_usd"]) for r in internal_records), Decimal("0")) + gate_open_upl
    booked_wallets = {c.wallet_index for group in booked_groups for c in group.credits}
    wallet_receipts = [dict(r, own_fill=True) if r.get("wallet_index") in booked_wallets else r
                       for r in rebate_context.get("cash", [])]
    unassigned_receipts = list(rebate_context.get("unassigned_rebate_receipts", []))
    for group in rebate_context.get("order_groups", []):
        if group not in booked_groups:
            unassigned_receipts.extend({**_group_receipt(rebate_context, c, "unknown"), "source_type": "pu_rebate",
                                        "source_id": c.source_id} for c in group.credits)
    # A new deposit after a redemption starts a new observed funding period.
    # Keep the gap between sessions and all cash after a settled wallet out.
    periods = []
    start = last_redemption = None
    for tr in reversed(pool.copy_transfers):
        ts = tr["time_ms"]
        if tr["source_type"] == "fct_out" and Decimal(tr["native_amount"]) < 0:
            if start is not None and last_redemption is not None:
                periods.append((start, last_redemption))
                start = None
            if start is None:
                start = ts
            last_redemption = None
        elif start is not None and tr["source_type"] in {"fct_in", "fct_refund"} and Decimal(tr["native_amount"]) > 0:
            last_redemption = ts
    if start is not None:
        end = norm_ms(now_s) if quant_equity_usd > 0 else last_redemption
        if end is not None:
            periods.append((start, end))
    eligible = rebate_context.get("unmatched_own_futures_ids", set())
    unassigned_receipts = [
        {**r, "copy_estimate_basis": "gate_pool_period"}
        if r.get("source_id") in eligible and any(lo <= r["time_ms"] <= hi for lo, hi in periods) else r
        for r in unassigned_receipts
    ]
    if gate_copy_platform and pool.has_copy_valuation:
        estimated = sum((dec(r["amount"]) for r in unassigned_receipts
                         if r.get("copy_estimate_basis") == "gate_pool_period" and r["currency"] == "USDT"), Decimal(0))
        if estimated:
            gate_copy_platform["net_with_estimated_rebates_usd"] = f2(copy_book_pnl + estimated, 2)
    if rebate_context:
        gate_manual_settled_reb_usd = sum((r["amount"] for r in wallet_receipts if r["own_fill"]), Decimal(0))
    else:
        gate_manual_settled_reb_usd = sum((dec(r["settled_rebate_usd"]) for r in internal_records), Decimal(0))
    gate_manual_net_usd = gate_manual_book_usd + gate_manual_settled_reb_usd
    other_rebates_received = sum((r["amount"] for r in wallet_receipts if not r["own_fill"]), Decimal(0))

    gate_real_stock_net_usd = (launchpad_net_usdt + stock_equity_usd) if has_launchpad_flow else dec(stk_assets.get("position_pnl"))
    gate_stock_net_usd = gate_real_stock_net_usd + gate_spot_stk_net
    earn_all_usd = earn_ledger_usdt + finance_equity_usd

    uni_balances = uni.get("balances") if isinstance(uni, Mapping) else None
    usdt_bal_obj = (uni_balances or {}).get("USDT") if isinstance(uni_balances, Mapping) else None
    if isinstance(usdt_bal_obj, Mapping) and (
        usdt_bal_obj.get("equity") is not None
        or usdt_bal_obj.get("available") is not None
        or usdt_bal_obj.get("freeze") is not None
    ):
        usdt_eq_val = dec(usdt_bal_obj.get("equity"))
        usdt_spot_cash = (
            usdt_eq_val
            if usdt_eq_val > 0
            else (dec(usdt_bal_obj.get("available")) + dec(usdt_bal_obj.get("freeze") or usdt_bal_obj.get("locked")))
        )
        non_usdt_equity = max(Decimal("0"), unified_equity_usd - usdt_spot_cash - gate_spot_stk_val)
    else:
        non_usdt_equity = Decimal("0")

    use_equity_and_flows = gate_net_principal_usd > 0 or (
        has_valued_external_flow and (has_valid_wt_total or gate_total_equity_usd > 0)
    )
    is_child = capital.get("is_child") if capital else scope.get_kv("account_role") == "subaccount"
    uncertain_funding = not receipts and not has_valued_external_flow and not internal_net and (
        has_internal or (is_child and gate_total_equity_usd != 0)
    )
    use_equity_and_flows = internal_priced and not uncertain_funding and (
        use_equity_and_flows or (has_internal and has_valid_wt_total)
    )
    incomplete_internal_basis = uncertain_funding or not internal_priced or (has_internal and not use_equity_and_flows)
    if incomplete_internal_basis:
        net_incomplete = True
    # Non-USDT wallet value can be the transferred asset itself.
    non_usdt_tokens_usd = Decimal("0") if incomplete_internal_basis else non_usdt_equity
    if use_equity_and_flows:
        gate_only_net_pnl_usd = gate_total_equity_usd - gate_net_principal_usd - internal_net
        fx_and_voucher_adj_usd = gate_only_net_pnl_usd - (
            gate_manual_net_usd + other_rebates_received + copy_book_pnl + gate_stock_net_usd + earn_all_usd + non_usdt_tokens_usd
        )
    else:
        pv_dnw = dec(
            ((fa.get("history") or {}) if isinstance(fa, Mapping) else {}).get("pv_dnw")
            or ((fa.get("history") or {}) if isinstance(fa, Mapping) else {}).get("dnw")
        )
        # The futures wallet deposit may be the other leg of unverified sub-account funding.
        fx_and_voucher_adj_usd = cv_net_usdt + (0 if incomplete_internal_basis else pv_dnw)
        gate_only_net_pnl_usd = (
            gate_manual_net_usd + other_rebates_received + copy_book_pnl + gate_stock_net_usd + earn_all_usd + non_usdt_tokens_usd + fx_and_voucher_adj_usd
        )

    eq_2dp = f2(gate_total_equity_usd, 2)
    prin_2dp = f2(gate_net_principal_usd, 2)
    pnl_2dp = round(eq_2dp - prin_2dp - f2(internal_net, 2), 2) if use_equity_and_flows else f2(gate_only_net_pnl_usd, 2)

    reconcile_streams: list[dict[str, Any]] = [
        {
            "key": "manual_futures",
            "title_zh": "Gate 手操合约实收净盈亏",
            "label_zh": "Gate 手操合约实收净盈亏",
            "detail_zh": f"Gate {len(internal_records)} 笔平仓及浮盈 {gate_manual_book_usd:+.2f} U + 合伙人返佣 +{gate_manual_settled_reb_usd:.2f} U",
            "amount_usd": f2(gate_manual_net_usd, 2),
        },
        {
            "key": "copy_trading",
            "title_zh": "Gate 实盘跟单综合净赚",
            "label_zh": "Gate 实盘跟单综合净赚",
            "detail_zh": f"跟单池浮盈 {copy_book_pnl:+.2f} U",
            "amount_usd": f2(copy_book_pnl, 2),
        },
        {
            "key": "stock",
            "title_zh": "Gate 股票打新与持仓净赚",
            "label_zh": "Gate 股票打新与持仓净赚",
            "detail_zh": (
                f"认购净扣 {launchpad_net_usdt:+.2f} U + 当前股票市值 {stock_equity_usd:.2f} U"
                if has_launchpad_flow
                else f"当前股票持仓浮盈 {dec(stk_assets.get('position_pnl')):+.2f} U"
            ),
            "amount_usd": f2(gate_stock_net_usd, 2),
        },
        {
            "key": "earn",
            "title_zh": "余币宝与理财奖励利息",
            "label_zh": "余币宝与理财奖励利息",
            "detail_zh": "定期/新手理财利息 + 余币宝赎回收益 + 活动加息奖励",
            "amount_usd": f2(earn_all_usd, 2),
        },
        {
            "key": "airdrop_tokens",
            "title_zh": "Gate 空投及非U代币现值",
            "label_zh": "Gate 空投及非U代币现值",
            "detail_zh": f"统一账户内 WLFI / GT 等空投代币折合估值 {non_usdt_tokens_usd:.2f} U",
            "amount_usd": f2(non_usdt_tokens_usd, 2),
        },
        {
            "key": "fx_voucher_adj",
            "title_zh": "Gate 闪兑点差与体验券微调",
            "label_zh": "Gate 闪兑点差与体验券微调",
            "detail_zh": f"USD1 闪兑 {cv_net_usdt:+.2f} U 及体验券/结算尾差校准",
            "amount_usd": f2(fx_and_voucher_adj_usd, 2),
        },
    ]
    if other_rebates_received:
        # The final FX/voucher component absorbs the cent rounding residual.
        reconcile_streams.insert(-1, {
            "key": "gate_rebate_receipts", "title_zh": "Gate 钱包实收合伙人返佣", "label_zh": "Gate 钱包实收合伙人返佣",
            "detail_zh": "钱包已入账，包含其他账户成交产生及来源待确认的佣金",
            "label": "Gate Partner Rebates Received", "detail": "Wallet credits from linked accounts or unassigned sources",
            "amount_usd": f2(other_rebates_received, 2),
        })
    reconcile_streams = clamp_reconcile_streams_to_target(
        reconcile_streams,
        pnl_2dp,
        fallback_key="fx_voucher_adj",
        fallback_label_zh="Gate 闪兑点差与体验券微调",
        fallback_detail_zh="体验券与结算尾差校准",
    )

    whole_daily_pnl, daily_comp = build_gate_daily_pnl(
        GateDailyTotals(
            gate_total_equity_usd=gate_total_equity_usd,
            quant_equity_usd=quant_equity_usd,
            stock_equity_usd=stock_equity_usd,
            gate_only_net_pnl_usd=gate_only_net_pnl_usd,
            gate_manual_net_usd=gate_manual_net_usd,
            gate_stock_net_usd=gate_stock_net_usd,
            other_rebates_received=other_rebates_received,
            gate_open_upl=gate_open_upl,
            gate_spot_stk_net=gate_spot_stk_net,
            earn_all_usd=earn_all_usd,
            non_usdt_tokens_usd=non_usdt_tokens_usd,
            copy_book_pnl=copy_book_pnl,
        ),
        today_bj_str=fmt_bj(now_s, "%Y-%m-%d"),
        spot_account_book=spot_account_book, wallet_receipts=wallet_receipts,
        internal_records=internal_records, rebate_context=rebate_context,
        eod_snapshots=eod_snapshots, daily_ext_flow=daily_ext_flow,
        copy_deposit_days=pool.copy_deposit_days, stock_deals=stock_deals,
        has_launchpad_flow=has_launchpad_flow, incomplete_internal_basis=incomplete_internal_basis,
    )

    # Gate Spot Holdings
    raw_spot_rows: list[tuple[str, float, float, str]] = []
    if isinstance(uni_balances, Mapping):
        for coin, row in uni_balances.items():
            if not isinstance(row, Mapping):
                continue
            q = float(row.get("equity") or 0.0) if float(row.get("equity") or 0.0) > 0 else (
                float(row.get("available") or 0.0) + float(row.get("freeze") or 0.0)
            )
            raw_spot_rows.append((str(coin), q, 0.0, "UNIFIED"))

    wallet_balances = build_spot_wallet_balances(
        raw_spot_rows,
        venue_id="gate",
        venue_name=meta.display_name,
        color_token=meta.color_token,
        spot_prices=px_map,
        excluded_symbols={h["symbol"] for h in stock_bundle.holdings if h["channel"] == "1:1 Stock Token"},
    )

    fa_pos_m = dec(fa.get("position_margin")) if isinstance(fa, Mapping) else Decimal("0")
    fa_ord_m = dec(fa.get("order_margin")) if isinstance(fa, Mapping) else Decimal("0")
    fa_upnl = dec(fa.get("unrealised_pnl")) if isinstance(fa, Mapping) else Decimal("0")
    fa_tot_plus_upnl = (dec(fa.get("total")) + fa_upnl) if (isinstance(fa, Mapping) and fa.get("total") is not None) else Decimal("0")
    fa_comp_sum = gate_futures_available_usd + fa_pos_m + fa_ord_m + fa_upnl
    wt_fut_amt = dec((wt_details.get("futures") or {}).get("amount"))
    uni_credit_mode = bool(
        (isinstance(fa, Mapping) and fa.get("enable_credit"))
        or str(uni.get("mode") or "").strip().lower() in {"multi_currency", "portfolio", "single_currency"}
    )
    uni_usdt_eq = (
        dec(usdt_bal_obj.get("equity") or usdt_bal_obj.get("cross_balance"))
        if (uni_credit_mode and isinstance(usdt_bal_obj, Mapping))
        else Decimal("0")
    )
    raw_gate_fut_eq = max(Decimal("0"), wt_fut_amt, fa_tot_plus_upnl, fa_comp_sum, uni_usdt_eq)
    gate_max_fut = max(
        Decimal("0"),
        gate_total_equity_usd - quant_equity_usd - stock_equity_usd - gate_spot_stk_val - finance_equity_usd - non_usdt_equity,
    )
    gate_futures_equity_usd = min(gate_max_fut, raw_gate_fut_eq)

    return VenueLedgerBundle(
        venue_id="gate",
        exchange_card={
            "venue_id": "gate",
            "display_name": meta.display_name,
            "display_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "connected": True,
            "equity_usd": eq_2dp,
            "fiat_buy_usd": reported_fiat_buys(c2c_in_usd, fiat_buy_incomplete),
            "fiat_buy_incomplete": fiat_buy_incomplete,
            "net_principal_incomplete": net_incomplete,
            "net_principal_unpriced_assets": sorted(unpriced_principal_assets),
            "net_principal_unclassified_codes": sorted({row["code"] for row in unclassified_credits}),
            "net_principal_unclassified_credits": sorted(unclassified_credits, key=lambda row: row["date"], reverse=True),
            "net_principal_usd": prin_2dp,
            "net_pnl_usd": pnl_2dp,
            "futures_equity_usd": f2(gate_futures_equity_usd, 2),
            "available_margin_usd": f2(gate_futures_available_usd, 2),
            "trade_count": len(public_trades),
            "rebate_rate_pct": f2(taker_reb_rate * Decimal("100"), 1),
            "discount_rate_pct": 0.0,
            "capabilities": meta.capabilities.model_dump(),
        },
        trades=public_trades,
        open_positions=open_positions,
        spot_holdings=spot_holdings_from_wallets(wallet_balances),
        spot_wallet_balances=wallet_balances,
        reconcile_streams=reconcile_streams,
        daily_pnl=dict(whole_daily_pnl),
        daily_components={d: dict(c) for d, c in daily_comp.items()},
        copy_statement=_build_copy_statement(
            scope, live_bundle, futures_trades, partner_rebates, spot_account_book, quant_equity_usd, meta,
        ),
        copy_trading=VenueCopyBundle(
            has_copy_trading=has_gate_copy,
            invested_usd=f2(pool.gross_copy_principal, 2) if has_gate_copy else 0.0,
            active_equity_usd=f2(quant_equity_usd, 2) if has_gate_copy else 0.0,
            book_pnl_usd=f2(copy_book_pnl, 2) if has_gate_copy else 0.0,
            rebate_usd=0.0,
            combined_pnl_usd=f2(copy_book_pnl, 2) if has_gate_copy else 0.0,
            platform=gate_copy_platform,
            transfers=pool.copy_transfers if has_gate_copy else [],
            rebates=[],
        ),
        stocks=stock_bundle,
        fee_context={
            "unassigned_rebate_receipts": unassigned_receipts,
            "maker_reb_rate": maker_reb_rate,
            "taker_reb_rate": taker_reb_rate,
        },
    )
