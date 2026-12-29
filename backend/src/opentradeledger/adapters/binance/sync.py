"""Independent read-only sync module for Binance (`venue_id = 'binance'`)."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.binance.earn import spot_units
from opentradeledger.adapters.balance_validation import require_wallet_cache
from opentradeledger.adapters.spot_trade_activity import cached_stock_bundle
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.core.perp_catalog import sync_venue_perp_catalog
from opentradeledger.core.venue_primitives import dec
from opentradeledger.adapters.binance.order_archive import sync_order_archive
from opentradeledger.adapters.binance.client import BinanceReadOnlyClient, BinanceApiError, valid_spot_balances, valid_wallet_balances

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

FULL_BACKFILL_LOOKBACK_SEC = 365 * 86400
INCREMENTAL_LOOKBACK_SEC = 7 * 86400
MAX_OBSERVED_LEVERAGES = 500
OBSERVED_LEVERAGE_MERGE_GAP_MS = 3600 * 1000


def _record_observed_leverages(
    scope: Any,
    positions: Any,
    *,
    now_s: int,
) -> None:
    if not isinstance(positions, list):
        return
    seen_ms = int(now_s) * 1000
    raw_existing = scope.get_kv("observed_leverages", [])
    entries: list[dict[str, Any]] = [
        dict(item) for item in raw_existing if isinstance(item, dict)
    ] if isinstance(raw_existing, list) else []
    changed = False
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        amt = dec(pos.get("positionAmt"))
        if abs(amt) <= Decimal("1e-9"):
            continue
        lev = dec(pos.get("leverage"))
        if lev <= 0:
            continue
        sym = str(pos.get("symbol") or "").strip().upper().replace("_", "")
        if not sym:
            continue
        raw_pside = str(pos.get("positionSide") or "").strip().upper()
        side = raw_pside if raw_pside in ("LONG", "SHORT") else ("LONG" if amt > 0 else "SHORT")
        lev_f = round(float(lev), 2)
        upd_ms = int(float(pos.get("updateTime") or 0))
        merged = False
        for existing in reversed(entries):
            if existing.get("symbol") == sym and existing.get("side") == side:
                same_lev = abs(float(existing.get("leverage") or 0.0) - lev_f) <= 1e-6
                prev_last = int(existing.get("last_seen_ms") or 0)
                prev_upd = int(existing.get("update_ms") or 0)
                if same_lev and (
                    (0 <= seen_ms - prev_last <= OBSERVED_LEVERAGE_MERGE_GAP_MS)
                    or (upd_ms > 0 and prev_upd == upd_ms)
                ):
                    if seen_ms > prev_last:
                        existing["last_seen_ms"] = seen_ms
                    if upd_ms > prev_upd:
                        existing["update_ms"] = upd_ms
                    merged = True
                    changed = True
                break
        if not merged:
            entries.append(
                {
                    "symbol": sym,
                    "side": side,
                    "leverage": lev_f,
                    "first_seen_ms": seen_ms,
                    "last_seen_ms": seen_ms,
                    "update_ms": upd_ms,
                }
            )
            changed = True
    if changed:
        if len(entries) > MAX_OBSERVED_LEVERAGES:
            entries = entries[-MAX_OBSERVED_LEVERAGES:]
        scope.set_kv("observed_leverages", entries)


async def sync_binance_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    scope = store.venue_scope("binance")
    backfill_done = bool(scope.get_kv("backfill_completed", False))
    do_full = force_full or (not backfill_done)
    since_sec = now_s - (FULL_BACKFILL_LOOKBACK_SEC if do_full else INCREMENTAL_LOOKBACK_SEC)

    fp_before = (
        scope.count_records("fills"),
        scope.count_records("orders"),
        scope.count_records("income"),
        scope.count_records("cashflows"),
    )

    previous_live = scope.get_kv("live_bundle") or {}
    if isinstance(previous_live, dict) and isinstance(client, BinanceReadOnlyClient) and previous_live.get("stock_bundle"):
        live = await client.fetch_live_overview_bundle(previous_stock_bundle=previous_live["stock_bundle"])
    else:
        live = await client.fetch_live_overview_bundle()
    if live.get("_invalid_wallet_fields"):
        invalid = live["_invalid_wallet_fields"]
        try:
            require_wallet_cache(
                live, scope.get_kv("live_bundle"),
                {"wallet_balances": valid_wallet_balances, "spot_balances": valid_spot_balances},
            )
        except ValueError as exc:
            path = "/sapi/v1/asset/wallet/balance" if "wallet_balances" in invalid else "/api/v3/account"
            raise BinanceApiError(200, path, str(exc)) from exc
    acc_mode = str(live.get("account_mode") or "PAPI")
    inc = await client.fetch_um_income(since_sec=since_sec, account_mode=acc_mode)

    active_syms = {
        str(r.get("symbol") or "").strip().upper() for r in inc if r.get("symbol")
    } | {
        str(p.get("symbol") or "").strip().upper()
        for p in (live.get("futures_positions") or [])
        if p.get("symbol")
    }
    fills: list[dict[str, Any]] = []
    ords: list[dict[str, Any]] = []
    fresh_cr: dict[str, Any] = {}
    cached_cr = scope.get_kv("commission_rates", {})
    if not isinstance(cached_cr, dict):
        cached_cr = {}
    if active_syms:
        sym_list = sorted(active_syms)
        try:
            fills = await client.fetch_um_trades_for_symbols(
                sym_list,
                account_mode=acc_mode,
                since_sec=since_sec,
                do_full=do_full,
            )
        except TypeError:
            fills = await client.fetch_um_trades_for_symbols(sym_list, account_mode=acc_mode)
        try:
            ords = await client.fetch_um_orders_for_symbols(
                sym_list,
                account_mode=acc_mode,
                since_sec=since_sec,
                do_full=do_full,
            )
        except TypeError:
            ords = await client.fetch_um_orders_for_symbols(sym_list, account_mode=acc_mode)
        if do_full or not cached_cr:
            fresh_cr = await client.fetch_um_commission_rates(sym_list, account_mode=acc_mode) or {}

    prev_live = scope.get_kv("live_bundle")
    c2c_done = isinstance(prev_live, dict) and prev_live.get("_c2c_history_backfilled") is True
    last_cf_sync = int(scope.get_kv("cashflow_sync_sec", 0) or 0)
    # Older installations finished their other cashflows but read only one C2C page.
    legacy_cf_done = scope.get_kv("copy_cf_v1")
    other_cf_done = bool(scope.get_kv("non_c2c_cashflows_backfilled", legacy_cf_done))
    capital_verified = isinstance(prev_live, dict) and prev_live.get("_capital_history_verified") is True
    wallet_backfilled = bool(scope.get_kv("wallet_activity_history_v2", False))
    cf_full = do_full or not other_cf_done or not capital_verified or not wallet_backfilled
    needs_capital_migration = not isinstance(prev_live, dict) or "_capital_history_verified" not in prev_live
    cf_due = do_full or needs_capital_migration or (now_s - last_cf_sync) >= 300
    cfs: list[dict[str, Any]] = []
    capital_warnings = list((prev_live or {}).get("_capital_history_warnings") or [])
    wallet_warnings = list((prev_live or {}).get("_wallet_activity_warnings") or [])
    if cf_due:
        wallet_warnings.clear()
        capital_warnings.clear()
        cf_since = max(now_s - FULL_BACKFILL_LOOKBACK_SEC, min(since_sec, last_cf_sync))
        if cf_full:
            cf_since = now_s - FULL_BACKFILL_LOOKBACK_SEC
        cfs = await client.fetch_cashflows(
            since_sec=cf_since, do_full=cf_full or cf_since < since_sec, include_c2c=False,
            capital_warnings=capital_warnings, wallet_warnings=wallet_warnings,
        )
        capital_verified = not capital_warnings

    c2c_warnings: list[str] = []
    if cf_due or not c2c_done:
        # Cover downtime longer than seven days, or recheck the entire API history
        # after any partial read. The client bounds queries to the C2C retention.
        c2c_since = (now_s - FULL_BACKFILL_LOOKBACK_SEC) if do_full or not c2c_done else min(since_sec, last_cf_sync)
        c2c, c2c_warnings = await client.fetch_c2c_history(since_sec=c2c_since)
        c2c_done = not c2c_warnings
        if c2c and not c2c_done:
            cached_keys = {row.get("cf_key") for row in scope.load_records("cashflows")}
            c2c = [row for row in c2c if row["cf_key"] not in cached_keys]
        cfs.extend(c2c)

    cached_bnb_px = scope.get_kv("bnb_prices", {})
    if not isinstance(cached_bnb_px, dict):
        cached_bnb_px = {}
    fresh_bnb_px = await client.fetch_bnb_daily_prices(full_history=do_full or (len(cached_bnb_px) < 30))

    scope.upsert_records(
        "income",
        inc,
        key_fn=lambda r, i: f"{r.get('tranId') or i}_{r.get('incomeType')}_{int(float(r.get('time') or 0))}_{r.get('asset')}_{r.get('income')}_{r.get('tradeId') or ''}",
        ts_fn=lambda r: float(r.get("time") or 0),
    )
    if active_syms:
        def _fill_key(r: dict[str, Any], i: int) -> str:
            sym = str(r.get("symbol") or "").upper()
            fid = r.get("id") or f"{r.get('orderId')}_{int(float(r.get('time') or 0))}_{i}"
            return f"{sym}_{fid}"

        scope.upsert_records(
            "fills",
            fills,
            key_fn=_fill_key,
            ts_fn=lambda r: float(r.get("time") or 0),
        )
        scope.upsert_records(
            "orders",
            [o for o in ords if o.get("orderId") and o.get("symbol")],
            key_fn=lambda r: f"{str(r.get('symbol') or '').upper()}_{str(r.get('orderId') or '').strip()}",
            ts_fn=lambda r: float(r.get("updateTime") or r.get("time") or 0),
        )
        if fresh_cr:
            cached_cr.update(fresh_cr)
            scope.set_kv("commission_rates", cached_cr)
    if cfs:
        scope.upsert_records(
            "cashflows",
            cfs,
            key_fn=lambda r, i: str(r.get("cf_key") or f"{r.get('cf_type')}_{r.get('time_ms')}_{i}"),
            ts_fn=lambda r: float(r.get("time_ms") or 0),
        )
    # Revisit saved flows on upgrade and on the five-minute cashflow schedule.
    if cf_due or not (isinstance(prev_live, dict) and prev_live.get("_transfer_prices_checked")):
        flow_points = (
            (str(row.get("asset") or ""), row.get("time_ms")) for row in scope.load_records("cashflows")
            if row.get("cf_type") in {"DEPOSIT", "WITHDRAW"}
            or (row.get("cf_type") == "PAY" and dec(row.get("amount")) < 0)
        )
        await update_transfer_prices(scope, flow_points, lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s)
    if fresh_bnb_px:
        cached_bnb_px.update(fresh_bnb_px)
        scope.set_kv("bnb_prices", cached_bnb_px)
    live = dict(live) if isinstance(live, dict) else {}
    failed_fields = [str(x) for x in (live.pop("_failed_fields", None) or ()) if x]
    warnings = [str(w) for w in (live.get("_warnings") or ()) if w]
    for pw in getattr(client, "_pagination_warnings", None) or ():
        if pw and str(pw) not in warnings:
            warnings.append(str(pw))
    if isinstance(client, BinanceReadOnlyClient) and live.get("pm_account") and live.get("uid") and acc_mode in {"PAPI", "FAPI"}:
        warnings.extend(await sync_order_archive(scope, client, acc_mode, str(live["uid"]), now_s))
    warnings.extend(c2c_warnings)
    warnings.extend(capital_warnings)
    warnings.extend(wallet_warnings)
    live["_wallet_activity_warnings"] = wallet_warnings
    live["_capital_history_verified"] = capital_verified
    live["_capital_history_warnings"] = capital_warnings
    live["_c2c_history_backfilled"] = c2c_done
    live["_transfer_prices_checked"] = True
    if warnings:
        live["_warnings"] = warnings
    has_prev_pm = isinstance(prev_live, dict) and bool(prev_live.get("pm_account"))
    has_malformed_futures = "pm_account" in failed_fields and any("Malformed" in w for w in warnings)
    if not isinstance(prev_live, dict):
        if (
            has_malformed_futures
            or {"spot_balances", "pm_account"}.issubset(set(failed_fields))
            or (
                any(k in failed_fields for k in ("spot_balances", "wallet_balances"))
                and any("malformed response structure" in w for w in warnings)
                and "pm_account" in failed_fields
            )
        ):
            raise BinanceApiError(
                200,
                "/papi/v1/account",
                "; ".join(warnings) or "Malformed Binance account balance payload",
            )
    elif has_malformed_futures and not has_prev_pm and not prev_live.get("wallet_balances"):
        raise BinanceApiError(
            200,
            "/papi/v1/account",
            "; ".join(warnings) or "Malformed Binance futures balance payload",
        )
    if isinstance(prev_live, dict) and failed_fields:
        for fk in failed_fields:
            if fk in prev_live and prev_live[fk]:
                if fk == "stock_bundle":
                    fresh_stock = live.get(fk) or {}
                    if (fresh_stock.get("account_uid") and prev_live[fk].get("account_uid")
                            and prev_live[fk]["account_uid"] != fresh_stock["account_uid"]):
                        continue
                    live[fk] = cached_stock_bundle(prev_live[fk], fresh_stock)
                    if "hk_equity" in fresh_stock:
                        live[fk]["hk_equity"] = fresh_stock["hk_equity"]
                        if fresh_stock.get("tokenized_assets"):
                            assets = {}
                            for row in [*(live[fk].get("tokenized_assets") or []), *fresh_stock["tokenized_assets"]]:
                                code = row.get("assetCode") or row.get("asset") or row.get("tokenSymbol") or row.get("symbol")
                                if code:
                                    assets[code] = row
                            live[fk]["tokenized_assets"] = list(assets.values())
                else:
                    live[fk] = prev_live[fk]
    scope.set_kv("live_bundle", live)
    if "futures_positions" not in failed_fields:
        _record_observed_leverages(scope, live.get("futures_positions"), now_s=now_s)
    if cf_due:
        scope.set_kv("cashflow_sync_sec", now_s)
        scope.set_kv("wallet_activity_history_v2", not wallet_warnings)
    if cf_full or (legacy_cf_done and not c2c_done):
        scope.set_kv("non_c2c_cashflows_backfilled", capital_verified)
    if legacy_cf_done is not c2c_done:
        scope.set_kv("copy_cf_v1", c2c_done)
    if active_syms or scope.count_records("fills") > 0 or scope.count_records("income") > 0:
        await sync_venue_perp_catalog(scope, client, now_s=now_s, force=do_full)
    scope.set_kv("backfill_completed", True)

    eq_val = sum(float(wb.get("balance") or 0.0) for wb in (live.get("wallet_balances") or []))
    if eq_val <= 0:
        eq_val = float((live.get("pm_account") or {}).get("accountEquity") or 0.0)
        tickers_bn = live.get("spot_tickers") or {}
        for a_bn, qty in spot_units(live).items():
            px_bn = 1.0 if a_bn in ("USDT", "USDC", "FDUSD", "USD1", "USD") else float(tickers_bn.get(a_bn) or 0.0)
            eq_val += float(qty) * px_bn
    sb_live = live.get("stock_bundle") or {}
    has_open = bool(
        [p for p in (live.get("futures_positions") or []) if abs(float(p.get("positionAmt") or 0.0)) > 1e-9]
        or live.get("open_orders")
        or live.get("futures_open_orders")
        or sb_live.get("equity_open_orders")
        or sb_live.get("equity_quotes")
        or (sb_live.get("hk_equity") or {}).get("quotes")
    )
    fp_after = (
        scope.count_records("fills"),
        scope.count_records("orders"),
        scope.count_records("income"),
        scope.count_records("cashflows"),
    )
    return VenueSyncOutcome(
        equity_usd=eq_val,
        has_open_activity=has_open,
        fp_before=fp_before,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=warnings,
    )
