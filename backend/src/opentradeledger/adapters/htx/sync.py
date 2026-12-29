"""Independent read-only sync module for HTX (`venue_id = 'htx'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.htx.wallets import wallet_rows
from opentradeledger.adapters.htx.records import normalize_htx_symbol
from opentradeledger.core.venue_primitives import dec, record_observed_leverages
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.stock_fill_sync import collect_stock_fills, stock_fill_key
from opentradeledger.adapters.fill_history_retry import fill_history_retry
from opentradeledger.adapters.htx.client import (
    HtxApiError,
    normalize_htx_closed_trades,
    htx_financial_key,
    htx_match_realized_pnl,
    htx_match_unique_key,
    htx_swap_equity,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

HTX_MERGE_SPECS = {
    "stock_fills": stock_fill_key,
    "matches": lambda r: htx_match_unique_key(r),
    "financials": htx_financial_key,
    "deposits": lambda r: str(r.get("id") or r.get("tx-hash") or f"{r.get('created-at')}_{r.get('amount')}"),
    "withdrawals": lambda r: str(r.get("id") or r.get("tx-hash") or f"{r.get('created-at')}_{r.get('amount')}"),
}


def _activity_counts(snap: dict[str, Any]) -> tuple[int, int, int]:
    open_count = sum(
        1
        for p in (snap.get("positions") or [])
        if isinstance(p, dict) and abs(float(p.get("volume") or 0.0)) > 0
    )
    matches = snap.get("matches") or []
    closed_cnt = sum(
        1
        for m in matches
        if isinstance(m, dict)
        and (str(m.get("offset") or "").lower() != "open" or abs(htx_match_realized_pnl(m)) > 1e-9)
    )
    return (open_count, closed_cnt, len(matches))


def extract_htx_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    equity_usd = 0.0
    for acc in [*(snap.get("swap_accounts") or []), *(snap.get("isolated_accounts") or [])]:
        if isinstance(acc, dict):
            equity_usd += htx_swap_equity(acc)

    equity_usd += sum(row[2] for row in wallet_rows(snap, tickers))

    counts = _activity_counts(snap)
    return round(equity_usd, 4), counts[0] > 0, counts


async def sync_htx_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("htx").get_kv("snapshot") or {}
    fp_before = _activity_counts(existing_snap) if existing_snap else ()
    last_sync_ms = int(existing_snap.get("_htx_history_synced_ms") or 0)
    since_ms = max(0, last_sync_ms - 36 * 3600 * 1000) if (last_sync_ms > 0 and not force_full) else 0
    since_ms, retry = fill_history_retry(
        existing_snap, since_ms, now_s, 90,
        lambda: normalize_htx_closed_trades(existing_snap.get("matches") or []),
    )
    raw_snap = await client.fetch_full_snapshot(since_ms=since_ms, previous_snapshot=existing_snap)
    raw_snap["_fill_history_retry"] = retry
    failed_fields = [str(k) for k in (raw_snap.get("_failed_fields") or ()) if k]
    raw_warnings = [str(w) for w in (raw_snap.get("warnings") or ())]
    if not existing_snap:
        for w in raw_warnings:
            if "malformed" in w.lower():
                raise HtxApiError(w)
    else:
        for fk in failed_fields:
            if fk in existing_snap and existing_snap[fk] is not None:
                raw_snap[fk] = existing_snap[fk]
            else:
                for w in raw_warnings:
                    if w.startswith(f"{fk}:") and "malformed" in w.lower():
                        raise HtxApiError(w)
    if existing_snap and {"swap_accounts", "isolated_accounts"}.intersection(failed_fields):
        # Only carry forward cached balances that are safe to value.
        extract_htx_snapshot_activity(raw_snap)
    await collect_stock_fills(client, raw_snap, existing_snap, now_s, force_full)
    snap = store.upsert_plugin_snapshot("htx", raw_snap, merge_specs=HTX_MERGE_SPECS)
    if "positions" not in failed_fields:
        htx_obs = []
        for pos in raw_snap.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            vol = abs(dec(pos.get("volume")))
            lev = dec(pos.get("lever_rate"))
            if vol <= 0 or lev <= 0:
                continue
            sym = normalize_htx_symbol(str(pos.get("contract_code") or ""))
            side = "LONG" if str(pos.get("direction") or "").lower() == "buy" else "SHORT"
            htx_obs.append((sym, side, lev, 0))
        record_observed_leverages(store.venue_scope("htx"), htx_obs, now_s=now_s)
    eq_usd, has_open, fp_after = extract_htx_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
