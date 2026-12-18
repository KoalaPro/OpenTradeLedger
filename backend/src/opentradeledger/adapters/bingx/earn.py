"""BingX Wealth is separate from Spot. Dual Investment explains part of its NAV."""
from decimal import Decimal

import httpx

from opentradeledger.adapters.bingx.records import BingxApiError, bingx_number
from opentradeledger.adapters.earn import earn_rows, earn_totals

OVERVIEW = "/openApi/account/v1/allAccountBalance"
POSITIONS = "/openApi/wealth/v1/product/dual-currency/position"


def wealth_total(data):
    rows = data.get("result") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("Invalid account overview")
    amounts = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("accountType"):
            raise ValueError("Invalid account")
        # The API documentation spells the Earn account code 'eran'.
        if str(row["accountType"]).strip().lower() in {"eran", "earn", "wealth"}:
            value = bingx_number(row.get("usdtBalance"))
            if value is None or value < 0:
                raise ValueError("Invalid Wealth value")
            amounts.add(value)
    if len(amounts) > 1:
        raise ValueError("Conflicting Wealth totals")
    return next(iter(amounts), None)


def invested_units(rows):
    if not isinstance(rows, list):
        raise ValueError("Invalid dual investment positions")
    orders = {}
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("orderNo") or "").strip():
            raise ValueError("Missing position ID")
        key = str(row["orderNo"]).strip()
        status = str(row.get("status"))
        if status not in {"2", "4", "5", "6", "7", "9"}:
            raise ValueError("Unknown position status")
        # An order in processing, settlement or refund is not confirmed principal.
        if status != "5":
            orders[key] = None
            continue
        if (not isinstance(row.get("investmentAsset"), str) or not row["investmentAsset"].strip()
                or (bingx_number(row.get("amount")) or 0) <= 0):
            raise ValueError("Invalid investment amount")
        item = {"coin": row["investmentAsset"].strip().upper(), "qty": Decimal(str(row["amount"]))}
        if key in orders and orders[key] != item:
            orders[key] = None
        else:
            orders[key] = item
    return earn_totals([v for v in orders.values() if v], "coin", "qty")


async def read_wealth(client, warnings):
    result = {"earn_total_usd": None, "earn_balances": {}}
    unavailable = []
    for path, key, parse in ((OVERVIEW, "earn_total_usd", wealth_total), (POSITIONS, "earn_balances", invested_units)):
        try:
            result[key] = parse(await client.request_readonly("GET", path))
        except (BingxApiError, httpx.HTTPError, ValueError):
            unavailable.append(key)
            warnings.append(f"BingX {key} unavailable. 理财账户信息不完整。")
    if unavailable:
        result["_wealth_unavailable"] = unavailable
    return result


def wealth_rows(snap, prices):
    rows = [(coin, qty, value, "DUAL_INVESTMENT") for coin, qty, value, _ in earn_rows(snap, prices)]
    value = sum(row[2] for row in rows)
    nav = snap.get("earn_total_usd")
    if nav is None:
        return value, rows, 0.0
    if nav <= 0:
        return 0.0, [], 0.0
    # No synthetic USDT quantity for unidentified products. The NAV always wins.
    if value > nav + 0.005:
        # A stale order or a different valuation cannot justify inventing a unit price.
        return nav, [], nav
    return nav, rows, max(0.0, nav - value)
