"""Validation and pagination used by the Binance, MEXC and OKX master-key readers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

import httpx

from opentradeledger.core.venue_primitives import USD_CASH_ASSETS

DAY = 86_400_000
READ_ERRORS = (RuntimeError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError, InvalidOperation)


def text_id(value):
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        raise ValueError("missing exchange identifier")
    value = str(value).strip()
    if not value or value.lower() in {"null", "none"}:
        raise ValueError("missing exchange identifier")
    return value


def child_uid(value):
    uid = text_id(value)
    if not uid.isascii() or not uid.isdigit() or int(uid) == 0:
        raise ValueError("invalid sub-account UID")
    return uid


def rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("invalid exchange list")
    return value


def number(value):
    n = Decimal(text_id(value) if not isinstance(value, (float, Decimal)) else str(value))
    if not n.is_finite():
        raise ValueError("nonfinite exchange amount")
    return n


def balance(kind, coin, amount, available=None):
    row = {"account_type": kind, "currency": text_id(coin).upper(), "amount": format(number(amount), "f")}
    if available not in (None, ""):
        row["available_amount"] = format(number(available), "f")
    return row


def spot_balances(raw):
    return [balance("SPOT", row["asset"], number(row["free"]) + number(row["locked"]), row["free"])
            for row in rows(raw["balances"])]


def child(uid, name):
    return {"uid": child_uid(uid), "name": name, "balance_status": "unavailable", "balance_scope": [],
            "balances": [], "equity_usd": None}


def safe_name(name, uid):
    if not isinstance(name, str) or not name.strip() or "@" in name or name.strip() == str(uid):
        return f"••••{uid[-4:]}" if len(uid) > 4 else "Sub-account"
    return name.strip()


def valuation(balances, prices):
    total = Decimal(0)
    for row in balances:
        quantity = number(row["amount"])
        if quantity == 0:
            continue
        coin = row["currency"]
        price = Decimal(1) if coin in USD_CASH_ASSETS else number(prices[coin])
        if price <= 0:
            raise ValueError("invalid mark")
        total += quantity * price
    return total


async def mark(balances, get_prices):
    try:
        return valuation(balances, {})
    except KeyError:
        return valuation(balances, await get_prices())


def price_loader(get_tickers):
    cache = None

    async def load():
        nonlocal cache
        if cache is None:
            quotes = rows(await get_tickers())
            cache = {r['symbol'][:-4]: r.get('price') for r in quotes
                     if isinstance(r.get('symbol'), str) and r['symbol'].endswith('USDT')}
        return cache
    return load


def empty_family(previous):
    status = "not_applicable" if (previous or {}).get("account_role") == "subaccount" else "unavailable"
    return {"discovery_status": status, "transfer_status": status, "accounts": [], "transfers": []}


async def pages(read, key, limit, *, timestamp_cursor=False):
    """Keep valid earlier pages on failure. Timestamp cursors overlap their last millisecond."""
    result, seen, cursor = [], set(), None
    for page in range(1, 1001):
        try:
            payload = await read(cursor if timestamp_cursor else page)
            total = None
            if isinstance(payload, tuple):
                payload, reported_total = payload
                total = int(text_id(reported_total))
                if total < 0:
                    raise ValueError("invalid reported total")
            batch = rows(payload)
            if len(batch) > limit:
                raise ValueError("oversized page")
            before = len(seen)
            for row in batch:
                rid = text_id(key(row))
                if rid not in seen:
                    seen.add(rid)
                    result.append(row)
            if total is not None and len(seen) > total:
                break
            if (total is None and len(batch) < limit) or len(seen) == total:
                return result, "current"
            if len(seen) == before:
                break
            if timestamp_cursor:
                next_cursor = min(int(r["ts"]) for r in batch) + 1
                if cursor is not None and next_cursor >= cursor:
                    break
                cursor = next_cursor
        except READ_ERRORS:
            break
    return result, "partial" if result else "unavailable"


def transfer(uid, direction, when, coin, amount, record_id, low, high):
    ts = int(text_id(when))
    value = number(amount)
    if not low <= ts <= high or value <= 0 or direction not in ("from", "to"):
        raise ValueError("invalid sub-account transfer")
    return {"uid": child_uid(uid), "time_ms": ts, "currency": text_id(coin).upper(), "amount": format(value, "f"),
            "direction": direction, "record_id": text_id(record_id), "status": "success"}


def history_start(previous, now_ms, lookback):
    previous = previous or {}
    through = int(previous.get("transfers_through_ms") or 0)
    if 0 < through <= now_ms:
        return max(1, through - DAY)
    return max(1, now_ms - lookback + 1)


def finish_history(result, statuses, transfers, low, high):
    result["transfers"] = list(transfers.values())
    if statuses and all(status == "current" for status in statuses):
        result.update(transfer_status="current", transfers_from_ms=low, transfers_through_ms=high)
    elif transfers or "current" in statuses or "partial" in statuses:
        result["transfer_status"] = "partial"


def settled(status):
    value = text_id(status).upper()
    if value in {"SUCCESS", "CONFIRMED", "COMPLETED"}:
        return True
    if value in {"FAILURE", "FAILED", "PENDING", "PROCESSING", "CANCELED", "CANCELLED"}:
        return False
    raise ValueError("unknown transfer status")


def verified_peers(store, venue):
    peers = set(getattr(store, "family_peer_uids", ()))
    family = store.venue_scope(venue).get_kv(f"{venue}_subaccounts") or {}
    for account in family.get("accounts", ()):
        if account.get("identity_verified", True) and account.get("uid"):
            peers.add(str(account["uid"]))
    return {str(uid) for uid in peers if uid}
