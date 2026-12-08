"""HTX parent spot ledger and derivative subaccount reports using signed query endpoints."""
from collections import defaultdict
from decimal import Decimal

from opentradeledger.adapters.family_read import child_uid, number
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS

_DAY = 86_400_000
_LINEAR = "/linear-swap-api/v1/swap_"
_COIN = "/swap-api/v1/swap_"
_FUTURES = "/api/v1/contract_"
# Query scope and the margin identifier required by the corresponding history endpoint.
_MARKETS = (
    ("linear_cross", _LINEAR, "cross_sub_account_info_list", "margin_account"),
    ("linear_isolated", _LINEAR, "sub_account_info_list", "margin_account"),
    ("coin_swap", _COIN, "sub_account_info_list", "contract_code"),
    ("coin_futures", _FUTURES, "sub_account_info_list", "symbol"),
)


async def _spot_rows(client, path, params):
    seen = set()
    while True:
        rows, cursor = await client.spot_get(path, params, with_next_id=True)
        if not isinstance(rows, list):
            raise ValueError("Invalid HTX page")
        for row in rows:
            yield row
        if cursor is None:
            return
        cursor = child_uid(cursor)
        if cursor in seen or not rows:
            raise ValueError("HTX spot cursor did not advance")
        seen.add(cursor)
        params = {**params, "fromId": cursor}


async def _swap_rows(client, path, params, field):
    page = 1
    while True:
        data = await client.swap_query(path, {**params, "page_index": page, "page_size": 50})
        rows, pages = data[field], int(data["total_page"])
        if not isinstance(rows, list) or pages < 0 or int(data["current_page"]) != page or (not rows and page < pages):
            raise ValueError("Invalid HTX derivative page")
        for row in rows:
            yield row
        if page >= pages:
            return
        page += 1


def _transfer(uid, direction, currency, value, timestamp, record_id):
    amount = abs(number(value))
    if not amount or not isinstance(currency, str) or not currency.strip() or int(timestamp) <= 0:
        raise ValueError("Incomplete HTX transfer")
    return {"uid": uid, "direction": direction, "currency": currency.upper(), "amount": str(amount),
            "time_ms": int(timestamp), "record_id": record_id, "status": "success"}


def _spot_transfer(row, master_id, owners):
    kind = row.get("transferType")
    if row.get("transactType") != "transfer" or kind not in {
        "master-transfer-in", "master-transfer-out", "sub-transfer-in", "sub-transfer-out"
    }:
        return None
    source, dest = str(row.get("transferer")), str(row.get("transferee"))
    if str(row["accountId"]) != master_id or source == dest or master_id not in {source, dest}:
        raise ValueError("Missing HTX family counterpart")
    outgoing = source == master_id
    uid = owners[dest if outgoing else source]
    if (number(row["transactAmt"]) < 0) != outgoing:
        raise ValueError("Conflicting HTX ledger direction")
    timestamp = int(row["transactTime"])
    # HTX sometimes emits transactId=0. Its database cursor is not a transaction ID.
    rec_id = "spot:" + child_uid(row["transactId"])
    return _transfer(uid, "to" if outgoing else "from", row["currency"], row["transactAmt"], timestamp, rec_id)


async def fetch_family(client, now_s, previous):
    result = {"discovery_status": "unavailable", "transfer_status": "unavailable", "accounts": [], "transfers": []}
    if previous.get("account_role") == "subaccount":
        result.update(discovery_status="not_applicable", transfer_status="not_applicable")
        return result
    accounts = {}
    try:
        async for row in _spot_rows(client, "/v2/sub-user/user-list", {}):
            uid = child_uid(row["uid"])
            if uid in accounts or uid == str(previous.get("parent_uid")):
                raise ValueError("Invalid HTX child UID")
            accounts[uid] = {"uid": uid, "name": row.get("userName") or uid, "balance_scope": [],
                             "balances": [], "balance_status": "unavailable", "equity_usd": None}
        result["discovery_status"] = "current"
    except Exception:
        if accounts:
            result["discovery_status"] = "partial"
    result["accounts"] = list(accounts.values())
    if not accounts:
        result["transfer_status"] = result["discovery_status"]
        return result
    totals = defaultdict(lambda: defaultdict(Decimal))
    owners = {}
    for uid, account in accounts.items():
        try:
            wallets = await client.spot_get(f"/v1/account/accounts/{uid}")
            if not isinstance(wallets, list):
                raise ValueError("Missing HTX sub balances")
            for wallet in wallets:
                wallet_id = child_uid(wallet["id"])
                if wallet_id in owners:
                    raise ValueError("Duplicate HTX account ID")
                owners[wallet_id] = uid
                for row in wallet["list"]:
                    currency, balance_type = row["currency"].upper(), row["type"]
                    if balance_type not in {"trade", "frozen", "loan", "interest", "lock", "bank"} or not currency:
                        raise ValueError("Unknown HTX balance type")
                    amt = number(row["balance"])
                    totals[uid][wallet["type"], currency] += -abs(amt) if balance_type in {"loan", "interest"} else amt
            account["balance_scope"].append("spot, margin, OTC and point accounts")
        except Exception:
            continue

    # Remember every reported margin scope, including zero-balance ones, for historical queries.
    markets = {(_LINEAR, "margin_account", "USDT")}
    margin_reports_complete = True
    for label, prefix, report, key in _MARKETS:
        seen_uids = set()
        try:
            async for record in _swap_rows(client, prefix + report, {}, "sub_list"):
                uid = child_uid(record["sub_uid"])
                if uid not in accounts or uid in seen_uids:
                    raise ValueError("Unknown or repeated HTX derivative subaccount")
                seen_uids.add(uid)
                margin_ids = set()
                for row in record["account_info_list"]:
                    margin = row[key]
                    currency = str(row.get("margin_asset") or row.get("symbol") or "").upper()
                    if not currency or not margin or (margin, currency) in margin_ids:
                        raise ValueError("Unknown or repeated HTX derivative margin asset")
                    margin_ids.add((margin, currency))
                    totals[uid][label, currency] += number(row["margin_balance"])
                    markets.add((prefix, key, margin))
            for account in accounts.values():
                account["balance_scope"].append(label)
        except Exception:
            margin_reports_complete = False

    prices = {}
    if any(qty and asset not in USD_CASH_ASSETS for values in totals.values() for (_, asset), qty in values.items()):
        try:
            prices = await client.get_spot_tickers()
        except Exception:
            pass
    for uid, account in accounts.items():
        wallet_values = defaultdict(Decimal)
        unpriced_wallets = set()
        for (wallet_type, asset), qty in totals[uid].items():
            if not qty:
                continue
            account["balances"].append({"account_type": wallet_type, "currency": asset, "amount": str(qty)})
            if wallet_type == "point" and asset in {"HBPOINT", "POINT"}:
                continue  # Fee credits are shown as units, consistent with the direct HTX account ledger.
            price = Decimal(1) if asset in USD_CASH_ASSETS else number(prices.get(asset) or 0)
            if price <= 0:
                unpriced_wallets.add(wallet_type)
            wallet_values[wallet_type] += qty * price
        for wallet_type in unpriced_wallets & {"spot", "otc", "margin", "super-margin"}:
            try:
                reported = await client.spot_get("/v2/account/asset-valuation", {
                    "subUid": uid, "accountType": wallet_type, "valuationCurrency": "USD"})
                wallet_values[wallet_type] = number(reported["balance"])
                unpriced_wallets.remove(wallet_type)
            except Exception:
                continue
        if not unpriced_wallets and len(account["balance_scope"]) == 1 + len(_MARKETS):
            account.update(balance_status="current", equity_usd=str(sum(wallet_values.values(), Decimal(0))))
        elif account["balance_scope"] or account["balances"]:
            account["balance_status"] = "partial"

    end = int(now_s * 1000)
    # The spot ledger retains 180 days in 10-day windows. Derivatives retain 90 days.
    range_start = max(0, int(previous.get("last_family_transfer_read_ms") or previous.get("transfers_through_ms") or 0) - _DAY)
    start = max(end - 180 * _DAY + 1000, range_start, 0)
    transfers = {}
    incomplete = result["discovery_status"] != "current" or not margin_reports_complete
    read_any = False
    try:
        parent_accounts = await client.spot_get("/v1/account/accounts")
        if not isinstance(parent_accounts, list):
            raise ValueError("Invalid HTX parent accounts")
        for wallet in parent_accounts:
            master_id = child_uid(wallet["id"])
            # HTX uses the spot and point account for transfers to sub users.
            if wallet["type"] not in {"spot", "point"}:
                continue
            lo = start
            while lo <= end:
                hi = min(end, lo + 10 * _DAY - 1)
                params = {"accountId": master_id, "transactTypes": "transfer", "startTime": lo, "endTime": hi,
                          "sort": "asc", "limit": 500}
                async for row in _spot_rows(client, "/v2/account/ledger", params):
                    try:
                        rec = _spot_transfer(row, master_id, owners)
                        if rec:
                            transfers[rec["record_id"]] = rec
                    except (KeyError, ValueError, ArithmeticError):
                        incomplete = True
                read_any = True
                lo = hi + 1
    except Exception:
        incomplete = True

    days = max(1, min(90, (end - range_start + _DAY - 1) // _DAY))
    for prefix, key, margin in sorted(markets):
        try:
            async for row in _swap_rows(client, prefix + "master_sub_transfer_record", {key: margin, "create_date": days},
                                        "transfer_record"):
                uid = child_uid(row["sub_uid"])
                if uid not in accounts:
                    incomplete = True
                    continue
                direction = {34: "to", 35: "from"}[int(row["transfer_type"])]
                rec = _transfer(uid, direction, row.get("asset") or row.get("symbol"), row["amount"], row["ts"],
                                prefix + child_uid(row["id"]))
                transfers[rec["record_id"]] = rec
            read_any = True
        except Exception:
            incomplete = True
    result["transfers"] = list(transfers.values())
    # Contract history requires a specific margin instrument; inactive/delisted instruments
    # cannot be exhaustively discovered from the currency list of current subaccounts.
    result["transfer_scope"] = "180-day spot ledger; 90-day records for reported derivative margin accounts"
    if read_any or transfers:
        result["transfer_status"] = "partial"
        if not incomplete:
            result["last_family_transfer_read_ms"] = end
    return result
