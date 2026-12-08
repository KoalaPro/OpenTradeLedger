"""KuCoin General-permission reads for ordinary sub-accounts and master spot/margin ledger."""
import json

from opentradeledger.adapters.family_read import (
    DAY, READ_ERRORS, balance, child, child_uid, empty_family, history_start, number, rows,
    safe_name, text_id, transfer, valuation,
)

LIST = "/api/ua/v2/user/sub-account-list"
BALANCES = "/api/ua/v2/sub-account/balance"
LEDGER = "/api/v1/accounts/ledgers"


async def _numbered(client, path, params):
    page = 1
    while True:
        response = await client.request_readonly("GET", path, {**params, "currentPage": page, "pageSize": 50})
        batch = rows(response["items"])
        last = int(response["totalPage"])
        if int(response["currentPage"]) != page or last < 0 or (not batch and last >= page + 1):
            raise ValueError("inconsistent KuCoin pagination")
        yield batch
        if page >= last:
            return
        page += 1


async def _discover(client, path, accounts):
    async for page in _numbered(client, path, {}):
        for item in page:
            # 0 is a normal sub-account. Robot/custody accounts are not ordinary members.
            if int(item["type"]) != 0:
                continue
            uid = child_uid(item["uid"])
            account = child(uid, safe_name(item.get("subName"), uid))
            if item.get("userId"):
                account["aliases"] = [text_id(item["userId"])]
            accounts[uid] = account


def _amount(kind, asset):
    if asset.get("equity") is not None:
        return number(asset["equity"])
    if kind in ("SPOT", "FUNDING"):
        return number(asset["balance"])
    if kind in ("ISOLATED", "CROSS"):
        # liability is total debt. Principal and interest are provided separately on some accounts.
        debt = asset.get("liability")
        if debt is None:
            principal, interest = asset.get("liabilityPrincipal"), asset.get("liabilityInterest")
            debt = number(principal or 0) + number(interest or 0)
        return number(asset["balance"]) - number(debt)
    raise ValueError("missing futures/unified equity")


async def _assets(client, account, prices):
    data = await client.request_readonly("GET", BALANCES, {"uid": account["uid"], "pageSize": 50, "lastId": 0})
    users = rows(data["userList"])
    if len(users) != 1 or child_uid(users[0]["uid"]) != account["uid"]:
        raise ValueError("unverified balance owner")
    values, scopes, incomplete = {}, set(), False
    for product in rows(users[0]["accounts"]):
        try:
            kind = text_id(product["accountType"])
            scope = kind + "/" + str(product["subAccountType"]) if product.get("subAccountType") else kind
            for asset in rows(product["currencies"]):
                entry = balance(scope, asset["currency"], _amount(kind, asset))
                key = (scope, entry["currency"])
                if key in values and entry != values[key]:
                    raise ValueError("contradictory duplicate coin")
                values[key] = entry
            scopes.add(scope)
        except READ_ERRORS:
            incomplete = True
    account.update(balances=list(values.values()), balance_scope=sorted(scopes), balance_status="partial")
    if incomplete:
        return
    try:
        total = valuation(account["balances"], prices)
    except KeyError:
        prices.update(await client.get_spot_tickers())
        total = valuation(account["balances"], prices)
    account.update(equity_usd=format(total, "f"), balance_status="current")


async def _ledger(client, accounts, parent, low, high, result):
    known = {alias: uid for uid, a in accounts.items() for alias in (uid, *a.get("aliases", []))}
    unidentified, transfers, read_page = set(), {}, False
    end = high
    try:
        while end >= low:
            start = max(low, end - DAY + 1)
            async for page in _numbered(client, LEDGER, {"bizType": "SUB_TRANSFER", "startAt": start, "endAt": end}):
                read_page = True
                for row in page:
                    if text_id(row["bizType"]).upper().replace(" ", "_") not in ("SUB_TRANSFER", "SUB_ACCOUNT_TRANSFER"):
                        raise ValueError("unexpected KuCoin ledger business type")
                    rid = text_id(row["id"])
                    when = int(row["createdAt"])
                    if not start <= when <= end:
                        raise ValueError("KuCoin ledger outside query window")
                    direction = {"in": "from", "out": "to"}[text_id(row["direction"]).lower()]
                    # The documented SUB_TRANSFER example has empty context; keep it unattributed.
                    context = row.get("context") or {}
                    if isinstance(context, str):
                        try:
                            context = json.loads(context)
                        except ValueError:
                            context = {}
                    context = context if isinstance(context, dict) else {}
                    source = str(context.get("fromUserId") or "")
                    target = str(context.get("toUserId") or "")
                    counterpart, master = (source, target) if direction == "from" else (target, source)
                    uid = known.get(counterpart)
                    if not uid or not parent or master != parent:
                        unidentified.add(rid)
                        continue
                    transfers[rid] = transfer(uid, direction, when, row["currency"], row["amount"], rid, start, end)
            end = start - 1
    except READ_ERRORS:
        pass
    result["transfers"] = list(transfers.values())
    result["unattributed_transfer_count"] = len(unidentified)
    if read_page:
        # This endpoint covers spot/margin ledgers and may omit the counterparty UID.
        result["transfer_status"] = "partial"


async def fetch_family(client, now_s, previous):
    previous = previous or {}
    result = empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result
    accounts = {}
    for path in (LIST, "/api/v2/sub/user"):
        try:
            await _discover(client, path, accounts)
            result["discovery_status"] = "current"
            break
        except READ_ERRORS:
            if accounts:
                result["discovery_status"] = "partial"
                break
    result["accounts"] = list(accounts.values())
    prices = {}
    for account in accounts.values():
        try:
            await _assets(client, account, prices)
        except READ_ERRORS:
            continue
    if accounts:
        high = int(now_s * 1000)
        low = history_start(previous, high, 7 * DAY)
        await _ledger(client, accounts, str(previous.get("parent_uid") or ""), low, high, result)
    elif result["discovery_status"] == "current":
        result["transfer_status"] = "not_applicable"
    return result
