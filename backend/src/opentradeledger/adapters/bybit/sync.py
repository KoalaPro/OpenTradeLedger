"""Independent read-only sync module for Bybit v5 (`venue_id = 'bybit'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.earn import earn_equity
from opentradeledger.adapters.balance_validation import require_wallet_cache
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.stock_fill_sync import collect_stock_fills, stock_fill_key
from opentradeledger.adapters.bybit.accounting import TRANSFER_FIELDS, TRANSFER_MARKERS, bybit_principal_flows
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.adapters.bybit.client import valid_funding_balance, validate_snapshot_funding
from opentradeledger.core.perp_catalog import sync_venue_perp_catalog
from opentradeledger.core.venue_primitives import STABLECOINS

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

BYBIT_MERGE_SPECS = {
    "stock_fills": stock_fill_key,
    "closed_pnl": lambda r: f"{r.get('orderId')}_{r.get('updatedTime')}_{r.get('symbol')}",
    "executions": lambda r: str(r.get("execId") or f"{r.get('orderId')}_{r.get('execTime')}"),
    "tx_logs": lambda r: str(r.get("id") or f"{r.get('transactionTime')}_{r.get('type')}_{r.get('symbol')}_{r.get('cashFlow')}"),
    "deposits": lambda r: str(r.get("id") or r.get("txID") or f"{r.get('successAt')}_{r.get('amount')}"),
    "internal_deposits": lambda r: str(r.get("id") or f"{r.get('createdTime')}_{r.get('amount')}"),
    "withdrawals": lambda r: str(r.get("withdrawId") or r.get("txID") or f"{r.get('createTime')}_{r.get('amount')}"),
}


# The previous marker certified closed PnL only. Executions and funding/rebate
# logs were allowed to stop after empty weeks or a fixed number of pages.
HISTORY_MARKERS = {
    "closed_pnl": "_closed_pnl_backfilled_v2",
    "executions": "_executions_backfilled_v1",
    "tx_logs": "_tx_logs_backfilled_v1",
    **TRANSFER_MARKERS,
}


def _activity_counts(snap: dict[str, Any]) -> tuple[int, int, int]:
    return (
        sum(1 for row in snap.get("positions") or [] if float(row.get("size") or 0.0) != 0),
        len(snap.get("closed_pnl") or []),
        len(snap.get("executions") or []),
    )


def extract_bybit_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    equity_usd = 0.0
    wallet = snap.get("wallet") or {}
    for acct in wallet.get("list") or []:
        equity_usd += float(acct.get("totalEquity") or 0.0)
    validate_snapshot_funding(snap)
    funding = snap.get("funding", {})
    for coin in funding.get("balance") or []:
        explicit_u = float(coin.get("usdValue") or 0.0)
        if explicit_u > 0:
            equity_usd += explicit_u
            continue
        ccy = str(coin.get("coin") or "").strip().upper()
        amt = float(coin.get("walletBalance") or 0.0)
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


async def sync_bybit_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("bybit").get_kv("snapshot") or {}
    # An older release could store an invalid wallet amount. Only history counts
    # are needed here; a healthy response must always be able to replace that wallet.
    fp_before = _activity_counts(existing_snap) if existing_snap else ()
    last_sync_ms = int(existing_snap.get("_last_sync_ms") or 0)
    since_ms = max(0, last_sync_ms - 2 * 86_400_000) if not force_full else 0
    backfill = tuple(field for field, marker in HISTORY_MARKERS.items() if not existing_snap.get(marker))
    try:
        fetch = client.fetch_full_snapshot(since_ms=since_ms, backfill_fields=backfill)
    except TypeError:
        # Older injected clients support a single shared start, or no start argument.
        try:
            fetch = client.fetch_full_snapshot(since_ms=0 if backfill else since_ms)
        except TypeError:
            fetch = client.fetch_full_snapshot()
    raw_snap = await fetch
    if raw_snap.get("_invalid_wallet_fields"):
        require_wallet_cache(
            raw_snap, existing_snap,
            {"funding": valid_funding_balance},
        )
    failed_fields = raw_snap.get("_failed_fields") or []
    for row in existing_snap.get("positions") or []:
        # Legacy snapshots contain only the two linear settlement groups. USDT
        # instruments carry the suffix before any expiry, e.g. BTCUSDT-26JUN26.
        coin = row.get("settleCoin")
        if not coin:
            symbol = str(row.get("symbol") or "").upper().split("-")[0]
            coin = "USDT" if symbol.endswith("USDT") else "USDC"
        if f"positions_{coin.lower()}" in failed_fields:
            raw_snap.setdefault("positions", []).append({**row, "settleCoin": coin})
    for field, marker in HISTORY_MARKERS.items():
        complete = field not in failed_fields and isinstance(raw_snap.get(field), list)
        if field in TRANSFER_FIELDS and raw_snap.get("_transfer_window_limited") and (force_full or field in backfill):
            complete = False
        raw_snap[marker] = complete
    # Merge any verified pages into the archive even when a later page failed.
    # The failed field's marker will trigger a fresh scan on the next sync.
    raw_snap["_failed_fields"] = [field for field in failed_fields if field not in HISTORY_MARKERS]
    await collect_stock_fills(client, raw_snap, existing_snap, now_s, force_full)
    snap = store.upsert_plugin_snapshot(
        "bybit", raw_snap, merge_specs=BYBIT_MERGE_SPECS, validate=extract_bybit_snapshot_activity,
    )
    await update_transfer_prices(
        store.venue_scope("bybit"), ((coin, ts) for coin, _, ts in bybit_principal_flows(snap)),
        lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s,
    )
    if snap.get("positions") or snap.get("closed_pnl") or snap.get("executions"):
        await sync_venue_perp_catalog(store.venue_scope("bybit"), client, now_s=now_s, force=force_full)
    eq_usd, has_open, fp_after = extract_bybit_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
