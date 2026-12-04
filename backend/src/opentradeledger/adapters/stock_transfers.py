"""Project confirmed stock-token transfers from the account's existing funding receipts."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, NamedTuple

from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_flows import equity_movement_row
from opentradeledger.core.venue_primitives import norm_ms


class TransferSource(NamedTuple):
    currency: str
    amount: str
    status: str
    settled_deposits: tuple[str, ...]
    settled_withdrawals: tuple[str, ...]
    identifiers: tuple[str, ...]
    dates: tuple[str, ...]


_SOURCES = {
    "okx": TransferSource("ccy", "amt", "state", ("2",), ("2",),
                          ("depId", "wdId", "txId"), ("ts",)),
    "bybit": TransferSource("coin", "amount", "status", ("3", "10012", "success", "completed"),
                            ("success", "blockchainconfirmed", "completed"),
                            ("id", "withdrawId", "txID"), ("successAt", "createTime")),
    "bingx": TransferSource("coin", "amount", "status", ("6", "completed", "success", "credited"),
                            ("6", "completed", "success"), ("id", "txId"),
                            ("insertTime", "applyTime", "completeTime", "createTime", "time")),
    "kucoin": TransferSource("currency", "amount", "status", ("success", "completed", "confirmed"),
                             ("success", "completed", "confirmed"), ("id", "walletTxId"), ("createdAt",)),
    "htx": TransferSource("currency", "amount", "state", ("safe", "confirmed", "completed"),
                          ("safe", "confirmed", "completed"), ("id", "tx-hash"), ("created-at",)),
    "binance": TransferSource("asset", "amount", "status", ("1",), ("6",),
                              ("id", "txId"), ("time_ms",)),
    "mexc": TransferSource("coin", "amount", "status", ("5", "12", "success", "completed"),
                           ("7", "success", "completed"), ("id", "txId"), ("_time_ms", "insertTime", "applyTime")),
}


def _first(row, keys):
    return next((row[k] for k in keys if row.get(k) not in (None, "")), None)


def _timestamp(value):
    if isinstance(value, str) and not value.isdecimal():
        try:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return int(date.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            return 0
    return norm_ms(value)


def _receipts(venue, snap):
    if venue == "binance":
        for row in snap.get("cashflows") or ():
            if isinstance(row, dict) and row.get("cf_type") in {"WITHDRAW", "DEPOSIT"}:
                yield row["cf_type"] == "DEPOSIT", row, row.get("raw") or {}
    elif venue == "mexc":
        for row in snap.get("transfers") or ():
            if isinstance(row, dict) and row.get("_source") in {"spot_deposit", "spot_withdraw"}:
                yield row["_source"] == "spot_deposit", row, row
    else:
        for stream in ("deposits", "withdrawals"):
            for row in snap.get(stream) or ():
                if isinstance(row, dict):
                    yield stream == "deposits", row, row


def _bybit_internal_deposits(meta, snapshot):
    rows = []
    for receipt in snapshot.get("internal_deposits") or ():
        if not isinstance(receipt, dict) or str(receipt.get("status") or "").lower() not in {"2", "success", "completed"}:
            continue
        symbol = str(receipt.get("coin") or "").upper()
        if classify_spot_stock_token(symbol, exchange="BYBIT"):
            row = _movement(meta, symbol, receipt.get("id"), receipt.get("createdTime"), "Transfer In",
                            receipt.get("amount"), True, None, None)
            if row:
                rows.append(row)
    return rows


def _hypercore_transfers(meta, snap):
    account = str(snap.get("wallet_address") or "").lower()
    rows = []
    for receipt in snap.get("ledger_updates") or ():
        if not isinstance(receipt, dict):
            continue
        event = receipt.get("delta") or {}
        if not account or not isinstance(event, dict) or event.get("type") != "spotTransfer":
            continue
        sender = str(event.get("user") or "").lower()
        receiver = str(event.get("destination") or "").lower()
        if not sender or not receiver or sender == receiver or account not in {sender, receiver}:
            continue
        symbol = str(event.get("token") or "").upper()
        if not classify_spot_stock_token(symbol, exchange="HYPERLIQUID", token_index=event.get("tokenIndex")):
            continue
        direction = "Transfer In" if receiver == account else "Transfer Out"
        row = _movement(meta, symbol, receipt.get("hash"), receipt.get("time"), direction,
                        event.get("amount"), receiver == account, event.get("fee"), event.get("feeToken"))
        if row:
            rows.append(row)
    return rows


def _movement(meta, symbol, reference, stamp, kind, amount, incoming, fee, fee_asset):
    try:
        units = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return None
    if not units.is_finite() or units <= 0:
        return None
    return equity_movement_row(meta, symbol=symbol, record_id=reference, time_ms=_timestamp(stamp), kind=kind,
                               qty=units if incoming else -units, channel="funding:" + kind.lower(),
                               fee=fee, fee_asset=fee_asset)


def stock_transfer_rows(meta, snapshot: Mapping[str, Any], *, catalog=None):
    venue = meta.venue_id.lower()
    if venue == "hyperliquid":
        return _hypercore_transfers(meta, snapshot)
    source = _SOURCES[venue]
    result = _bybit_internal_deposits(meta, snapshot) if venue == "bybit" else []
    for incoming, row, original in _receipts(venue, snapshot):
        if not isinstance(original, dict):
            continue
        status = str(original.get(source.status) or "").lower()
        if status not in (source.settled_deposits if incoming else source.settled_withdrawals):
            continue
        symbol = str(row.get(source.currency) or "").upper()
        token = classify_spot_stock_token(symbol, exchange=venue, dynamic_catalog=catalog)
        if not token:
            continue
        fee = _first(original, ("transactionFee", "withdrawFee", "fee"))
        currency = _first(original, ("feeCcy", "feeCurrency", "feeCoin", "fee-currency")) or symbol
        event = _movement(meta, symbol, _first(original, source.identifiers), _first(row, source.dates),
                          "Deposit" if incoming else "Withdrawal", row.get(source.amount), incoming, fee, currency)
        if event:
            if token.get("stock_market"):
                event["stock_market"] = token["stock_market"]
            result.append(event)
    return result
