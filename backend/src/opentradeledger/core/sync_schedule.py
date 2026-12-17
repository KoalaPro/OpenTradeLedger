from __future__ import annotations

import logging
from typing import Any

from opentradeledger.core.venue_primitives import STABLECOINS

logger = logging.getLogger("opentradeledger.sync")

BASE_ACTIVE_INTERVAL_SEC = 20
ACTIVE_EQUITY_THRESHOLD_USD = 20.0
EQUITY_CHANGE_DEADBAND_USD = 0.05
HOT_OBSERVATION_WINDOW_SEC = 900
IDLE_BACKOFF_LADDER_SEC = (900, 1800, 3600, 7200, 14400)


def should_sync_venue(
    schedule_map: dict[str, Any],
    venue_id: str,
    *,
    now_s: int,
    force_run: bool = False,
) -> bool:
    if force_run:
        return True
    st = schedule_map.get(venue_id)
    if not isinstance(st, dict) or int(st.get("last_sync_sec") or 0) <= 0:
        return True
    return now_s >= int(st.get("next_due_sec") or 0)


def update_venue_schedule(
    schedule_map: dict[str, Any],
    venue_id: str,
    *,
    now_s: int,
    equity_usd: float,
    has_open_activity: bool,
    fp_before: tuple[int, ...],
    fp_after: tuple[int, ...],
    base_interval_sec: int = BASE_ACTIVE_INTERVAL_SEC,
) -> dict[str, Any]:
    prev = schedule_map.get(venue_id)
    prev_dict = prev if isinstance(prev, dict) else {}
    prev_eq = float(prev_dict["last_equity_usd"]) if "last_equity_usd" in prev_dict else None
    prev_hot_until = int(prev_dict.get("hot_until_sec") or 0)
    prev_stage = int(prev_dict.get("stage") or 0)

    rows_changed = tuple(fp_after) != tuple(fp_before)
    equity_changed = (prev_eq is not None) and (abs(float(equity_usd) - prev_eq) >= EQUITY_CHANGE_DEADBAND_USD)
    changed = rows_changed or equity_changed

    base_iv = max(1, int(round(base_interval_sec)))
    if float(equity_usd) >= ACTIVE_EQUITY_THRESHOLD_USD or has_open_activity:
        stage = 0
        interval = base_iv
        hot_until = 0
    elif changed:
        stage = 0
        interval = base_iv
        hot_until = now_s + HOT_OBSERVATION_WINDOW_SEC
    elif now_s < prev_hot_until:
        stage = 0
        interval = base_iv
        hot_until = prev_hot_until
    else:
        stage = min(len(IDLE_BACKOFF_LADDER_SEC), prev_stage + 1)
        interval = IDLE_BACKOFF_LADDER_SEC[stage - 1]
        hot_until = 0

    entry = {
        "stage": stage,
        "mode": "active" if stage == 0 else "idle_backoff",
        "interval_sec": int(interval),
        "last_sync_sec": int(now_s),
        "next_due_sec": int(now_s + interval),
        "hot_until_sec": int(hot_until),
        "last_equity_usd": round(float(equity_usd), 4),
        "fingerprint": list(fp_after),
    }
    if stage > prev_stage:
        logger.info(
            "Adaptive sync [%s]: idle equity=%.2f U (< %.0f U), extending interval to %ds (stage %d)",
            venue_id,
            equity_usd,
            ACTIVE_EQUITY_THRESHOLD_USD,
            interval,
            stage,
        )
    elif prev_stage > 0 and stage == 0:
        logger.info(
            "Adaptive sync [%s]: activity/balance change detected (equity=%.2f U), snapping back to %ds",
            venue_id,
            equity_usd,
            interval,
        )
    schedule_map[venue_id] = entry
    return entry


def _extract_snapshot_activity(venue_id: str, snap: dict[str, Any]) -> tuple[float, bool, tuple[int, ...]]:
    """Generic structural activity extractor for snapshot payloads (zero venue-id branching)."""
    _ = venue_id
    equity_usd = float(snap.get("equity_usd") or 0.0)
    tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}

    def _val_usd(ccy_raw: str, amt: float, explicit_usd: float = 0.0) -> float:
        if explicit_usd > 0:
            return explicit_usd
        c = str(ccy_raw or "").strip().upper()
        if not c or amt == 0:
            return 0.0
        if c in STABLECOINS:
            return amt
        try:
            return amt * float(tickers.get(c) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    for bal in snap.get("balances") or []:
        if isinstance(bal, dict):
            equity_usd += float(bal.get("totalEq") or 0.0)
    wallet = snap.get("wallet")
    if isinstance(wallet, dict):
        for acct in wallet.get("list") or []:
            if isinstance(acct, dict):
                equity_usd += float(acct.get("totalEquity") or 0.0)
    funding = snap.get("funding")
    if isinstance(funding, list):
        for fb in funding:
            if isinstance(fb, dict):
                equity_usd += _val_usd(str(fb.get("ccy") or ""), float(fb.get("bal") or 0.0))
    elif isinstance(funding, dict):
        for coin in funding.get("balance") or []:
            if isinstance(coin, dict):
                equity_usd += _val_usd(
                    str(coin.get("coin") or ""),
                    float(coin.get("walletBalance") or 0.0),
                    explicit_usd=float(coin.get("usdValue") or 0.0),
                )

    positions = snap.get("positions") or []
    open_count = sum(
        1
        for p in positions
        if isinstance(p, dict) and abs(float(p.get("pos") or p.get("size") or p.get("qty") or 0.0)) > 0
    )
    fills_count = len(snap.get("fills") or snap.get("executions") or [])
    closed_count = len(snap.get("positions_history") or snap.get("closed_pnl") or snap.get("closed_trades") or [])
    return round(equity_usd, 4), open_count > 0, (open_count, closed_count, fills_count)
