"""Display-only stock activity. Its amounts never enter deposits, P&L or balances."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from typing import TYPE_CHECKING, Any

from opentradeledger.core.venue_primitives import TZ_BEIJING

if TYPE_CHECKING:
    from opentradeledger.adapters.base import AdapterMeta


def _number(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    if not amount:
        return Decimal(0)
    return amount if -100 <= amount.adjusted() <= 100 else None


def _amount(value: Decimal, places: int = 0) -> str:
    integer, _, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0").ljust(places, "0")
    return f"{integer}.{fraction}" if fraction else integer


def _event(meta, symbol, record_id, time_ms, channel, kind, kind_zh):
    asset = str(symbol or "").strip().upper()
    execution = str(record_id).strip() if record_id is not None else ""
    ts = _number(time_ms)
    if not asset or not execution or ts is None or not 1 <= ts < 253402214400000:
        return None
    timestamp = int(ts)
    return {
        "flow_id": json.dumps([channel, asset, execution], ensure_ascii=False, separators=(",", ":")),
        "venue_id": meta.venue_id, "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
        "time_ms": timestamp,
        "time_str": datetime.fromtimestamp(timestamp / 1000, TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
        "type": kind, "type_zh": kind_zh, "symbol": asset,
    }


def _attach_fee(row, fee, fee_asset):
    commission = _number(fee)
    currency = str(fee_asset or "").strip().upper()
    if commission is not None and currency:
        row["fee_detail"] = f"{_amount(commission)} {currency}"


_MOVEMENT_NAMES = {
    "Deposit": "充值", "Withdrawal": "提现", "Transfer In": "转入", "Transfer Out": "转出",
    "Dividend": "股息", "Fee": "手续费", "Reward": "奖励",
}


def equity_movement_row(
    meta: AdapterMeta, *, symbol: str, record_id: Any, time_ms: Any, kind: str,
    qty: Any, channel: str, fee: Any = None, fee_asset: str = "",
) -> dict[str, Any] | None:
    kind = str(kind).strip().title()
    units = _number(qty)
    if kind not in _MOVEMENT_NAMES or units is None or not units:
        return None
    row = _event(meta, symbol, record_id, time_ms, channel, kind, _MOVEMENT_NAMES[kind])
    if row is not None:
        sign = "+" if units > 0 else "-"
        row["change"] = f"{sign}{_amount(abs(units))} {row['symbol']}"
        _attach_fee(row, fee, fee_asset)
    return row


def equity_fill_row(
    meta: AdapterMeta, *, symbol: str, trade_id: Any, time_ms: Any, side: str, qty: Any,
    price: Any = None, quote_amount: Any = None, quote_asset: str = "USDT",
    fee: Any = None, fee_asset: str = "", channel: str = "spot",
) -> dict[str, Any] | None:
    direction = str(side or "").strip().lower()
    units = _number(qty)
    if direction not in {"buy", "sell"} or units is None or units <= 0:
        return None
    row = _event(meta, symbol, trade_id, time_ms, channel, direction.title(), "买入" if direction == "buy" else "卖出")
    if row is None:
        return None
    quote = str(quote_asset or "").strip().upper()
    px = _number(price)
    value = _number(quote_amount)
    if value is None:
        value = units * px if px is not None and px > 0 else None
    elif (px is None or px <= 0) and value > 0:
        px = value / units
    sign, cash_sign = ("+", "-") if direction == "buy" else ("-", "+")
    change = f"{sign}{_amount(units)} {row['symbol']}"
    places = 2 if quote in {"USD", "USDT", "USDC", "EUR", "FDUSD"} else 0
    if quote and value is not None and value > 0:
        change += f" / {cash_sign}{_amount(value, places)} {quote}"
    row["change"] = change
    if quote and px is not None and px > 0:
        row["price_detail"] = f"{_amount(px, places)} {quote}"
    _attach_fee(row, fee, fee_asset)
    return row


def unique_stock_flows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse replayed source IDs within a single account; legacy ID-less rows stay intact."""
    result = []
    indices: dict[str, int] = {}
    for row in rows:
        key = row.get("flow_id")
        if key and key in indices:
            result[indices[key]] = row
        else:
            if key:
                indices[key] = len(result)
            result.append(row)
    return result


def _flow_time(row: dict[str, Any]) -> int:
    value = row.get("time_ms")
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    try:
        stamp = datetime.fromisoformat(str(row.get("time_str", "")))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=TZ_BEIJING)
        return int(stamp.timestamp() * 1000)
    except (ValueError, OverflowError):
        return 0


def ordered_stock_flows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=_flow_time, reverse=True)
