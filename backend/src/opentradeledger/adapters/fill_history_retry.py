"""Bound automatic backfills for missing executions outside the incremental window."""

from collections.abc import Callable, Iterable, Mapping
from typing import Any


def fill_history_retry(
    snapshot: Mapping[str, Any], since_ms: int, now_s: int, retention_days: int,
    trades: Callable[[], Iterable[Mapping[str, Any]]],
) -> tuple[int, dict[str, Any]]:
    state = snapshot.get("_fill_history_retry") or {}
    checked_s = int(state.get("checked_s") or 0)
    if since_ms <= 0 or now_s < checked_s + 86_400:
        return since_ms, state

    oldest_ms = (now_s - retention_days * 86_400) * 1000
    gaps = {
        row["trade_id"] for row in trades()
        if row.get("fill_quantity_complete") is False and int(row.get("close_time_ms") or 0) >= oldest_ms
        and 0 < int(row.get("open_time_ms") or 0) < since_ms
    }
    # Keep only gaps still within retention. Late receipts can reveal an older
    # trade, so identify the checked closes by ID rather than a time watermark.
    new_gaps = gaps.difference(state.get("checked_trades") or ())
    return (0 if new_gaps else since_ms), {"checked_s": now_s, "checked_trades": sorted(gaps)}
