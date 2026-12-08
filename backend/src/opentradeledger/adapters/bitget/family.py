"""Read Bitget ordinary/virtual sub-accounts without including custody or Stock+ accounts."""
import asyncio

from opentradeledger.adapters.family_read import (
    DAY, READ_ERRORS, balance, child, child_uid, empty_family, finish_history, history_start,
    number, rows, safe_name, text_id, transfer,
)

LIST = "/api/v3/user/sub-list"
UNIFIED = "/api/v3/account/sub-unified-assets"
SPOT = "/api/v2/spot/account/subaccount-assets"
FUTURES = "/api/v2/mix/account/sub-account-assets"
HISTORY = "/api/v3/account/sub-transfer-record"
CLASSIC_HISTORY = "/api/v2/spot/account/sub-main-trans-record"


async def _cursor_pages(read, unpack):
    cursor, seen = None, set()
    while True:
        page = await read(cursor)
        batch, next_cursor = unpack(page)
        yield rows(batch)
        if next_cursor in (None, ""):
            return
        cursor = text_id(next_cursor)
        if cursor in seen or not batch:
            raise ValueError("non-advancing Bitget cursor")
        seen.add(cursor)


def _list_page(page):
    if not isinstance(page["hasNext"], bool):
        raise ValueError("invalid Bitget hasNext")
    return page["list"], text_id(page["cursor"]) if page["hasNext"] else None


async def _discovery(client, accounts, modes):
    async for page in _cursor_pages(lambda c: client.get(LIST, {"limit": 100, "cursor": c}), _list_page):
        for item in page:
            if text_id(item["type"]) not in {"normal", "virtual"} or item.get("isCustodyManaged"):
                continue
            uid = child_uid(item["subUid"])
            modes[uid] = text_id(item["accountMode"])
            accounts[uid] = child(uid, safe_name(item.get("note") or item.get("username"), uid))


def _collect(account, kind, coins):
    # None of the group product APIs certifies the total across all Bitget wallets.
    known = {(b["account_type"], b["currency"]): b for b in account["balances"]}
    for row in coins:
        key = (kind, row["currency"])
        if key in known and known[key] != row:
            raise ValueError("inconsistent repeated asset")
        known[key] = row
    account["balances"] = list(known.values())
    if kind not in account["balance_scope"]:
        account["balance_scope"].append(kind)
    account["balance_status"] = "partial"


async def _balances(client, accounts, modes):
    if "UNIFIED" in modes.values():
        async def read_unified(cursor):
            if cursor:
                await asyncio.sleep(1)
            return await client.get(UNIFIED, {"limit": 50, "cursor": cursor})
        try:
            async for page in _cursor_pages(read_unified, lambda p: (p, p[-1]["cursor"] if len(p) >= 50 else None)):
                for row in page:
                    uid = child_uid(row["subUid"])
                    if modes.get(uid) == "UNIFIED":
                        _collect(accounts[uid], "UNIFIED", [balance("UNIFIED", a["coin"], a["equity"])
                                 for a in rows(row["assets"])])
        except READ_ERRORS:
            pass
    if "CLASSIC" not in modes.values():
        return
    try:
        async for page in _cursor_pages(lambda c: client.get(SPOT, {"limit": 50, "idLessThan": c}),
                                        lambda p: (p, p[-1]["id"] if len(p) >= 50 else None)):
            for row in page:
                uid = child_uid(row["userId"])
                if modes.get(uid) == "CLASSIC":
                    _collect(accounts[uid], "SPOT", [balance("SPOT", a["coin"], number(a["available"]) +
                             number(a["frozen"]) + number(a["locked"])) for a in rows(row["assetsList"])])
    except READ_ERRORS:
        pass
    for index, kind in enumerate(("USDT-FUTURES", "USDC-FUTURES", "COIN-FUTURES")):
        if index:
            # Bitget limits this endpoint to one request per UID every ten seconds.
            await asyncio.sleep(10)
        try:
            for row in rows(await client.get(FUTURES, {"productType": kind})):
                uid = child_uid(row["userId"])
                if modes.get(uid) == "CLASSIC":
                    _collect(accounts[uid], kind, [balance(kind, a["marginCoin"], a["accountEquity"])
                             for a in rows(row["assetList"])])
        except READ_ERRORS:
            continue


async def _history(client, parent, children, role, low, high, transfers, *, classic):
    params = {"startTime": low, "endTime": high, "role": role, "limit": 100}
    if classic:
        def unpack(p):
            return p, p[-1]["transferId"] if len(p) >= 100 else None
        read = lambda c: client.get(CLASSIC_HISTORY, {**params, "idLessThan": c})
    else:
        def unpack(p):
            return p["list"], p.get("cursor") if p["list"] else None
        read = lambda c: client.get(HISTORY, {**params, "cursor": c})
    status = "unavailable"
    try:
        async for page in _cursor_pages(read, unpack):
            status = "partial"
            for row in page:
                state = text_id(row["status"]).lower()
                if state in ("failed", "processing"):
                    continue
                if state != "successful":
                    raise ValueError("unknown Bitget transfer status")
                src, dst = child_uid(row["fromUserId"]), child_uid(row["toUserId"])
                if src == dst or parent not in (src, dst):
                    continue
                uid = dst if src == parent else src
                if uid not in children:
                    continue
                item = transfer(uid, "to" if src == parent else "from", row["ts" if classic else "createdTime"],
                                row["coin"], row["size" if classic else "amount"],
                                row.get("newTransferId") or row["transferId"], low, high)
                transfers[item["record_id"]] = item
        return "current"
    except READ_ERRORS:
        return status


async def fetch_family(client, now_s, previous):
    previous = previous or {}
    result = empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result
    accounts, modes = {}, {}
    try:
        await _discovery(client, accounts, modes)
        result["discovery_status"] = "current"
    except READ_ERRORS:
        if accounts:
            result["discovery_status"] = "partial"
    if result["discovery_status"] == "unavailable":
        # Classic exposes virtual sub-accounts, but this list alone cannot certify all regular children.
        try:
            async for page in _cursor_pages(
                lambda c: client.get("/api/v2/user/virtual-subaccount-list", {"limit": 100, "idLessThan": c}),
                lambda p: (p["subAccountList"], p["endId"] if len(p["subAccountList"]) >= 100 else None),
            ):
                for row in page:
                    uid = child_uid(row["subAccountUid"])
                    accounts[uid] = child(uid, safe_name(row.get("label") or row.get("subAccountName"), uid))
                    modes[uid] = "CLASSIC"
                result["discovery_status"] = "partial"
        except READ_ERRORS:
            pass
    result["accounts"] = list(accounts.values())
    await _balances(client, accounts, modes)
    parent = str(previous.get("parent_uid") or "")
    if not parent or not accounts:
        if not accounts and result["discovery_status"] == "current":
            result["transfer_status"] = "not_applicable"
        return result
    high = int(now_s * 1000)
    low = max(high - 90 * DAY + 1, history_start(previous, high, 90 * DAY))
    transfers, statuses = {}, []
    for role in ("initiator", "receiver"):
        status = await _history(client, parent, accounts, role, low, high, transfers, classic=False)
        if status == "unavailable":
            status = await _history(client, parent, accounts, role, low, high, transfers, classic=True)
        statuses.append(status)
    if result["discovery_status"] != "current":
        statuses.append("partial")
    finish_history(result, statuses, transfers, low, high)
    return result
