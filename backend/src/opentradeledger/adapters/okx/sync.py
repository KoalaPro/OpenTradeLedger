"""Independent read-only sync module for OKX v5 (`venue_id = 'okx'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.earn import earn_equity
from opentradeledger.adapters.balance_validation import require_wallet_cache
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.stock_fill_sync import stock_fill_key
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.adapters.okx.client import (
    CONTRACT_TYPES, bill_key, contract_type, fill_key, funding_bill_key, valid_funding_balances, validate_snapshot_funding,
)
from opentradeledger.core.venue_primitives import STABLECOINS

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

OKX_MERGE_SPECS = {
    "stock_fills": stock_fill_key,
    "instruments": lambda r: (r.get("instId"), r.get("listTime")),
    "positions_history": lambda r: f"{r.get('posId')}_{r.get('uTime')}_{r.get('instId')}",
    "fills": fill_key,
    "bills": bill_key,
    "asset_bills": funding_bill_key,
    "deposits": lambda r: str(r.get("depId") or r.get("txId") or f"{r.get('ts')}_{r.get('amt')}"),
    "withdrawals": lambda r: str(r.get("wdId") or r.get("txId") or f"{r.get('ts')}_{r.get('amt')}"),
    "copy_history": lambda r: str(r.get("subPosId") or f"{r.get('instId')}_{r.get('uTime')}"),
}


def _activity_counts(snap: dict[str, Any]) -> tuple[int, int, int]:
    return (
        sum(1 for row in snap.get("positions") or [] if float(row.get("pos") or 0.0) != 0),
        len(snap.get("positions_history") or []),
        len(snap.get("fills") or []),
    )


def extract_okx_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    equity_usd = 0.0
    for bal in snap.get("balances") or []:
        equity_usd += float(bal.get("totalEq") or 0.0)
    validate_snapshot_funding(snap)
    funding = snap.get("funding", [])
    for fb in funding:
        ccy = str(fb.get("ccy") or "").strip().upper()
        amt = float(fb.get("bal") or 0.0)
        if not ccy or amt == 0:
            continue
        if ccy in STABLECOINS:
            equity_usd += amt
        else:
            try:
                equity_usd += amt * float(tickers.get(ccy) or 0.0)
            except (TypeError, ValueError):
                pass
    equity_usd += earn_equity(snap)
    counts = _activity_counts(snap)
    return round(equity_usd, 4), counts[0] > 0, counts


async def sync_okx_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("okx").get_kv("snapshot") or {}
    # An older release could store an invalid wallet amount. Only history counts
    # are needed here; a healthy response must always be able to replace that wallet.
    fp_before = _activity_counts(existing_snap) if existing_snap else ()
    last_sync_ms = int(existing_snap.get("_last_sync_ms") or 0)
    # Older snapshots may lack delivery contracts or historical funding bills.
    # Retry a full read until both kinds of history have been obtained.
    backfilled = existing_snap.get("_contract_history_backfilled") and existing_snap.get("_funding_history_backfilled")
    since_ms = max(0, last_sync_ms - 2 * 86_400_000) if backfilled and not force_full else 0
    last_stock_read = int(existing_snap.get("_stock_fills_checked_ms") or 0)
    stock_since_ms = 0 if force_full else max(0, last_stock_read - 300_000)
    try:
        fetch = client.fetch_full_snapshot(since_ms=since_ms, stock_since_ms=stock_since_ms)
    except TypeError:
        # Clients predating spot-equity history accept the original incremental or no-argument form.
        try:
            fetch = client.fetch_full_snapshot(since_ms=since_ms)
        except TypeError:
            fetch = client.fetch_full_snapshot()
    raw_snap = await fetch
    if raw_snap.pop("_stock_fills_read", False):
        raw_snap["_stock_fills_checked_ms"] = now_s * 1000
    else:
        raw_snap["_stock_fills_checked_ms"] = 0 if force_full else last_stock_read
    if raw_snap.get("_invalid_wallet_fields"):
        require_wallet_cache(
            raw_snap, existing_snap,
            {"funding": valid_funding_balances},
        )
    failed = raw_snap.get("_failed_fields") or []
    raw_snap["_contract_history_backfilled"] = not any(
        name.startswith(("positions_history_", "fills_", "bills_")) for name in failed
    )
    raw_snap["_funding_history_backfilled"] = "asset_bills_history" not in failed
    for field in ("positions", "trade_fee"):
        for product in CONTRACT_TYPES:
            failed_key = f"{field}_{product.lower()}"
            if failed_key in failed:
                # Older snapshots could only contain SWAP rows, including fee
                # quotes with neither an instrument id nor a product tag.
                cached = [row for row in existing_snap.get(field) or [] if contract_type(row, "SWAP") == product]
                if cached:
                    raw_snap[field].extend({**row, "instType": product} for row in cached)
                    raw_snap["warnings"] = [
                        f"{w} (using stale cached {product} {field})" if w.startswith(f"{failed_key}:") else w
                        for w in raw_snap["warnings"]
                    ]
    # Public instrument lists cover both current rows and trades retained
    # outside the API history window. Keep only relevant specifications on disk.
    from opentradeledger.core.perp_catalog import (
        PERP_CATALOG_KV_KEY,
        PERP_CATALOG_SYNCED_KV_KEY,
        parse_okx_perp_catalog,
    )
    okx_perp_cat = parse_okx_perp_catalog(raw_snap.get("instruments"))
    if okx_perp_cat:
        okx_scope = store.venue_scope("okx")
        okx_scope.set_kv(PERP_CATALOG_KV_KEY, okx_perp_cat)
        okx_scope.set_kv(PERP_CATALOG_SYNCED_KV_KEY, int(now_s))
    used_instruments = {row.get("instId") for snapshot in (existing_snap, raw_snap)
                        for field in ("positions", "positions_history", "fills")
                        for row in snapshot.get(field) or []}
    raw_snap["instruments"] = [row for row in raw_snap.get("instruments") or []
                               if row.get("instId") in used_instruments]
    snap = store.upsert_plugin_snapshot(
        "okx", raw_snap, merge_specs=OKX_MERGE_SPECS, validate=extract_okx_snapshot_activity,
    )
    points = [(str(row.get("ccy") or ""), row.get("ts")) for field in ("deposits", "withdrawals")
              for row in snap.get(field, []) if str(row.get("state") or "2") == "2"]
    await update_transfer_prices(store.venue_scope("okx"), points, lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s)
    eq_usd, has_open, fp_after = extract_okx_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
