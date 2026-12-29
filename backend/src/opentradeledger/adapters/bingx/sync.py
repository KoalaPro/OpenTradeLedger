"""Independent read-only sync module for BingX (`venue_id = 'bingx'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.bingx.earn import wealth_rows
from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.stock_fill_sync import collect_stock_fills, stock_fill_key
from opentradeledger.adapters.bingx.accounting import principal_movements
from opentradeledger.adapters.transfer_valuation import update_transfer_prices
from opentradeledger.adapters.bingx.client import BingxApiError, bingx_spot_quantity
from opentradeledger.adapters.bingx.fill_history import DAY, fill_key, fill_time, reconcile_fills
from opentradeledger.adapters.bingx.records import normalize_bingx_symbol
from opentradeledger.core.venue_primitives import STABLECOINS, dec, record_observed_leverages

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

BINGX_MERGE_SPECS = {
    "stock_fills": stock_fill_key,
    "fills": fill_key,
    "income": lambda r: str(r.get("tranId") or f"{r.get('time')}_{r.get('incomeType')}_{r.get('income')}"),
    "deposits": lambda r: str(r.get("txId") or r.get("id") or f"{r.get('insertTime')}_{r.get('amount')}"),
    "withdrawals": lambda r: str(r.get("id") or r.get("txId") or f"{r.get('applyTime')}_{r.get('amount')}"),
}


def _activity_counts(snap: dict[str, Any]) -> tuple[int, int, int]:
    open_count = sum(
        1
        for p in (snap.get("positions") or [])
        if isinstance(p, dict) and abs(float(p.get("positionAmt") or p.get("availableAmt") or 0.0)) > 0
    )
    fills = snap.get("fills") or []
    closed_cnt = sum(1 for f in fills if isinstance(f, dict) and abs(float(f.get("realizedPnl") or f.get("profit") or 0.0)) > 1e-9)
    return (open_count, closed_cnt, len(fills))


def extract_bingx_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    equity_usd = 0.0
    for bal in snap.get("swap_balances") or []:
        if not isinstance(bal, dict):
            continue
        asset = str(bal.get("asset") or "USDT").strip().upper()
        eq = float(bal["equity"] if bal.get("equity") is not None else bal.get("balance") or 0.0)
        equity_usd += eq if asset in STABLECOINS else (eq * float(tickers.get(asset) or 0.0))

    for sb in snap.get("spot_balances") or []:
        if not isinstance(sb, dict):
            continue
        ccy = str(sb.get("asset") or "").strip().upper()
        qty = bingx_spot_quantity(sb)
        if not ccy or qty <= 0:
            continue
        equity_usd += qty if ccy in STABLECOINS else (qty * float(tickers.get(ccy) or 0.0))

    equity_usd += wealth_rows(snap, tickers)[0]
    counts = _activity_counts(snap)
    return round(equity_usd, 4), counts[0] > 0, counts


async def sync_bingx_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("bingx").get_kv("snapshot") or {}
    fp_before = _activity_counts(existing_snap) if existing_snap else ()
    last_sync_ms = int(existing_snap.get("_last_sync_ms") or 0)
    since_ms = max(0, last_sync_ms - 2 * 86_400_000) if (last_sync_ms > 0 and not force_full) else 0
    old_gaps = existing_snap.get("_fills_gaps") or []
    if (existing_snap.get("_fills_scan_version") != 1
            or not existing_snap.get("_capital_history_checked")
            or any(str(w).startswith("income:") for w in existing_snap.get("warnings") or [])):
        since_ms = 0
    elif since_ms and old_gaps:
        since_ms = min(since_ms, *(g["start"] for g in old_gaps))
    raw_snap = await client.fetch_full_snapshot(since_ms=since_ms)
    unavailable = raw_snap.pop("_wealth_unavailable", [])
    if raw_snap.get("earn_total_usd") is None and any(existing_snap.get(key) for key in unavailable):
        # A cached position cannot be mixed with a new spot balance after redemption.
        raw_snap.setdefault("_failed_fields", []).extend(["spot_balances", "earn_total_usd", "earn_balances"])
        raw_snap["earn_balances"] = {}
        raw_snap.setdefault("warnings", []).append("BingX Wealth unavailable. 暂时沿用上次同时读取的现货与理财余额。")
    for gap in old_gaps:
        lo, hi = gap["start"], gap["end"]
        same_range = next((g for g in raw_snap.get("_fills_gaps", [])
                           if g["start"] == lo and g["end"] == hi), None)
        if same_range is not None:
            same_range["known"] = max(same_range.get("known", 0), gap.get("known", 0))
            continue
        # An aged-out empty response cannot repair a gap or contradict cached executions.
        observed = sum(lo <= fill_time(r) <= hi for r in raw_snap.get("fills", []))
        if observed < gap.get("known", 0) or (not observed and lo < now_s * 1000 - 90 * DAY):
            raw_snap.setdefault("_fills_gaps", []).append(gap)
            raw_snap.setdefault("warnings", []).append(gap["warning"])
    failed_fields = [str(k) for k in (raw_snap.get("_failed_fields") or ()) if k]
    raw_warnings = [str(w) for w in (raw_snap.get("warnings") or ())]
    capital_fields = ("deposits", "withdrawals")
    raw_snap["_capital_history_checked"] = (
        all(isinstance(raw_snap.get(f), list) and f not in failed_fields for f in capital_fields)
        and not any(w.startswith(("deposits:", "withdrawals:")) for w in raw_warnings)
    )
    if not existing_snap:
        for w in raw_warnings:
            if "malformed" in w.lower():
                raise BingxApiError(w)
    else:
        for fk in failed_fields:
            if fk in existing_snap and existing_snap[fk] is not None:
                raw_snap[fk] = existing_snap[fk]
            else:
                for w in raw_warnings:
                    if w.startswith(f"{fk}:") and "malformed" in w.lower():
                        raise BingxApiError(w)
    if existing_snap and "spot_balances" in failed_fields:
        # Only carry forward cached balances that are safe to value.
        extract_bingx_snapshot_activity(raw_snap)

    def reconcile_snapshot(payload: dict[str, Any]) -> None:
        if isinstance(payload.get("fills"), list):
            payload["fills"] = reconcile_fills(payload["fills"])

    await collect_stock_fills(client, raw_snap, existing_snap, now_s, force_full)
    snap = store.upsert_plugin_snapshot("bingx", raw_snap, merge_specs=BINGX_MERGE_SPECS, validate=reconcile_snapshot)
    if "positions" not in failed_fields:
        bx_obs = []
        for pos in raw_snap.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            raw_amt = dec(pos.get("positionAmt") or pos.get("availableAmt"))
            lev = dec(pos.get("leverage"))
            if abs(raw_amt) <= 0 or lev <= 0:
                continue
            p_side = str(pos.get("positionSide") or "").upper()
            side = p_side if p_side in {"LONG", "SHORT"} else ("LONG" if raw_amt > 0 else "SHORT")
            sym = normalize_bingx_symbol(str(pos.get("symbol") or ""))
            upd = int(float(pos.get("updateTime") or 0))
            bx_obs.append((sym, side, lev, upd))
        record_observed_leverages(store.venue_scope("bingx"), bx_obs, now_s=now_s)
    points = ((coin, timestamp) for coin, amount, timestamp in principal_movements(snap) if amount)
    await update_transfer_prices(
        store.venue_scope("bingx"), points, lambda coin, ts: client.fetch_transfer_close(coin, ts), now_s,
    )
    eq_usd, has_open, fp_after = extract_bingx_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
