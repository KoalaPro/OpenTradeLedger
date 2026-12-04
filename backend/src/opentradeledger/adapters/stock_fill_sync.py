"""Collect optional spot-equity history independently of the account's financial ledgers."""
from __future__ import annotations

from typing import Any

from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_flows import equity_fill_row


def stock_pair(venue: str, raw: Any, *, joined: bool = False) -> tuple[str, str] | None:
    pair = str(raw or "").strip().upper()
    if joined:
        for quote in ("USDT", "USDC", "USD"):
            if pair.endswith(quote):
                base = pair[:-len(quote)]
                break
        else:
            return None
    else:
        parts = pair.split("-")
        if len(parts) != 2 or not all(parts):
            return None
        base, quote = parts
    if classify_spot_stock_token(base, exchange=venue):
        return base, quote
    return None


def stock_fill_key(row: dict) -> tuple[str, str, str]:
    return str(row.get("symbol")), str(row.get("quote_asset")), str(row.get("trade_id"))


def stock_cash_ledger(meta: AdapterMeta, rows: list[dict] | None) -> list[dict]:
    ledger = []
    for row in rows or ():
        if isinstance(row, dict):
            flow = equity_fill_row(meta, **row, channel=f"spot:{row.get('quote_asset', '')}")
            if flow:
                ledger.append(flow)
    return ledger


async def collect_stock_fills(client, snapshot: dict, previous: dict, now_s: int, force_full: bool) -> None:
    """Commit verified pages even when the next page fails. Retry from the last success."""
    # Legacy plug-in clients can implement only the original snapshot protocol.
    if not hasattr(type(client), "iter_stock_fills"):
        return
    last_success = int(previous.get("_stock_fills_checked_ms") or 0)
    if last_success and last_success == int(now_s * 1000) and not force_full:
        snapshot["_stock_fills_checked_ms"] = last_success
        return
    since_ms = max(0, last_success - 300_000) if not force_full else 0
    complete = await read_stock_fills(client, snapshot, since_ms)
    snapshot["_stock_fills_checked_ms"] = int(now_s * 1000) if complete else (0 if force_full else last_success)


async def read_stock_fills(client, snapshot: dict, since_ms: int) -> bool:
    verified = {}
    try:
        async for row in client.iter_stock_fills(since_ms):
            if row.get("trade_id") not in (None, ""):
                verified[stock_fill_key(row)] = row
    except Exception as exc:
        snapshot.setdefault("warnings", []).append(f"stock_fills: {exc}")
        complete = False
    else:
        complete = True
    snapshot["stock_fills"] = list(verified.values())
    return complete


def checked_rows(batch: Any) -> list[dict]:
    if not isinstance(batch, list) or not all(isinstance(row, dict) for row in batch):
        raise ValueError("Invalid spot history page")
    return batch


def next_cursor(value: Any, seen: set[str]) -> str:
    cursor = str(value or "").strip()
    if not cursor or cursor in seen:
        raise ValueError("Spot history cursor did not advance")
    seen.add(cursor)
    return cursor
