"""Build public trade notifications and advance their reduction and settlement markers."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import TYPE_CHECKING, Sequence

from opentradeledger.config import AlertKind, NotificationPolicy
from opentradeledger.core.notifier import bark_number, with_order_details

if TYPE_CHECKING:
    from opentradeledger.core.copy_watcher import LeadOrderRecord, LeadTradeActivity, PortfolioSlotSnapshot

_BJ_TZ = timezone(timedelta(hours=8))
ORDER_HISTORY_WINDOW_MS = 14 * 86_400_000


def order_group(order: LeadOrderRecord) -> str:
    # Public order time has millisecond precision. A bucket may contain several genuine orders.
    return f"{order.order_time_ms}:{order.symbol}:{order.side}:{order.position_side}:{order.order_type}"


def fmt_bj_ms(ts_ms: int) -> str:
    if ts_ms <= 0:
        return "-"
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=_BJ_TZ).strftime("%m-%d %H:%M:%S")


def _public_fill_line(at_ms: int, qty: float, price: float | None, pnl: float | None = None) -> str:
    parts = [f"{fmt_bj_ms(at_ms)}.{at_ms % 1000:03}", f"数量 {bark_number(qty)}"]
    if price is not None:
        parts.append(f"均价 {bark_number(price)}")
    if pnl is not None:
        parts.append(f"已实现 {bark_number(pnl)} U")
    return " · ".join(parts)


def trade_kind(action: str) -> AlertKind:
    if action in ("开多", "开空"):
        return "watch_open"
    if action.startswith("首次减仓") or action in ("平多", "平空"):
        return "watch_reduce"
    if action.endswith("全部平仓"):
        return "watch_close"
    return "watch_one_way"


def _trade_messages(
    snap: PortfolioSlotSnapshot, act: LeadTradeActivity, fresh: Sequence[tuple[LeadOrderRecord, str]], policy: NotificationPolicy
) -> list[dict]:
    groups: dict[tuple[str, str, str], list[tuple[LeadOrderRecord, str]]] = {}
    for order, event_key in fresh:
        if not policy.allows(trade_kind(order.action_zh), at_ms=order.order_time_ms):
            continue
        groups.setdefault((order.symbol, order.position_side, order.action_zh), []).append((order, event_key))
    positions = {(p.symbol, p.position_side): p for p in act.inferred_positions}
    messages = []
    for (symbol, side, action), events in groups.items():
        legs = sorted((order for order, _ in events), key=lambda o: o.order_time_ms)
        collapse_key = json.dumps(["copy-trade", snap.portfolio_id, sorted(key for _, key in events)])
        bark_id = hashlib.sha256(collapse_key.encode()).hexdigest()
        qty = sum(Decimal(str(o.executed_qty)) for o in legs)
        avg = sum(o.executed_qty * o.avg_price for o in legs) / float(qty)
        pnl = sum(o.realized_pnl for o in legs)
        parts = [
            f"({len(legs)}笔合并) " if len(legs) > 1 else "",
            f"数量 {qty:f} 均价 {bark_number(avg)}",
        ]
        is_exit = trade_kind(action) == "watch_reduce"
        if (is_exit or pnl) and all(o.pnl_disclosed for o in legs):
            parts.append(f"｜已实现 {bark_number(pnl)} U")
        position = positions.get((symbol, side))
        if position:
            parts.append(
                f"｜在途{position.side_zh} {position.qty:g} 推算均价 {bark_number(position.avg_entry_price)}"
            )
        elif side in ("LONG", "SHORT"):
            parts.append(f"｜未推算到在途{'多' if side == 'LONG' else '空'}仓")
        parts.append(f" (北京时间 {legs[-1].time_bj}.{legs[-1].order_time_ms % 1000:03})")
        body = "".join(parts)
        if len(legs) > 1:
            lines = (_public_fill_line(o.order_time_ms, o.executed_qty, o.avg_price,
                                       o.realized_pnl if is_exit and o.pnl_disclosed else None) for o in reversed(legs))
            body = with_order_details(body, lines, len(legs))
        messages.append(
            {
                "category": trade_kind(action),
                "title": f"📊 {snap.nickname} {symbol} {action}",
                "body": body,
                "bark_params": {"id": bark_id, "sound": "bell", "level": "timeSensitive", "group": "binance-copy-trade"},
            }
        )
    return messages


def receipt_key(pos: dict) -> str:
    # Fallback IDs in older snapshots include the mutable settlement time.
    identity = str(pos["id"])
    prefix, sep, rest = identity.partition(":")
    opened = rest.partition(":")[0]
    if sep and prefix == pos["side"] and opened.isdecimal() and int(opened) > 0:
        identity = f"opened-{opened}"
    return f"{pos['symbol']}:{pos['side']}:{identity}"


def build_close_cursor(previous: dict, order_cursor: dict | None, start_ms: int) -> dict:
    if "close_alerts" in previous:
        return previous["close_alerts"]
    # An upgraded target may already have alerted for dozens of reductions.
    # Seed it from its durable order cursor, including orders outside the 15-row preview.
    receipts = (previous.get("close_summary") or {}).get("positions", [])
    settled = {receipt_key(p): p["closed_at_ms"] for p in receipts}
    last_close = {}
    for p in receipts:
        key = (p["symbol"], p["side"])
        last_close[key] = max(last_close.get(key, 0), p["closed_at_ms"])
    reductions = {}
    for group in (order_cursor.get("buckets", {}) if isinstance(order_cursor, dict) else {}):
        at, symbol, direction, side, _ = group.split(":", 4)
        if (side, direction) in (("LONG", "SELL"), ("SHORT", "BUY")) and int(at) > last_close.get((symbol, side), 0):
            key = f"{symbol}:{side}"
            reductions[key] = min(reductions.get(key, int(at)), int(at))
    return {"since_ms": previous.get("trade_updated_at_ms") or start_ms, "settled": settled, "reductions": reductions}


def _exit_side(order: LeadOrderRecord) -> str:
    side = "LONG" if order.side == "SELL" else "SHORT"
    if order.position_side == side or (order.position_side == "BOTH" and (order.one_way_reduction or order.realized_pnl)):
        return side
    return ""


def position_messages(
    snap: PortfolioSlotSnapshot, summary: dict, act: LeadTradeActivity | None,
    fresh: Sequence[tuple[LeadOrderRecord, str]], cursor: dict, wall_ms: int, policy: NotificationPolicy,
) -> list[dict]:
    settled = cursor["settled"]
    reductions = cursor["reductions"]
    cutoff = wall_ms - ORDER_HISTORY_WINDOW_MS
    closed_through = {}
    for identity, closed in list(settled.items()):
        if closed < cutoff:
            del settled[identity]
            continue
        key = ":".join(identity.split(":", 2)[:2])
        closed_through[key] = max(closed_through.get(key, 0), closed)
    messages = []
    ended_reductions = cursor.setdefault("recheck_after_close", {})
    for pos in reversed(summary["positions"]):
        side, symbol, closed = pos["side"], pos["symbol"], pos["closed_at_ms"]
        key = f"{symbol}:{side}"
        identity = receipt_key(pos)
        new = identity not in settled and closed >= cursor["since_ms"]
        settled[identity] = max(settled.get(identity, 0), closed)
        closed_through[key] = max(closed_through.get(key, 0), closed)
        if key in reductions and reductions[key] <= closed:
            reductions.pop(key)
            ended_reductions[key] = closed
        if not new or not policy.allows("watch_close", at_ms=closed):
            continue
        label = {"LONG": "多仓", "SHORT": "空仓"}.get(side, "仓位")
        parts = []
        if pos["qty"] is not None:
            parts.append(f"累计平仓数量 {Decimal(str(pos['qty'])):f}")
        if pos["avg_close_price"] is not None:
            parts.append(f"平仓均价 {bark_number(pos['avg_close_price'])}")
        if pos["orders_complete"]:
            parts.append(f"{len(pos['orders'])} 笔平仓")
        pnl = pos["pnl_usd"]
        parts.append(f"结算收益 {'+' if pnl > 0 else ''}{bark_number(pnl)} U" if pnl is not None else "结算收益未公开")
        parts.append(f"北京时间 {fmt_bj_ms(closed)}")
        orders = pos["orders"]
        if not pos["orders_complete"]:
            parts.append(f"已匹配 {len(orders)} 笔，逐笔明细不全" if orders else "逐笔明细未取得")
        lines = (_public_fill_line(o["at_ms"], o["qty"], o.get("price"), o.get("pnl_usd")) for o in orders)
        bark_id = hashlib.sha256(f"copy-settlement:{snap.portfolio_id}:{identity}".encode()).hexdigest()
        messages.append({
            "category": "watch_close",
            "title": f"📊 {snap.nickname} {symbol} {label}全部平仓",
            "body": with_order_details("｜".join(parts), lines, len(orders)),
            "bark_params": {"id": bark_id, "sound": "bell", "level": "timeSensitive", "group": "binance-copy-trade"},
        })

    if act is None:
        return messages
    # A late receipt can split a series of reductions that was previously
    # treated as a single position. Recover the first exit of the reopened side.
    candidates = list(fresh)
    if ended_reductions:
        fresh_orders = {order for order, _ in fresh}
        for order in reversed(act.orders):
            side = _exit_side(order)
            key = f"{order.symbol}:{side}"
            if key in ended_reductions and order.order_time_ms > closed_through.get(key, ended_reductions[key]):
                if order not in fresh_orders:
                    candidates.append((order, f"reopened:{order_group(order)}:{order.order_id}"))
                del ended_reductions[key]
        ended_reductions.clear()
        candidates.sort(key=lambda pair: pair[0].order_time_ms)
    ordinary = []
    for order, event_key in candidates:
        side = _exit_side(order)
        if not side:
            ordinary.append((order, event_key))
            continue
        key = f"{order.symbol}:{side}"
        if key in reductions or order.order_time_ms <= closed_through.get(key, 0):
            continue
        reductions[key] = order.order_time_ms
        first = replace(order, position_side=side, action_zh="首次减仓（多）" if side == "LONG" else "首次减仓（空）")
        ordinary.append((first, event_key))
    return messages + _trade_messages(snap, act, ordinary, policy)
