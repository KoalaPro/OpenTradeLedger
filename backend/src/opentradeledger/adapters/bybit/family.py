"""Bybit ordinary member assets and universal transfers, both read-only queries."""
from opentradeledger.adapters.family_read import (
    DAY, READ_ERRORS, balance, child, child_uid, empty_family, finish_history, history_start,
    number, rows, settled, text_id, transfer,
)


async def _coins(client, account):
    data = await client.request_readonly("GET", "/v5/asset/asset-overview", {
        "memberId": account["uid"], "valuationCurrency": "USD",
    })
    total = number(data["totalEquity"])
    balances, scopes = [], []
    for item in rows(data["list"]):
        kind = text_id(item["accountType"])
        if item.get("valuationCurrency", "USD") != "USD":
            raise ValueError("unexpected reporting currency")
        scopes.append(kind)
        if item.get("categories"):
            groups = [(kind + "/" + text_id(g["category"]), g) for g in rows(item["categories"])]
        else:
            groups = [(kind, item)]
        for label, group in groups:
            for row in rows(group.get("coinDetail", [])):
                balances.append(balance(label, row["coin"], row["equity"]))
    account.update(balances=balances, balance_scope=scopes, equity_usd=format(total, "f"), balance_status="current")


async def _transfers(client, parent, children, start, end, transfers):
    seen, cursor, status = set(), None, "unavailable"
    try:
        while True:
            p = {"startTime": start, "endTime": end, "status": "SUCCESS", "limit": 50}
            if cursor:
                p["cursor"] = cursor
            page = await client.request_readonly("GET", "/v5/asset/transfer/query-universal-transfer-list", p)
            for row in rows(page["list"]):
                if not settled(row["status"]):
                    continue
                src, dst = child_uid(row["fromMemberId"]), child_uid(row["toMemberId"])
                if src == dst or parent not in (src, dst):
                    continue
                uid = dst if src == parent else src
                if uid not in children:
                    continue
                item = transfer(uid, "to" if src == parent else "from", row["timestamp"], row["coin"],
                                row["amount"], row["transferId"], start, end)
                transfers[item["record_id"]] = item
            status = "partial"
            cursor = page["nextPageCursor"]
            if not cursor:
                return "current"
            cursor = text_id(cursor)
            if cursor in seen:
                break
            seen.add(cursor)
    except READ_ERRORS:
        pass
    return status


async def fetch_family(client, now_s, previous):
    previous = previous or {}
    result = empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result
    children = {}
    parent = str(previous.get("parent_uid") or "")
    try:
        data = await client.request_readonly("GET", "/v5/asset/total-members-assets")
        complete = int(data["stat"]) == 0
        for row in rows(data["list"]):
            uid = child_uid(row["uid"])
            if row.get("isM") is True:
                if parent and parent != uid:
                    return empty_family(previous)
                parent = uid
                continue
            if int(row["type"]) != 1:
                continue
            account = child(uid, "UID " + uid)
            if int(row["stat"]) == 0 and all(int(i["stat"]) == 0 for i in rows(row.get("items", []))):
                account.update(equity_usd=format(number(row["origb"]), "f"), balance_scope=["USD total"],
                               balance_status="current")
            children[uid] = account
        result["discovery_status"] = "current" if complete else "partial"
    except READ_ERRORS:
        if children:
            result["discovery_status"] = "partial"
    result["accounts"] = list(children.values())
    for account in children.values():
        try:
            await _coins(client, account)
        except READ_ERRORS:
            # A separately validated native total can survive lack of coin-level detail.
            pass
    if not children or not parent:
        if not children and result["discovery_status"] == "current":
            result["transfer_status"] = "not_applicable"
        return result
    high = int(now_s * 1000)
    low = history_start(previous, high, 90 * DAY)
    statuses, transfers = [], {}
    end = high
    while end >= low:
        start = max(low, end - 7 * DAY + 1)
        status = await _transfers(client, parent, children, start, end, transfers)
        statuses.append(status)
        if status != "current":
            break
        end = start - 1
    if result["discovery_status"] != "current":
        statuses.append("partial")
    finish_history(result, statuses, transfers, low, high)
    return result
