"""Independent read-only sync module for Gate (`venue_id = 'gate'`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.gate.stock_markets import MARKETS, deal_key, order_id, position_market
from opentradeledger.adapters.gate.stock_flows import archive_stock_history, transaction_key
from opentradeledger.adapters.gate.subaccounts import sync_subaccounts
from opentradeledger.adapters.gate.cashflows import book_status_ok, external_flow_kind, is_subaccount_transfer
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.adapters.gate.client import GateApiHttpError, GateReadOnlyClient
from opentradeledger.core.venue_primitives import dec, fmt_bj

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

FULL_BACKFILL_LOOKBACK_SEC = 365 * 86400
INCREMENTAL_LOOKBACK_SEC = 7 * 86400


def _dedup_partner_rebates(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    per_ts_occ: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda x: (int(x.get("commission_time") or 0), str(x.get("commission_amount") or ""))):
        uid = str(r.get("_rebate_uid") or "").strip()
        if not uid:
            base_k = f"{r.get('commission_time')}_{r.get('commission_amount')}_{r.get('commission_asset')}_{r.get('source')}"
            occ = per_ts_occ.get(base_k, 0) + 1
            per_ts_occ[base_k] = occ
            uid = f"{base_k}#{occ}"
        out.append({**dict(r), "_rebate_uid": uid})
    return out


async def sync_gate_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    scope = store.venue_scope("gate")
    backfill_done = bool(scope.get_kv("backfill_completed", False))
    do_full = force_full or (not backfill_done)
    since_sec = now_s - (FULL_BACKFILL_LOOKBACK_SEC if do_full else INCREMENTAL_LOOKBACK_SEC)

    fp_before = (
        scope.count_records("futures_closes"),
        scope.count_records("futures_trades"),
        scope.count_records("partner_rebates"),
        scope.count_records("spot_account_book"),
    )

    live_bundle = await client.fetch_live_overview_bundle()
    specs = scope.get_kv("contract_specs", {})
    fetched_specs = None
    if not specs or do_full:
        fetched_specs = await client.fetch_contract_specs()

    closes = await client.fetch_futures_closes(since_sec=since_sec)
    trades = await client.fetch_futures_trades(since_sec=since_sec)
    order_backfill = do_full or (
        not scope.get_kv("order_timerange_backfilled")
        and now_s - int(scope.get_kv("order_history_attempt_sec") or 0) >= 86400
    )
    orders = await client.fetch_futures_finished_orders(
        since_sec=now_s - FULL_BACKFILL_LOOKBACK_SEC if order_backfill else since_sec,
    )
    rebates = _dedup_partner_rebates(await client.fetch_partner_rebates(since_sec=since_sec))
    full_spot_book = do_full or not scope.get_kv("spot_window_backfill_v3", False)
    last_spot_sync = int(scope.get_kv("spot_book_synced_sec", 0) or 0)
    spot_since_sec = now_s - FULL_BACKFILL_LOOKBACK_SEC if full_spot_book else min(since_sec, last_spot_sync or since_sec)
    spot_book = await client.fetch_spot_account_book(since_sec=spot_since_sec, max_pages=20 if full_spot_book else 4)
    spot_book_warnings = getattr(client, "spot_book_warnings", [])
    stock_order_warnings: list[str] = []
    stock_tx_warnings: list[str] = []
    if isinstance(client, GateReadOnlyClient):
        # Avoid one request per settled order every sync. Retry partially fetched
        # orders until archived trade quantities add up to the exchange's fill volume.
        known = defaultdict(Decimal)
        archived = {deal_key(r): r for r in scope.load_records("stock_deals") if deal_key(r)}
        for deal in archived.values():
            known[str(deal.get("order_id") or "")] += dec(deal.get("quantity"))
        stk_orders, stk_deals = await client.fetch_stock_orders_and_deals(
            max_pages=10 if do_full else 2, known_quantities=known, warnings_out=stock_order_warnings,
        )
        last = scope.get_kv("stock_receipts_checked_sec", 0)
        if do_full and last:
            scope.set_kv("stock_receipts_checked_sec", 0)
        receipt_start = min(now_s, last) - 86400 if last and not do_full else None
        stk_txs = await client.fetch_stock_transactions(
            since_sec=receipt_start, until_sec=now_s, warnings_out=stock_tx_warnings,
        )
    else:
        stk_orders, stk_deals = await client.fetch_stock_orders_and_deals(max_pages=10 if do_full else 2)
        stk_txs = await client.fetch_stock_transactions()

    scope.upsert_records(
        "futures_closes",
        closes,
        key_fn=lambda r: f"{r.get('contract')}_{int(float(r.get('first_open_time') or 0))}_{int(float(r.get('time') or 0))}_{r.get('side')}",
        ts_fn=lambda r: float(r.get("time") or 0),
    )
    scope.upsert_records(
        "futures_trades",
        trades,
        key_fn=lambda r, i: str(r.get("id") or f"{r.get('order_id')}_{r.get('create_time')}_{i}"),
        ts_fn=lambda r: float(r.get("create_time") or 0),
    )
    scope.upsert_records(
        "futures_orders",
        [o for o in orders if o.get("id")],
        key_fn=lambda r: str(r.get("id") or ""),
        ts_fn=lambda r: float(r.get("create_time") or 0),
    )
    scope.upsert_records(
        "partner_rebates",
        rebates,
        key_fn=lambda r: str(r.get("_rebate_uid") or ""),
        ts_fn=lambda r: float(r.get("commission_time") or 0),
    )
    scope.upsert_records(
        "spot_account_book",
        spot_book,
        key_fn=lambda r, i: str(r.get("id") or f"{r.get('time')}_{r.get('type')}_{i}"),
        ts_fn=lambda r: float(r.get("time") or 0),
    )
    scope.upsert_records(
        "stock_orders",
        [o for o in stk_orders if order_id(o)],
        key_fn=order_id,
        ts_fn=lambda r: float(r.get("time_setup") or r.get("create_time") or 0),
    )
    scope.upsert_records(
        "stock_deals",
        stk_deals,
        key_fn=lambda r, i: deal_key(r) or f"{r.get('order_id')}_{i}",
        ts_fn=lambda r: float(r.get("time") or r.get("create_time") or 0),
    )
    scope.upsert_records(
        "stock_transaction_legs",
        stk_txs,
        key_fn=transaction_key,
        ts_fn=lambda r: float(r.get("time") or 0),
    )

    if not stock_tx_warnings:
        scope.set_kv("stock_receipts_checked_sec", now_s)
    if fetched_specs:
        scope.set_kv("contract_specs", fetched_specs)
    prev_live = scope.get_kv("live_bundle")
    live_bundle = dict(live_bundle) if isinstance(live_bundle, dict) else {}
    failed_fields = [str(x) for x in (live_bundle.pop("_failed_fields", None) or ()) if x]
    warnings = [str(w) for w in (live_bundle.get("_warnings") or ()) if w]
    if isinstance(client, GateReadOnlyClient):
        warnings.extend(await sync_subaccounts(client, store, live_bundle, now_s, force_full, FULL_BACKFILL_LOOKBACK_SEC))
    flow_points = []
    for row in scope.load_records("spot_account_book"):
        tp, code = str(row.get("type") or ""), str(row.get("code") or "")
        if book_status_ok(row) and (is_subaccount_transfer(tp, code) or external_flow_kind(tp, code, dec(row.get("change"))) in {"in", "out"}):
            flow_points.append((str(row.get("currency") or ""), row.get("time")))
    flow_points.extend(
        (row["currency"], row["time_ms"]) for row in scope.load_records("gate_subaccount_transfers")
        if str(row.get("status") or "success").lower() == "success"
    )
    await update_transfer_prices(scope, flow_points, lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s)
    warnings.extend(stock_order_warnings)
    warnings.extend(stock_tx_warnings)
    warnings.extend(await archive_stock_history(scope, client, live_bundle, prev_live or {}, now_s, do_full))
    warnings.extend(getattr(client, "finished_order_warnings", []))
    if spot_book_warnings:
        warnings.extend(spot_book_warnings)
    if warnings:
        live_bundle["_warnings"] = warnings
    missing_balances = set(failed_fields)
    if (live_bundle.get("unified") or {}).get("mode") == "classic":
        missing_balances.add("unified")
    if not isinstance(prev_live, dict) and {"wallet_total", "unified", "futures_account"} <= missing_balances:
        raise GateApiHttpError(
            200,
            "/wallet/total_balance",
            "; ".join(warnings) or "Malformed Gate balance payload",
        )
    if isinstance(prev_live, dict) and failed_fields:
        missing_markets = {key.split(":", 1)[1] for key in failed_fields if key.startswith("stock_positions:")}
        if missing_markets:
            for previous in prev_live.get("stock_positions") or []:
                market = position_market(previous)
                if market in missing_markets or (not market and missing_markets == MARKETS.keys()):
                    live_bundle["stock_positions"].append(previous)
        for fk in failed_fields:
            if fk in prev_live and prev_live[fk]:
                live_bundle[fk] = prev_live[fk]
    scope.set_kv("live_bundle", live_bundle)
    scope.set_kv("backfill_completed", True)
    if order_backfill:
        scope.set_kv("order_history_attempt_sec", now_s)
        scope.set_kv("order_timerange_backfilled", not getattr(client, "finished_order_warnings", []))
    if not spot_book_warnings:
        scope.set_kv("spot_book_synced_sec", now_s)
    scope.set_kv("spot_window_backfill_v3", not spot_book_warnings)
    scope.set_kv("gate_decimal_trades_v2", True)

    wt_g = live_bundle.get("wallet_total") or {}
    wt_tot_obj = wt_g.get("total") if isinstance(wt_g, dict) else None
    has_wt_amount = isinstance(wt_tot_obj, dict) and wt_tot_obj.get("amount") is not None
    det_g = (wt_g.get("details") or {}) if isinstance(wt_g, dict) else {}
    stk_assets_g = live_bundle.get("stock_assets") or {}
    q_now = float((det_g.get("quant") or {}).get("amount") or 0.0)
    s_now = float(
        stk_assets_g.get("equity")
        or stk_assets_g.get("total_equity")
        or (det_g.get("tradfi_spot") or {}).get("amount")
        or 0.0
    )
    if has_wt_amount:
        eq_now = float(wt_tot_obj.get("amount") or 0.0)
    else:
        uni_g = live_bundle.get("unified") or {}
        fa_g = live_bundle.get("futures_account") or {}
        uni_eq_g = float(
            uni_g.get("unified_account_total_equity")
            or uni_g.get("total_equity_usd")
            or 0.0
        )
        if uni_eq_g <= 0 and isinstance(uni_g.get("balances"), dict):
            for ccy_u, b_u in uni_g["balances"].items():
                if not isinstance(b_u, dict):
                    continue
                eq_u = float(b_u.get("equity_usd") or 0.0)
                if eq_u > 0:
                    uni_eq_g += eq_u
                elif str(ccy_u).strip().upper() in ("USDT", "USDC", "USD1", "FDUSD", "USD"):
                    uni_eq_g += float(b_u.get("equity") or 0.0) or (
                        float(b_u.get("available") or 0.0) + float(b_u.get("freeze") or b_u.get("locked") or 0.0)
                    )
        fa_eq_g = (
            float(fa_g.get("total") or 0.0) + float(fa_g.get("unrealised_pnl") or 0.0)
            if isinstance(fa_g, dict) and fa_g.get("total") is not None
            else float(fa_g.get("available") or 0.0) if isinstance(fa_g, dict) else 0.0
        )
        uni_credit_g = bool(
            (isinstance(fa_g, dict) and fa_g.get("enable_credit"))
            or str(uni_g.get("mode") or "").strip().lower() in {"multi_currency", "portfolio", "single_currency"}
        )
        core_eq_g = max(uni_eq_g, fa_eq_g) if (uni_credit_g or uni_eq_g > 0) else (uni_eq_g + fa_eq_g)
        eq_now = core_eq_g + q_now + s_now
    if eq_now > 0:
        day_bj = fmt_bj(now_s, "%Y-%m-%d")
        scope.upsert_records(
            "eod_snapshots",
            [
                {
                    "day_bj": day_bj,
                    "ts_sec": int(now_s),
                    "total_equity": eq_now,
                    "quant_equity": q_now,
                    "stock_equity": s_now,
                }
            ],
            key_fn=lambda r: str(r.get("day_bj") or fmt_bj(float(r.get("ts_sec") or 0), "%Y-%m-%d")),
            ts_fn=lambda r: float(r.get("ts_sec") or 0),
        )
    has_open = bool(
        live_bundle.get("positions")
        or live_bundle.get("futures_positions")
        or live_bundle.get("open_orders")
        or live_bundle.get("futures_open_orders")
        or live_bundle.get("price_orders")
        or live_bundle.get("stock_positions")
        or live_bundle.get("stock_open_orders")
        or q_now >= 1.0
    )
    fp_after = (
        scope.count_records("futures_closes"),
        scope.count_records("futures_trades"),
        scope.count_records("partner_rebates"),
        scope.count_records("spot_account_book"),
    )
    return VenueSyncOutcome(
        equity_usd=eq_now,
        has_open_activity=has_open,
        fp_before=fp_before,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=warnings,
    )
