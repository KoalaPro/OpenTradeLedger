"""MEXC ordinary sub-account inventory, Spot wallet and Universal Transfer receipts."""
from itertools import product

from opentradeledger.adapters import family_read as f

LIST = "/api/v3/sub-account/list"
ASSETS = "/api/v3/sub-account/asset"
TRANSFERS = "/api/v3/capital/sub-account/universalTransfer"


def _transfer_page(payload):
    # The official example shows a single transaction. List and paged forms
    # also occur on the Spot v3 API. An exchange error must never mean empty.
    if isinstance(payload, dict):
        if "tranId" in payload:
            return [payload]
        batch = f.rows(payload["rows"])
        return (batch, payload["total"]) if "total" in payload else batch
    raw = f.rows(payload)
    if len(raw) == 1 and "rows" in raw[0]:
        return _transfer_page(raw[0])
    return raw


async def fetch_family(client, now_s, previous):
    result = f.empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result

    async def get(path, **params):
        return await client.spot_request("GET", path, list(params.items()))

    async def listing(page):
        return (await get(LIST, page=page, limit=200))["subAccounts"]

    info, status = await f.pages(listing, lambda r: r["uid"], 200)
    result["discovery_status"] = status
    get_prices = f.price_loader(lambda: client.spot_request("GET", "/api/v3/ticker/price", signed=False))
    names = {}
    for row in info:
        try:
            uid, name = f.child_uid(row["uid"]), f.text_id(row["subAccount"])
            account = f.child(uid, f.safe_name(name, uid))
            names[name] = uid
            result["accounts"].append(account)
        except f.READ_ERRORS:
            result["discovery_status"] = "partial"
            continue
        try:
            balances = f.spot_balances(await get(ASSETS, subAccount=name, accountType="SPOT"))
            account.update(balances=balances, balance_scope=["SPOT"], balance_status="partial")
            value = await f.mark(balances, get_prices)
            account.update(equity_usd=format(value, "f"), balance_status="current")
        except f.READ_ERRORS:
            pass
    if not names:
        if result["discovery_status"] == "current":
            result["transfer_status"] = "not_applicable"
        return result

    now_ms = int(now_s * 1000)
    low = f.history_start(previous, now_ms, 90 * f.DAY)
    receipts, statuses = {}, []
    for (name, uid), direction, source, dest in product(names.items(), ("to", "from"), ("SPOT", "FUTURES"), ("SPOT", "FUTURES")):
        account_field = "toAccount" if direction == "to" else "fromAccount"
        opposite = "fromAccount" if direction == "to" else "toAccount"
        # Per MEXC, omitting the opposite account requests the master account.
        query = {account_field: name, "fromAccountType": source, "toAccountType": dest,
                 "startTime": low, "endTime": now_ms, "limit": 500}

        async def history(page):
            return _transfer_page(await get(TRANSFERS, page=page, **query))
        batch, status = await f.pages(history, lambda r: r["tranId"], 500)
        statuses.append(status)
        for row in batch:
            try:
                if not f.settled(row["status"]):
                    continue
                if row.get(account_field) != name or f.text_id(row[opposite]) in names:
                    raise ValueError("transfer counterparty does not match query")
                for field, expected in (("fromAccountType", source), ("toAccountType", dest)):
                    if str(row[field]).upper().removesuffix("S") != expected.removesuffix("S"):
                        raise ValueError("transfer wallet does not match query")
                t = f.transfer(uid, direction, row["timestamp"], row["asset"], row["amount"], row["tranId"], low, now_ms)
                receipts[t["record_id"]] = t
            except f.READ_ERRORS:
                statuses.append("partial")
    if result["discovery_status"] != "current":
        statuses.append("partial")
    f.finish_history(result, statuses, receipts, low, now_ms)
    return result
