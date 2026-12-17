from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from typing import Any, Sequence

from opentradeledger.core.copy_watcher_alerts import (
    ORDER_HISTORY_WINDOW_MS,
    order_group,
)
from opentradeledger.core.copy_watcher_client import LeadOrderRecord


def _legacy_order_keys(orders: Sequence[LeadOrderRecord]) -> dict[str, LeadOrderRecord]:
    """Prefer upstream IDs. Without IDs only multiplicity distinguishes identical fills."""
    occurrences: Counter[str] = Counter()
    result = {}
    for order in orders:
        if order.order_id:
            key = f"{order.symbol}:{order.order_id}"
        else:
            fields = (
                order.order_time_ms,
                order.symbol,
                order.side,
                order.position_side,
                order.order_type,
                order.executed_qty,
                order.avg_price,
                order.realized_pnl,
            )
            digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
            occurrences[digest] += 1
            key = f"{digest}:{occurrences[digest]}"
        result[key] = order
    return result


def _order_signature(order: LeadOrderRecord) -> list[float]:
    return [order.executed_qty, order.avg_price, order.realized_pnl]


def _match_order_group(
    group: str, orders: list[LeadOrderRecord], slots: list, known_ids: set,
) -> list[tuple[LeadOrderRecord, str]]:
    # Match strong evidence first so that an anonymous correction cannot use another order's slot.
    remaining = dict(enumerate(orders))
    available = dict(enumerate(slots))
    for rule in ("order_id", "same_fill", "anonymous", "id_changed_visibility"):
        for idx, order in list(remaining.items()):
            signature = _order_signature(order)
            for slot, (upstream_id, previous) in available.items():
                if upstream_id and order.order_id and upstream_id != order.order_id:
                    continue
                if rule == "order_id" and not (order.order_id and order.order_id == upstream_id):
                    continue
                if rule == "same_fill" and signature != previous:
                    continue
                if rule == "anonymous" and (order.order_id or upstream_id):
                    continue
                # A known ID at another timestamp is its own event, never an upgrade of this peer.
                if order.order_id and not upstream_id and (order.symbol, order.order_id) in known_ids:
                    continue
                slots[slot] = [order.order_id or upstream_id, signature]
                break
            else:
                continue
            del available[slot], remaining[idx]

    new = []
    for order in remaining.values():
        slot = len(slots)
        slots.append([order.order_id, _order_signature(order)])
        if order.order_id and (order.symbol, order.order_id) in known_ids:
            continue
        new.append((order, f"{group}:{slot}"))
    return new


def _advance_cursor(
    cursor: Any, orders: Sequence[LeadOrderRecord], now_ms: int, previous_orders: Sequence[dict] = (),
) -> tuple[dict, list[tuple[LeadOrderRecord, str]]]:
    initial = not isinstance(cursor, dict)
    floor = int(cursor or max((o.order_time_ms for o in orders), default=now_ms)) if initial else cursor["floor_ms"]
    buckets = {} if initial else dict(cursor.get("buckets", {}))
    legacy = {} if initial else dict(cursor.get("seen", {}))
    if legacy:
        # Restore old hashes using the snapshot from before the poll, then exact matches in the public window.
        previous = []
        for row in previous_orders:
            try:
                previous.append(LeadOrderRecord(**row))
            except (TypeError, KeyError):
                # Older snapshots may predate the order details used in the hash.
                continue
        for batch in (previous, orders):
            for key, order in _legacy_order_keys(batch).items():
                if key in legacy:
                    buckets.setdefault(order_group(order), []).append([order.order_id, _order_signature(order)])
                    del legacy[key]

    # Very old entries missing from the saved 15-row snapshot may have only an opaque hash and time.
    old_at = defaultdict(list)
    for key, ts in legacy.items():
        if re.fullmatch(r"[0-9a-f]{64}:\d+", key):
            old_at[ts].append(key)
    by_group = defaultdict(list)
    ids_seen = set()
    for order in orders:
        identity = (order.symbol, order.order_id)
        if order.order_time_ms < floor or (order.order_id and identity in ids_seen):
            continue
        if order.order_id:
            ids_seen.add(identity)
        by_group[order_group(order)].append(order)

    known_ids = {(group.split(":")[1], record_id)
                 for group, rows in buckets.items() for record_id, _ in rows if record_id}
    fresh = []
    for group, rows in by_group.items():
        ts = rows[0].order_time_ms
        matches = _match_order_group(group, rows, buckets.setdefault(group, []), known_ids)
        for event in matches:
            if old_at[ts]:
                # An old anonymous hash exposes only its timestamp. Use each such receipt once.
                del legacy[old_at[ts].pop()]
            elif not initial or ts > floor:
                fresh.append(event)

    newest = max([floor, *legacy.values(), *(int(group.split(":", 1)[0]) for group in buckets)])
    floor = max(floor, (newest if buckets or legacy else now_ms) - ORDER_HISTORY_WINDOW_MS)
    buckets = {group: rows for group, rows in buckets.items() if int(group.split(":", 1)[0]) >= floor}
    return {"floor_ms": floor, "buckets": buckets, "seen": {k: ts for k, ts in legacy.items() if ts >= floor}}, sorted(
        fresh, key=lambda e: e[0].order_time_ms
    )
