"""Match a single lead portfolio's public exit orders to settled positions."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
from itertools import chain
from typing import Any


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _number(value: Any) -> float | None:
    parsed = _decimal(value)
    return float(parsed) if parsed is not None else None


def close_summary(receipts: list, orders: list, start: int, end: int) -> dict:
    # Position-history pages can overlap or contain a revised receipt.
    settled = {}
    for row in receipts:
        if not isinstance(row, dict) or str(row.get("status")).strip().upper() != "ALL CLOSED":
            continue
        symbol = str(row.get("symbol") or "").upper()
        side = str(row.get("side") or "").upper()
        closed = int(row.get("closed") or row.get("updateTime") or 0)
        if not symbol or not (0 < closed and start <= closed <= end):
            continue
        opened = int(row.get("opened") or 0)
        identity = str(row.get("positionId") or f"{side}:{opened}:{closed}")
        key = symbol, identity
        updated = int(row.get("updateTime") or closed)
        if key not in settled or updated > settled[key][0]:
            settled[key] = updated, row, opened, closed

    exits = defaultdict(list)
    positions = []
    total = Decimal(0)
    total_known = True
    for (symbol, identity), (_, row, opened, closed) in settled.items():
        side = str(row.get("side") or "").upper()
        pnl = _decimal(row.get("closingPnl"))
        if pnl is None:
            total_known = False
        else:
            total += pnl
        position = {
            "id": identity, "symbol": symbol, "side": side, "closed_at_ms": closed,
            "qty": _number(row.get("closedVolume")), "avg_close_price": _number(row.get("avgClosePrice")),
            "pnl_usd": float(pnl) if pnl is not None else None, "orders": [], "orders_complete": False,
        }
        positions.append(position)
        if side in ("LONG", "SHORT"):
            exits[symbol, side].append((opened, closed, position, _decimal(row.get("closedVolume"))))

    # An identified order can appear more than once. Anonymous orders in the same
    # millisecond can be separate executions and must retain their multiplicity.
    identified = {}
    if not positions:
        return {"pnl_usd": 0, "positions": []}
    anonymous = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        at = int(order.get("orderUpdateTime") or order.get("orderTime") or 0)
        order_id = order.get("orderId") or order.get("id")
        if order_id is None:
            anonymous.append((at, order))
        else:
            key = order.get("symbol"), str(order_id)
            if key not in identified or at >= identified[key][0]:
                identified[key] = at, order

    matched_qty = defaultdict(Decimal)
    for at, order in chain(identified.values(), anonymous):
        direction = {"BUY": "SHORT", "SELL": "LONG"}.get(str(order.get("side")).upper())
        if not direction or str(order.get("positionSide") or "BOTH").upper() not in (direction, "BOTH"):
            continue
        symbol = str(order.get("symbol") or "").upper()
        matches = [(opened, pos) for opened, closed, pos, _ in exits.get((symbol, direction), ())
                   if start <= at <= closed and opened <= at]
        if len(matches) != 1 or not matches[0][0]:
            continue
        position = matches[0][1]
        qty = _decimal(order.get("executedQty"))
        if qty is None or qty <= 0:
            continue
        matched_qty[symbol, position["id"]] += qty
        position["orders"].append({
            "at_ms": at, "qty": float(qty), "price": _number(order.get("avgPrice")),
            "pnl_usd": _number(order.get("totalPnl")),
        })

    for candidates in exits.values():
        for _, _, pos, expected in candidates:
            observed = matched_qty[pos["symbol"], pos["id"]]
            if expected is not None and observed > expected:
                # A one-way reversal can also open the opposite position. The
                # public order does not identify how much belongs to either leg.
                pos["orders"].clear()
            pos["orders_complete"] = expected is not None and expected > 0 and observed == expected
            pos["orders"].sort(key=lambda o: o["at_ms"], reverse=True)
    positions.sort(key=lambda p: (p["closed_at_ms"], p["symbol"], p["id"]), reverse=True)
    return {"pnl_usd": float(total) if total_known else None, "positions": positions}
