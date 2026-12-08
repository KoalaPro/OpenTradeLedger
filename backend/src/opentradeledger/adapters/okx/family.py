"""OKX ordinary sub-accounts, trading/funding balance and master transfer bills."""
from opentradeledger.adapters import family_read as f

LIST = "/api/v5/users/subaccount/list"
TRADING = "/api/v5/account/subaccount/balances"
FUNDING = "/api/v5/asset/subaccount/balances"
BILLS = "/api/v5/asset/subaccount/bills"
LIMIT = 100
FIRST_BILLS_MS = 1_664_323_200_000  # 2022-09-28 UTC, OKX history inception


async def _balances(client, account, sub_name, get_prices):
    params = {"subAcct": sub_name}
    trading_total = funding_total = None
    try:
        raw = f.rows(await client.request_readonly("GET", TRADING, params))
        if len(raw) != 1:
            raise ValueError("expected one trading account")
        detail = [f.balance("TRADING", r["ccy"], r["eq"], r.get("availBal")) for r in f.rows(raw[0]["details"])]
        trading_total = f.number(raw[0]["totalEq"])
        account["balances"].extend(detail)
        account["balance_scope"].append("TRADING")
    except f.READ_ERRORS:
        pass
    try:
        raw = f.rows(await client.request_readonly("GET", FUNDING, params))
        detail = [f.balance("FUNDING", r["ccy"], r["bal"], r.get("availBal")) for r in raw]
        account["balances"].extend(detail)
        account["balance_scope"].append("FUNDING")
        funding_total = await f.mark(detail, get_prices)
    except f.READ_ERRORS:
        pass
    if trading_total is not None and funding_total is not None:
        account.update(balance_status="current", equity_usd=format(trading_total + funding_total, "f"))
    elif account["balance_scope"]:
        account["balance_status"] = "partial"


async def fetch_family(client, now_s, previous):
    result = f.empty_family(previous)
    if result["discovery_status"] == "not_applicable":
        return result
    async def listing(cursor):
        return await client.request_readonly("GET", LIST, {"limit": LIMIT, "after": cursor} if cursor else {"limit": LIMIT})
    raw, status = await f.pages(listing, lambda row: row["uid"], LIMIT, timestamp_cursor=True)
    result["discovery_status"] = status
    names = {}
    prices = None

    async def get_prices():
        nonlocal prices
        if prices is None:
            prices = await client.get_spot_tickers()
        return prices

    for row in raw:
        try:
            kind = f.text_id(row["type"])
            if kind != "1":
                continue
            name = f.text_id(row["subAcct"])
            uid = f.child_uid(row["uid"])
            account = f.child(uid, f.safe_name(name, uid))
            names[name] = uid
            result["accounts"].append(account)
            await _balances(client, account, name, get_prices)
        except f.READ_ERRORS:
            result["discovery_status"] = "partial"
    if not names:
        if result["discovery_status"] == "current":
            result["transfer_status"] = "not_applicable"
        return result

    now_ms = int(now_s * 1000)
    low = max(FIRST_BILLS_MS, f.history_start(previous, now_ms, now_ms))
    async def bills(cursor):
        params = {"limit": LIMIT, "before": low - 1, "after": cursor or now_ms + 1}
        return await client.request_readonly("GET", BILLS, params)
    raw, status = await f.pages(bills, lambda row: row["billId"], LIMIT, timestamp_cursor=True)
    transfers, unidentified = {}, set()
    statuses = [status]
    if result["discovery_status"] != "current":
        statuses.append("partial")
    for row in raw:
        try:
            name = f.text_id(row["subAcct"])
            if name not in names:
                # A former child or another account type cannot be joined by display name.
                unidentified.add(row["billId"])
                statuses.append("partial")
                continue
            t = f.transfer(names[name], {"0": "to", "1": "from"}[str(row["type"])], row["ts"],
                           row["ccy"], row["amt"], row["billId"], low, now_ms)
            transfers[t["record_id"]] = t
        except f.READ_ERRORS:
            statuses.append("partial")
    result["unattributed_transfer_count"] = len(unidentified)
    f.finish_history(result, statuses, transfers, low, now_ms)
    return result


def _receipt_id(kind, row):
    """The recipient's fromWdId explicitly references the sender's withdrawal ID."""
    if not isinstance(row, dict) or str(row.get("state")) != "2":
        return None
    if kind == "withdrawals":
        # OKX returns an empty txId on internal withdrawals. Type 3 is internal.
        if row.get("txId") != "" or str(row.get("type", "3")) != "3":
            return None
    try:
        amount = f.number(row["amt"])
        if amount <= 0:
            return None
        return (f.text_id(row["fromWdId" if kind == "deposits" else "wdId"]),
                f.text_id(row["ccy"]).upper(), amount)
    except f.READ_ERRORS:
        return None


def attach_peer_receipts(scoped_store, peer_scopes):
    # A same-currency/amount coincidence is never sufficient. Match only IDs
    # explicitly referenced by a successful deposit in the other credential.
    matches = {"deposits": set(), "withdrawals": set()}
    for peer in peer_scopes:
        snap = peer.get_kv("snapshot") or {}
        for kind, other in (("deposits", "withdrawals"), ("withdrawals", "deposits")):
            for row in snap.get(other, []):
                key = _receipt_id(other, row)
                if key is not None:
                    matches[kind].add(key)
    scoped_store.okx_peer_receipts = matches


def family_cashflow(kind, row, peers, peer_receipts):
    if kind == "withdrawals" and str(row.get("state")) == "2" and str(row.get("toAddrType")) == "2":
        if str(row.get("to") or "").strip() in peers and not row.get("txId") and str(row.get("type", "3")) == "3":
            return True
    return _receipt_id(kind, row) in peer_receipts.get(kind, ())
