"""Binance USER_DATA reads for ordinary sub-accounts (master API key)."""
import hashlib

from opentradeledger.adapters import family_read as f

LIST = "/sapi/v1/sub-account/list"
SPOT = "/sapi/v4/sub-account/assets"
STATUS = "/sapi/v1/sub-account/status"
MARGIN = "/sapi/v1/sub-account/margin/account"
FUTURES = "/sapi/v2/sub-account/futures/account"
UNIVERSAL = "/sapi/v1/sub-account/universalTransfer"
SPOT_HISTORY = "/sapi/v1/sub-account/sub/transfer/history"
FUTURES_HISTORY = "/sapi/v1/sub-account/futures/internalTransfer"


async def _balances(get, account, email, flags, get_prices):
    complete = True
    try:
        account["balances"].extend(f.spot_balances(await get(SPOT, email=email)))
        account["balance_scope"].append("SPOT")
    except f.READ_ERRORS:
        complete = False
    if flags.get("isMarginEnabled") is True:
        try:
            raw = await get(MARGIN, email=email)
            if raw["email"] != email:
                raise ValueError("unexpected margin account")
            detail = [f.balance("CROSS_MARGIN", r["asset"], r["netAsset"], r.get("free"))
                      for r in f.rows(raw["marginUserAssetVoList"])]
            account["balances"].extend(detail)
            account["balance_scope"].append("CROSS_MARGIN")
        except f.READ_ERRORS:
            complete = False
    if flags.get("isFutureEnabled") is True:
        for kind, product, envelope in ((1, "USD_M", "futureAccountResp"), (2, "COIN_M", "deliveryAccountResp")):
            try:
                raw = await get(FUTURES, email=email, futuresType=kind)
                wallet = raw.get(envelope, raw)
                if wallet["email"] != email:
                    raise ValueError("unexpected futures account")
                detail = [f.balance(product, r["asset"], r["marginBalance"], r.get("availableBalance"))
                          for r in f.rows(wallet["assets"])]
                account["balances"].extend(detail)
                account["balance_scope"].append(product)
            except f.READ_ERRORS:
                complete = False
    complete &= all(isinstance(flags.get(k), bool) for k in ("isMarginEnabled", "isFutureEnabled"))
    if account["balance_scope"]:
        account["balance_status"] = "partial"
        if complete:
            try:
                value = await f.mark(account["balances"], get_prices)
                account.update(equity_usd=format(value, "f"), balance_status="current")
            except f.READ_ERRORS:
                pass


def _contact_id(email):
    return hashlib.sha256(f.text_id(email).encode()).hexdigest()


async def _history(get, names, all_emails, futures_emails, result, previous, now_ms):
    # Binance returns master-sent rows when both email filters are omitted.
    # Only this response can establish the master's email for the reverse search.
    # A digest allows later refreshes to recognize it without storing personal data.
    master_contact = (previous or {}).get("binance_master_contact_digest", "")
    low = f.history_start(previous, now_ms, 30 * f.DAY)
    statuses, candidates = [], []
    start = low
    while start <= now_ms:
        end = min(now_ms, start + 7 * f.DAY - 1)
        for path, limit in ((UNIVERSAL, 500), (SPOT_HISTORY, 200)):
            universal = path == UNIVERSAL
            for email in (None, *names):
                async def history(page):
                    params = {"page": page, "limit": limit, "startTime": start, "endTime": end}
                    if email is not None:
                        params["fromEmail"] = email
                    raw = await get(path, **params)
                    return (raw["result"], raw["totalCount"]) if universal else raw
                raw, status = await f.pages(history, lambda r: r["tranId"], limit)
                statuses.append(status)
                for row in raw:
                    try:
                        if not f.settled(row["status"]):
                            continue
                        src = f.text_id(row["fromEmail" if universal else "from"])
                        dst = f.text_id(row["toEmail" if universal else "to"])
                        if email is None:
                            digest = _contact_id(src)
                            if src in all_emails or (master_contact and master_contact != digest):
                                raise ValueError("unexpected source for default master query")
                            master_contact = digest
                            if dst not in names:
                                continue
                            uid, direction = names[dst], "to"
                        else:
                            if src != email:
                                raise ValueError("wrong transfer source")
                            if dst in all_emails:
                                continue
                            uid, direction = names[src], "from"
                        t = f.transfer(uid, direction, row["createTimeStamp" if universal else "time"], row["asset"],
                                       row["amount" if universal else "qty"], row["tranId"], start, end)
                        candidates.append((t, _contact_id(dst) if email else ""))
                    except f.READ_ERRORS:
                        statuses.append("partial")
        start = end + 1
    # The dedicated futures history is retained for one month. Both endpoints
    # of each transfer are explicit. Intra-user and sibling moves are excluded.
    futures_low = max(low, now_ms - 30 * f.DAY + 1)
    if futures_emails and futures_low > low:
        statuses.append("partial")
    for email in futures_emails:
        for kind in (1, 2):
            async def futures_page(page):
                raw = await get(FUTURES_HISTORY, email=email, futuresType=kind, startTime=futures_low,
                                endTime=now_ms, page=page, limit=500)
                if raw["success"] is not True or int(raw["futuresType"]) != kind:
                    raise ValueError("unexpected futures transfer history")
                return raw["transfers"]
            raw, status = await f.pages(futures_page, lambda r: r["tranId"], 500)
            statuses.append(status)
            for row in raw:
                try:
                    src, dst = f.text_id(row["from"]), f.text_id(row["to"])
                    if src == dst or (src in all_emails and dst in all_emails):
                        continue
                    if email == src:
                        other, direction = dst, "from"
                    elif email == dst:
                        other, direction = src, "to"
                    else:
                        raise ValueError("unexpected futures counterparty")
                    t = f.transfer(names[email], direction, row["time"], row["asset"], row["qty"],
                                   row["tranId"], futures_low, now_ms)
                    candidates.append((t, _contact_id(other)))
                except f.READ_ERRORS:
                    statuses.append("partial")

    receipts, unidentified = {}, set()
    for row, dest_digest in candidates:
        if dest_digest and master_contact != dest_digest:
            unidentified.add(row["record_id"])
            statuses.append("partial")
            continue
        rid = row["record_id"]
        if rid in receipts and receipts[rid] != row:
            statuses.append("partial")
            continue
        receipts[rid] = row
    result["unattributed_transfer_count"] = len(unidentified)
    if master_contact:
        result["binance_master_contact_digest"] = master_contact
    if result["discovery_status"] != "current":
        statuses.append("partial")
    f.finish_history(result, statuses, receipts, low, now_ms)


async def fetch_family(client, now_s, previous):
    result = f.empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result

    async def get(path, **params):
        return await client.raw_get(path, list(params.items()))

    async def listing(page):
        return (await get(LIST, page=page, limit=200))["subAccounts"]
    info, status = await f.pages(listing, lambda r: r["email"], 200)
    result["discovery_status"] = status
    if not info:
        if status == "current":
            result["transfer_status"] = "not_applicable"
        return result
    try:
        flags = {r["email"]: r for r in f.rows(await get(STATUS))}
    except f.READ_ERRORS:
        flags = {}
    names, all_emails = {}, set()
    get_prices = f.price_loader(lambda: client.raw_get("/api/v3/ticker/price", signed=False))
    for row in info:
        try:
            email = f.text_id(row["email"])
            all_emails.add(email)
            if row.get("isManagedSubAccount") is True or row.get("isAssetManagementSubAccount") is True:
                continue
            uid = f.child_uid(row["subUserId"])
            account = f.child(uid, f.safe_name(row.get("remark"), uid))
            result["accounts"].append(account)
            names[email] = uid
            await _balances(get, account, email, flags.get(email, {}), get_prices)
        except f.READ_ERRORS:
            result["discovery_status"] = "partial"
    if names:
        futures_emails = [email for email in names if flags.get(email, {}).get("isFutureEnabled") is not False]
        await _history(get, names, all_emails, futures_emails, result, previous, int(now_s * 1000))
    elif result["discovery_status"] == "current":
        result["transfer_status"] = "not_applicable"
    return result
