"""Independent read-only sync module for KuCoin (`venue_id = 'kucoin'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.earn import earn_equity
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.stock_fill_sync import collect_stock_fills, stock_fill_key
from opentradeledger.adapters.fill_history_retry import fill_history_retry
from opentradeledger.adapters.kucoin.client import (
    KucoinApiError,
    normalize_kucoin_closed_trades,
    kucoin_fill_key,
    kucoin_futures_equity,
    kucoin_position_unique_key,
    kucoin_spot_balance,
)
from opentradeledger.adapters.kucoin.records import _kucoin_ts_ms, normalize_kucoin_symbol
from opentradeledger.core.venue_primitives import STABLECOINS, dec, record_observed_leverages

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

KUCOIN_MERGE_SPECS = {
    "stock_fills": stock_fill_key,
    "history_positions": lambda r: kucoin_position_unique_key(r),
    "fills": kucoin_fill_key,
    "tx_history": lambda r: str(r.get("offset") or f"{r.get('time')}_{r.get('type')}_{r.get('amount')}"),
    "deposits": lambda r: str(r.get("walletTxId") or f"{r.get('createdAt')}_{r.get('amount')}"),
    "withdrawals": lambda r: str(r.get("id") or r.get("walletTxId") or f"{r.get('createdAt')}_{r.get('amount')}"),
}


def _activity_counts(snap: dict[str, Any]) -> tuple[int, int, int]:
    open_count = sum(
        1
        for p in (snap.get("positions") or [])
        if isinstance(p, dict) and (p.get("isOpen", True)) and abs(float(p.get("currentQty") or 0.0)) > 0
    )
    fills_cnt = len(snap.get("fills") or [])
    closed_cnt = len(snap.get("history_positions") or [])
    return (open_count, closed_cnt, fills_cnt)


def extract_kucoin_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    fut_ov = snap.get("futures_overview") if isinstance(snap.get("futures_overview"), dict) else {}
    equity_usd = kucoin_futures_equity(fut_ov) if fut_ov else 0.0

    for acct in snap.get("spot_accounts") or []:
        if not isinstance(acct, dict):
            continue
        acct_type = str(acct.get("type") or "").lower()
        if acct_type in {"earn", "savings"} and (snap.get("earn_balances") or {}).get(str(acct.get("currency")).upper()):
            continue
        if acct_type in {"contract", "futures"}:
            continue
        ccy = str(acct.get("currency") or "").strip().upper()
        bal = kucoin_spot_balance(acct)
        if not ccy or bal <= 0:
            continue
        equity_usd += bal if ccy in STABLECOINS else (bal * float(tickers.get(ccy) or 0.0))

    equity_usd += earn_equity(snap)
    counts = _activity_counts(snap)
    return round(equity_usd, 4), counts[0] > 0, counts


async def sync_kucoin_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("kucoin").get_kv("snapshot") or {}
    fp_before = _activity_counts(existing_snap) if existing_snap else ()
    last_sync_ms = int(existing_snap.get("_last_sync_ms") or 0)
    since_ms = max(0, last_sync_ms - 2 * 86_400_000) if (last_sync_ms > 0 and not force_full) else 0
    # Older versions advanced the common cursor even when history-positions failed.
    # Their most recent short incremental request may already have cleared the warning.
    if not existing_snap.get("_position_history_complete") or not existing_snap.get("_fills_windows_v2"):
        since_ms = 0
    since_ms, retry = fill_history_retry(
        existing_snap, since_ms, now_s, 92,
        lambda: normalize_kucoin_closed_trades(existing_snap.get("history_positions") or [], existing_snap.get("fills") or []),
    )
    raw_snap = await client.fetch_full_snapshot(since_ms=since_ms)
    raw_snap["_fill_history_retry"] = retry
    failed_fields = [str(k) for k in (raw_snap.get("_failed_fields") or ()) if k]
    raw_warnings = [str(w) for w in (raw_snap.get("warnings") or ())]
    raw_snap["_position_history_complete"] = "history_positions" not in failed_fields and not any(
        w.startswith(("history_positions:", "KuCoin history-positions")) for w in raw_warnings
    )
    raw_snap["_fills_windows_v2"] = "fills" not in failed_fields and not any(
        w.startswith("KuCoin futures fills") for w in raw_warnings
    )
    if not existing_snap:
        for w in raw_warnings:
            if "malformed" in w.lower():
                raise KucoinApiError(w)
    else:
        for fk in failed_fields:
            if fk in existing_snap and existing_snap[fk] is not None:
                raw_snap[fk] = existing_snap[fk]
            else:
                for w in raw_warnings:
                    if w.startswith(f"{fk}:") and "malformed" in w.lower():
                        raise KucoinApiError(w)
    if existing_snap and {"spot_accounts", "futures_overview"}.intersection(failed_fields):
        # Only carry forward cached balances that are safe to value.
        extract_kucoin_snapshot_activity(raw_snap)
    await collect_stock_fills(client, raw_snap, existing_snap, now_s, force_full)
    snap = store.upsert_plugin_snapshot("kucoin", raw_snap, merge_specs=KUCOIN_MERGE_SPECS)
    if "positions" not in failed_fields:
        kc_obs = []
        for pos in raw_snap.get("positions") or []:
            if not isinstance(pos, dict) or not pos.get("isOpen", True):
                continue
            raw_qty = dec(pos.get("currentQty"))
            lev = dec(pos.get("realLeverage") or pos.get("leverage"))
            if abs(raw_qty) <= 0 or lev <= 0:
                continue
            sym = normalize_kucoin_symbol(str(pos.get("symbol") or ""))
            side = "LONG" if raw_qty > 0 else "SHORT"
            upd = _kucoin_ts_ms(pos.get("openingTimestamp") or pos.get("currentTimestamp") or 0)
            kc_obs.append((sym, side, lev, upd))
        record_observed_leverages(store.venue_scope("kucoin"), kc_obs, now_s=now_s)
    eq_usd, has_open, fp_after = extract_kucoin_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
