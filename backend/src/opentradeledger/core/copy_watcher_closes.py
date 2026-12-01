"""Match a single lead portfolio's public exit orders to settled positions."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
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
        if not symbol or not 0 < closed <= end:
            continue
        opened = int(row.get("opened") or 0)
        identity = str(row.get("positionId") or f"{side}:{opened}:{closed}")
        key = symbol, identity
        updated = int(row.get("updateTime") or closed)
        if key not in settled or updated > settled[key][0]:
            settled[key] = updated, row, opened, closed

    exits = defaultdict(list)
    positions = []
    prior_samples = {}
    total = Decimal(0)
    total_known = True
    for (symbol, identity), (_, row, opened, closed) in settled.items():
        side = str(row.get("side") or "").upper()
        lev = _number(row.get("leverage"))
        leverage = int(lev) if lev is not None and lev >= 1 and lev.is_integer() else None
        if closed < start:
            # Older rows can be present on the last page. Keep one reference per side
            # without including that historical position in the displayed period's PnL.
            key = symbol, side
            if leverage and side in ("LONG", "SHORT") and closed > prior_samples.get(key, {}).get("closed_at_ms", 0):
                prior_samples[key] = {"symbol": symbol, "side": side, "closed_at_ms": closed, "leverage": leverage}
            continue
        pnl = _decimal(row.get("closingPnl"))
        if pnl is None:
            total_known = False
        else:
            total += pnl
        position = {
            "id": identity, "symbol": symbol, "side": side, "closed_at_ms": closed,
            "qty": _number(row.get("closedVolume")), "avg_close_price": _number(row.get("avgClosePrice")),
            "leverage": leverage, "pnl_usd": float(pnl) if pnl is not None else None, "orders": [], "orders_complete": False,
        }
        positions.append(position)
        if side in ("LONG", "SHORT"):
            exits[symbol, side].append((opened, closed, position, _decimal(row.get("closedVolume"))))

    # An identified order can appear more than once. Anonymous orders in the same
    # millisecond can be separate executions and must retain their multiplicity.
    identified = {}
    summary = {"pnl_usd": float(total) if total_known else None, "positions": positions}
    if prior_samples:
        summary["prior_leverage_samples"] = list(prior_samples.values())
    if not positions:
        return summary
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
    return summary


def _entry_time_ms(position: dict, snapshot_ms: int) -> int:
    if position.get("opened_at_ms"):
        return position["opened_at_ms"]
    # Older snapshots stored the inferred entry in Beijing time without its year.
    if not snapshot_ms or not position.get("opened_at_bj"):
        return 0
    zone = timezone(timedelta(hours=8))
    observed = datetime.fromtimestamp(snapshot_ms / 1000, zone)
    for year in (observed.year, observed.year - 1):
        try:
            entry = datetime.strptime(f"{year}-{position['opened_at_bj']}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone)
        except ValueError:
            continue
        if entry <= observed:
            return int(entry.timestamp()) * 1000
    return 0


def positions_with_leverage_estimates(snapshot: dict) -> list[dict]:
    """Use only this trader's settled positions, as known before the inferred entry."""
    history = snapshot.get("close_summary") or {}
    samples = defaultdict(list)
    for row in chain(history.get("positions", []), history.get("prior_leverage_samples", [])):
        if row.get("leverage") and row.get("side") in ("LONG", "SHORT"):
            samples[row["symbol"]].append(row)
    disclosed = {(row["symbol"], row["position_side"]) for row in snapshot.get("public_position_leverages") or []}
    positions = []
    for position in snapshot.get("inferred_positions") or []:
        symbol, side = position["symbol"], position["position_side"]
        if (symbol, side) not in disclosed:
            cutoff = _entry_time_ms(position, snapshot.get("trade_updated_at_ms", 0))
            eligible = (row for row in samples[symbol] if row["closed_at_ms"] <= cutoff)
            reference = max(eligible, key=lambda row: (row["side"] == side, row["closed_at_ms"]), default=None)
            if reference:
                estimate = {
                    "value": reference["leverage"], "side": reference["side"], "closed_at_ms": reference["closed_at_ms"],
                }
                position = {**position, "leverage_estimate": estimate}
        positions.append(position)
    return positions
