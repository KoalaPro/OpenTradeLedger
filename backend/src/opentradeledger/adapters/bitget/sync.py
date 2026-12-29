"""Independent read-only sync module for Bitget (`venue_id = 'bitget'`)."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.bitget.balances import funding_units
from opentradeledger.adapters.balance_validation import require_wallet_cache
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.bitget.stock_flows import archive_stock_history
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.adapters.bitget.accounting import bitget_classic_equity, bitget_principal_flows, bitget_uta_equity
from opentradeledger.adapters.bitget.client import valid_funding_assets
from opentradeledger.core.perp_catalog import sync_venue_perp_catalog
from opentradeledger.core.venue_primitives import dec, norm_ms, normalize_contract_symbol, record_observed_leverages

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

FULL_BACKFILL_LOOKBACK_SEC = 365 * 86400
INCREMENTAL_LOOKBACK_SEC = 7 * 86400


async def sync_bitget_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    scope = store.venue_scope("bitget")
    backfill_done = bool(scope.get_kv("backfill_completed", False))
    do_full = force_full or (not backfill_done)
    since_sec = now_s - (FULL_BACKFILL_LOOKBACK_SEC if do_full else INCREMENTAL_LOOKBACK_SEC)

    fp_before = (
        scope.count_records("positions_history"),
        scope.count_records("fills"),
        scope.count_records("bills"),
    )

    live = await client.fetch_live_overview_bundle()
    if live.get("_invalid_wallet_fields"):
        require_wallet_cache(
            live, scope.get_kv("live_bundle"),
            {"funding_assets": valid_funding_assets},
        )
    bg_mode = str(live.get("account_mode") or "UTA")

    trade_history_backfill = do_full or (
        bg_mode == "UTA" and not scope.get_kv("trade_history_90d_v1")
    )
    trade_since_sec = now_s - 90 * 86400 if trade_history_backfill else since_sec
    history_warnings: list[str] = []
    pos_hist = await client.fetch_history_positions(
        since_sec=trade_since_sec, account_mode=bg_mode, warnings_out=history_warnings,
    )
    fills = await client.fetch_fills(
        since_sec=trade_since_sec, account_mode=bg_mode, warnings_out=history_warnings,
    )
    orders = await client.fetch_orders_history(
        since_sec=trade_since_sec, account_mode=bg_mode, warnings_out=history_warnings,
    )
    # Older snapshots have no coverage evidence for external transfers.
    transfer_warnings: list[str] = []
    coverage = scope.get_kv("transfer_history_v1", {})
    previous = coverage.get("last_success_sec") if coverage.get("account_mode") == bg_mode else None
    transfer_since = min(since_sec, int(previous) - 60) if previous else now_s - FULL_BACKFILL_LOOKBACK_SEC
    financial_backfill = do_full or (
        bg_mode == "UTA" and not scope.get_kv("financial_history_v2")
        and now_s - int(scope.get_kv("financial_history_attempt_sec") or 0) >= 86400
    )
    bills = await client.fetch_financial_bills(
        since_sec=now_s - FULL_BACKFILL_LOOKBACK_SEC if financial_backfill else since_sec,
        account_mode=bg_mode,
        include_tax_ledger=financial_backfill, transfer_since_sec=transfer_since, warnings_out=transfer_warnings,
    )

    scope.upsert_records(
        "positions_history",
        pos_hist,
        key_fn=lambda r, i: str(r.get("positionId") or f"{r.get('symbol')}_{r.get('uTime') or r.get('updatedTime') or 0}_{i}"),
        ts_fn=lambda r: float(r.get("updatedTime") or r.get("uTime") or r.get("utime") or r.get("createdTime") or r.get("cTime") or 0),
    )
    scope.upsert_records(
        "fills",
        fills,
        key_fn=lambda r, i: str(r.get("execId") or r.get("tradeId") or f"{r.get('orderId')}_{r.get('cTime') or 0}_{i}"),
        ts_fn=lambda r: float(r.get("createdTime") or r.get("updatedTime") or r.get("cTime") or r.get("execTime") or 0),
    )
    scope.upsert_records(
        "orders",
        orders,
        key_fn=lambda r, i: str(r.get("orderId") or f"{r.get('symbol')}_{r.get('cTime') or 0}_{i}"),
        ts_fn=lambda r: float(r.get("updatedTime") or r.get("createdTime") or r.get("cTime") or 0),
    )
    def _bill_key(r: dict[str, Any], i: int) -> str:
        src = r.get("_source") or r.get("_category") or "bg"
        bid = r.get("orderId") or r.get("billId") or r.get("id") or f"{r.get('ts') or 0}_{i}"
        return f"{src}_{bid}"

    scope.upsert_records(
        "bills",
        bills,
        key_fn=_bill_key,
        ts_fn=lambda r: float(r.get("ts") or r.get("createdTime") or r.get("cTime") or r.get("updatedTime") or 0),
    )
    points = ((coin, when) for coin, quantity, when in bitget_principal_flows(scope.load_records("bills")) if quantity)
    await update_transfer_prices(scope, points, lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s)
    prev_live = scope.get_kv("live_bundle")
    live = dict(live) if isinstance(live, dict) else {}
    failed_fields = [str(x) for x in (live.pop("_failed_fields", None) or ()) if x]
    warnings = [str(w) for w in (live.get("_warnings") or ()) if w] + history_warnings + transfer_warnings
    warnings.extend(await archive_stock_history(scope, client, live, prev_live or {}, now_s, do_full))
    if warnings:
        live["_warnings"] = warnings
    if isinstance(prev_live, dict) and failed_fields:
        for fk in failed_fields:
            if fk in prev_live and prev_live[fk]:
                live[fk] = prev_live[fk]
    scope.set_kv("live_bundle", live)
    if "futures_positions" not in failed_fields:
        bg_obs: list[tuple[str, str, Decimal, int]] = []
        for pos in live.get("futures_positions") or []:
            if not isinstance(pos, dict):
                continue
            qty = abs(dec(pos.get("total") or pos.get("size") or pos.get("pos")))
            lev = dec(pos.get("leverage") or pos.get("lever"))
            if qty <= Decimal("1e-9") or lev <= 0:
                continue
            sym = normalize_contract_symbol(str(pos.get("symbol") or ""))
            h_side = str(pos.get("holdSide") or pos.get("posSide") or "long").lower()
            side = "SHORT" if "short" in h_side else "LONG"
            upd = norm_ms(pos.get("uTime") or pos.get("updatedTime") or pos.get("cTime") or 0)
            bg_obs.append((sym, side, lev, upd))
        record_observed_leverages(scope, bg_obs, now_s=now_s)

    syms = {str(p.get("symbol") or "").strip().upper() for p in pos_hist if p.get("symbol")}
    if syms and (do_full or not scope.get_kv("fee_rates", None)):
        rates = await client.fetch_symbol_fee_rates(sorted(syms), account_mode=bg_mode)
        if rates:
            scope.set_kv("fee_rates", rates)

    scope.set_kv("transfer_history_v1", {
        "account_mode": bg_mode, "last_success_sec": previous if transfer_warnings else now_s,
        "complete": not transfer_warnings,
    })
    if financial_backfill:
        scope.set_kv("financial_history_attempt_sec", now_s)
        scope.set_kv("financial_history_v2", not transfer_warnings)
    if trade_history_backfill and bg_mode == "UTA" and not history_warnings:
        scope.set_kv("trade_history_90d_v1", True)
    if (
        scope.count_records("positions_history") > 0
        or scope.count_records("fills") > 0
        or live.get("current_positions")
        or live.get("futures_positions")
    ):
        await sync_venue_perp_catalog(scope, client, now_s=now_s, force=do_full)
    scope.set_kv("backfill_completed", True)

    eq_val = float(bitget_classic_equity(live) if bg_mode == "CLASSIC" else bitget_uta_equity(live.get("uta_assets")))
    for fa_item in live.get("funding_assets") or []:
        c_fa = str(fa_item.get("coin") or "").upper()
        q_fa = float(funding_units(fa_item))
        if q_fa > 0:
            px_fa = (
                1.0
                if c_fa in ("USDT", "USDC", "FDUSD", "USD1", "USD")
                else float((live.get("spot_tickers") or {}).get(c_fa) or 0.0)
            )
            eq_val += q_fa * px_fa
    sb_live = live.get("stock_bundle") or {}
    sp_acc = sb_live.get("stockplus_account") or {}
    if isinstance(sp_acc, dict):
        eq_val += float(
            sp_acc.get("totalEquity")
            or sp_acc.get("netLiquidationValue")
            or sp_acc.get("equity")
            or sp_acc.get("cashBalance")
            or 0.0
        )
    has_open = bool(
        live.get("current_positions")
        or live.get("futures_positions")
        or live.get("open_orders")
        or live.get("futures_open_orders")
        or sb_live.get("stockplus_positions")
    )
    fp_after = (
        scope.count_records("positions_history"),
        scope.count_records("fills"),
        scope.count_records("bills"),
    )
    return VenueSyncOutcome(
        equity_usd=eq_val,
        has_open_activity=has_open,
        fp_before=fp_before,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=warnings,
    )
