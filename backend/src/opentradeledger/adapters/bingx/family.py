"""BingX master-key read-only subaccount reports. Overview values already include funding."""
from decimal import Decimal

from opentradeledger.adapters.family_read import child_uid, number, rows as checked_rows, settled, text_id


async def _pages(client, path, field, page_key, size_key, size, params=None):
    seen = set()
    received = 0
    page = 1
    while True:
        data = await client.request_readonly("GET", path, {**(params or {}), page_key: page, size_key: size})
        rows = data.get(field)
        if field == "result" and rows is None:
            rows = data.get("subAccountList")
        rows = checked_rows(rows)
        ids = [str(row.get("tranId") or row.get("subUid") or row.get("uid") or "") for row in rows]
        if any(not uid or uid in seen for uid in ids) or len(set(ids)) != len(ids):
            raise ValueError("BingX report page has invalid or repeated IDs")
        seen.update(ids)
        received += len(rows)
        yield rows
        if "total" in data:
            total = int(data["total"])
            if received > total or (received < total and not rows):
                raise ValueError("BingX report disagrees with its total")
            if received == total:
                return
        elif len(rows) < size:
            return
        page += 1


async def fetch_family(client, now_s, previous):
    result = {"discovery_status": "unavailable", "transfer_status": "unavailable", "accounts": [], "transfers": []}
    if previous.get("account_role") == "subaccount":
        result.update(discovery_status="not_applicable", transfer_status="not_applicable")
        return result
    accounts = {}
    try:
        async for rows in _pages(client, "/openApi/subAccount/v1/list", "result", "page", "limit", 1000):
            for row in rows:
                uid = child_uid(row.get("subUid") or row["uid"])
                if uid == str(previous.get("parent_uid")):
                    raise ValueError("Invalid BingX child UID")
                accounts[uid] = {"uid": uid, "name": row.get("note") or row.get("subAccountString") or uid,
                                 "balances": [], "balance_status": "unavailable", "equity_usd": None,
                                 "balance_scope": "all wallets (USDT equivalent); funding wallet asset quantities"}
        result["discovery_status"] = "current"
    except Exception:
        if accounts:
            result["discovery_status"] = "partial"
    result["accounts"] = list(accounts.values())
    if not accounts:
        result["transfer_status"] = result["discovery_status"]
        return result

    # The all-wallet USDT overview is independent of native funding asset detail.
    try:
        async for rows in _pages(client, "/openApi/subAccount/v1/allAccountBalance", "result",
                                 "pageIndex", "pageSize", 10):
            for row in rows:
                uid = str(row["subUid"])
                if uid not in accounts or not isinstance(row.get("accountBalances"), list):
                    continue
                wallets = {}
                for item in row["accountBalances"]:
                    kind = item["accountType"]
                    if not kind or kind in wallets:
                        raise ValueError("Duplicate BingX wallet")
                    wallets[kind] = number(item["usdtBalance"])
                accounts[uid]["equity_usd"] = str(sum(wallets.values(), Decimal(0)))
                accounts[uid]["balance_status"] = "partial"
    except Exception:
        pass

    start = max(0, int(previous.get("last_family_transfer_read_ms") or previous.get("transfers_through_ms") or 0) - 86_400_000)
    end = int(now_s * 1000)
    parent = str(previous.get("parent_uid") or "")
    if not parent:
        try:
            parent = await client.get_uid()
        except Exception:
            pass
    fetched = 0
    any_history = False
    for uid, account in accounts.items():
        try:
            data = await client.request_readonly("GET", "/openApi/subAccount/v1/assets", {"subUid": uid})
            if not isinstance(data.get("balances"), list):
                raise ValueError("Missing BingX funding asset detail")
            balances = []
            for row in data["balances"]:
                currency = text_id(row["asset"]).upper()
                amount = number(row["free"]) + number(row["locked"])
                if amount:
                    balances.append({"account_type": "funding", "currency": currency, "amount": str(amount)})
            account.update(balances=balances, balance_status="current" if account["equity_usd"] is not None else "partial")
        except Exception:
            pass
        if not parent:
            continue
        try:
            params = {"uid": uid, "endTime": end}
            if start:
                params["startTime"] = start
            async for rows in _pages(client, "/openApi/account/transfer/v1/subAccount/asset/transferHistory",
                                     "rows", "pageId", "pagingSize", 100, params):
                for row in rows:
                    if not settled(row["status"]):
                        continue
                    source, dest = str(row["fromUid"]), str(row["toUid"])
                    if {source, dest} != {parent, uid}:
                        continue
                    amount, timestamp, currency = number(row["amount"]), int(row["timestamp"]), row["asset"]
                    if amount <= 0 or timestamp <= 0 or not currency:
                        raise ValueError("Malformed BingX transfer")
                    result["transfers"].append({"uid": uid, "time_ms": timestamp, "currency": currency.upper(),
                                                "amount": str(amount), "direction": "to" if dest == uid else "from",
                                                "record_id": str(row["tranId"]), "status": "success"})
                any_history = True
            fetched += 1
        except Exception:
            continue
    if fetched == len(accounts) and result["discovery_status"] == "current":
        result["transfer_status"] = "current"
        if start:
            result.update(transfers_from_ms=start, transfers_through_ms=end)
        # BingX does not specify the start of the default history window.
        result["last_family_transfer_read_ms"] = end
    elif fetched or any_history or result["transfers"]:
        result["transfer_status"] = "partial"
    return result
