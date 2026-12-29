"""Independent read-only sync module for Hyperliquid (`venue_id = 'hyperliquid'`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentradeledger.adapters.base import VenueSyncOutcome
from opentradeledger.adapters.hyperliquid.accounting import _compute_hl_principal
from opentradeledger.adapters.hyperliquid.client import (
    HyperliquidApiError, cached_hyperliquid_stock_pairs, funding_record_key,
    standalone_perp_equity,
)
from opentradeledger.adapters.hyperliquid.earn import vault_value, wallet_positions
from opentradeledger.adapters.hyperliquid.records import _norm_hl_symbol
from opentradeledger.core.venue_primitives import dec, record_observed_leverages

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

HYPERLIQUID_MERGE_SPECS = {
    "fills": lambda r: str(r.get("tid") or r.get("hash") or f"{r.get('oid')}_{r.get('time')}_{r.get('coin')}"),
    "funding_history": funding_record_key,
    "ledger_updates": lambda r: str(r.get("hash") or f"{r.get('time')}_{(r.get('delta') or {}).get('type')}"),
}


def extract_hyperliquid_snapshot_activity(snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    ch = snap.get("clearinghouse") if isinstance(snap.get("clearinghouse"), dict) else {}
    perp_eq = standalone_perp_equity(snap)

    spot_eq = sum(qty * px for _, _, qty, px, _ in wallet_positions(snap))
    vault_eq = vault_value(snap)

    open_count = 0
    for ap in ch.get("assetPositions") or []:
        pos = ap.get("position") if isinstance(ap, dict) and isinstance(ap.get("position"), dict) else ap
        if isinstance(pos, dict) and abs(float(pos.get("szi") or 0.0)) > 0:
            open_count += 1

    fills = snap.get("fills") or []
    closed_count = sum(
        1
        for f in fills
        if isinstance(f, dict)
        and ("Close" in str(f.get("dir") or "") or abs(float(f.get("closedPnl") or 0.0)) > 1e-9)
    )
    return round(perp_eq + spot_eq + vault_eq, 4), open_count > 0, (open_count, closed_count, len(fills))


async def sync_hyperliquid_venue(
    client: Any,
    store: "LedgerStore",
    *,
    now_s: int,
    force_full: bool = False,
) -> VenueSyncOutcome:
    existing_snap = store.venue_scope("hyperliquid").get_kv("snapshot") or {}
    prev_equity, _, fp_before = extract_hyperliquid_snapshot_activity(existing_snap) if existing_snap else (0.0, False, ())
    last_sync_ms = int(existing_snap.get("_last_sync_ms") or 0)
    since_ms = max(0, last_sync_ms - 2 * 86_400_000) if (last_sync_ms > 0 and not force_full) else 0
    if existing_snap and not existing_snap.get("_funding_identity_v2"):
        since_ms = 0  # Re-read available history once to repair collapsed settlements.
    resume = existing_snap.get("_funding_resume_ms")
    windows = {"since_ms": since_ms}
    if resume and not force_full:
        windows["funding_since_ms"] = int(resume)
    ledger_cursor = existing_snap.get("_ledger_resume_ms")
    if ledger_cursor is not None:
        windows["ledger_since_ms"] = int(ledger_cursor)
    elif since_ms:
        last_review = int(existing_snap.get("_ledger_review_sec") or 0)
        if not existing_snap.get("_ledger_coverage_checked"):
            windows["ledger_since_ms"] = 0  # Revisit capital history from older clients.
        elif now_s - last_review >= 300:
            _, prior_inflow, missing_values = _compute_hl_principal(
                existing_snap.get("ledger_updates") or [], str(existing_snap.get("wallet_address") or ""),
            )
            if missing_values or (prev_equity > 0 and not prior_inflow):
                windows["ledger_since_ms"] = 0
    raw_snap = await client.fetch_full_snapshot(**windows)
    raw_snap["_ledger_review_sec"] = (now_s if windows.get("ledger_since_ms", since_ms) == 0
                                     else existing_snap.get("_ledger_review_sec", 0))
    raw_snap["_ledger_coverage_checked"] = True
    raw_snap["_funding_identity_v2"] = True
    failed_fields = [str(k) for k in (raw_snap.get("_failed_fields") or ()) if k]
    # If a previously funded wallet cannot be read, use one consistent set of balances.
    unavailable = raw_snap.pop("_earn_unavailable", [])
    if (("vault_equities" in failed_fields and existing_snap.get("vault_equities"))
            or ("staking_hype" in unavailable and float(existing_snap.get("staking_hype") or 0) > 0)
            or ("lending" in unavailable and existing_snap.get("lending"))):
        for field in ("spot", "staking_hype", "lending", "lending_tokens", "vault_equities"):
            raw_snap[field] = existing_snap.get(field)
        raw_snap.setdefault("warnings", []).append("Hyperliquid Earn unavailable. 暂时沿用上次同时读取的现货和理财余额。")
    raw_warnings = [str(w) for w in (raw_snap.get("warnings") or ())]
    if not existing_snap:
        for w in raw_warnings:
            if "malformed" in w.lower():
                raise HyperliquidApiError(w)
    else:
        for fk in failed_fields:
            if fk in existing_snap and existing_snap[fk] is not None:
                raw_snap[fk] = existing_snap[fk]
            else:
                for w in raw_warnings:
                    if w.startswith(f"{fk}:") and "malformed" in w.lower():
                        raise HyperliquidApiError(w)
    # Numeric spot market indices are immutable. A delisting or metadata outage
    # must not orphan retained fills, including fills collected before the upgrade.
    historical_pairs = {key: row for key, row in cached_hyperliquid_stock_pairs(existing_snap).items()
                        if key.startswith("@")}
    if historical_pairs:
        raw_snap["stock_pairs"] = {**historical_pairs, **(raw_snap.get("stock_pairs") or {})}
    snap = store.upsert_plugin_snapshot("hyperliquid", raw_snap, merge_specs=HYPERLIQUID_MERGE_SPECS)
    if "clearinghouse" not in failed_fields:
        hl_obs = []
        ch_raw = raw_snap.get("clearinghouse") if isinstance(raw_snap.get("clearinghouse"), dict) else {}
        for ap in ch_raw.get("assetPositions") or []:
            pos = ap.get("position") if isinstance(ap, dict) and isinstance(ap.get("position"), dict) else ap
            if not isinstance(pos, dict):
                continue
            szi = dec(pos.get("szi"))
            if abs(szi) <= 0:
                continue
            lev_obj = pos.get("leverage")
            lev = dec(lev_obj.get("value")) if isinstance(lev_obj, dict) else dec(lev_obj)
            if lev <= 0:
                continue
            sym = _norm_hl_symbol(str(pos.get("coin") or ""))
            side = "LONG" if szi > 0 else "SHORT"
            hl_obs.append((sym, side, lev, 0))
        record_observed_leverages(store.venue_scope("hyperliquid"), hl_obs, now_s=now_s)
    eq_usd, has_open, fp_after = extract_hyperliquid_snapshot_activity(snap)
    return VenueSyncOutcome(
        equity_usd=eq_usd,
        has_open_activity=has_open,
        fp_before=fp_before or fp_after,
        fp_after=fp_after,
        mode="venue_sync",
        warnings=list(snap.get("warnings") or []),
    )
