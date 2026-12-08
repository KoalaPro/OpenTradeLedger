"""Public Hyperliquid address relationships and asset reads, using only /info."""
from decimal import Decimal

from opentradeledger.adapters.family_read import number
from opentradeledger.adapters.hyperliquid.client import build_hyperliquid_spot_prices, resolve_hyperliquid_spot_price
from opentradeledger.core.account_partition import normalize_evm_address
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS


async def _child_assets(client, row, child, prices):
    uid = child["uid"]
    balances = child["balances"]
    equity = Decimal(0)
    complete = True
    valued = False

    try:
        mode = await client.request_info({"type": "userAbstraction", "user": uid})
        if mode not in {"default", "disabled", "dexAbstraction", "unifiedAccount", "portfolioMargin"}:
            raise ValueError("Unknown account abstraction mode")
    except Exception:
        mode = None
        complete = False
    try:
        state = row.get("spotState") or await client.request_info({"type": "spotClearinghouseState", "user": uid})
        if not isinstance(state["balances"], list):
            raise ValueError("Malformed spot balances")
        spot_value = Decimal(0)
        for coin in state["balances"]:
            amount = number(coin["total"])
            if not amount:
                continue
            currency = coin["coin"].upper()
            if not currency:
                raise ValueError("Missing spot currency")
            balances.append({"account_type": "spot", "currency": currency, "amount": str(amount)})
            if currency in USD_CASH_ASSETS:
                spot_value += amount
                continue
            if not prices:
                mids = await client.get_raw_all_mids()
                meta = await client.get_spot_meta()
                by_token, by_coin, has_meta, _ = build_hyperliquid_spot_prices(mids, meta, [])
                prices.update(spot_tickers=by_coin, spot_token_prices=by_token, has_spot_meta=has_meta)
            price = resolve_hyperliquid_spot_price(coin, prices)
            if price:
                spot_value += amount * number(price)
            else:
                complete = False
        equity += spot_value
        valued = True
    except Exception:
        complete = False
    if mode in {"default", "disabled", "dexAbstraction"}:
        try:
            ch = row.get("clearinghouseState") or await client.request_info({"type": "clearinghouseState", "user": uid})
            perp = number(ch["marginSummary"]["accountValue"])
            if perp:
                balances.append({"account_type": "perp", "currency": "USDC", "amount": str(perp)})
            equity += perp
            valued = True
        except Exception:
            complete = False
    try:
        vaults = await client.request_info({"type": "userVaultEquities", "user": uid})
        if not isinstance(vaults, list):
            raise ValueError("Malformed vault equities")
        vault = sum((number(item["equity"]) for item in vaults), Decimal(0))
        if vault:
            balances.append({"account_type": "vault", "currency": "USDC", "amount": str(vault)})
        equity += vault
        valued = True
    except Exception:
        complete = False
    child["equity_usd"] = str(equity) if complete else None
    child["balance_status"] = "current" if complete else ("partial" if valued or balances else "unavailable")


async def fetch_family(client, now_s, previous):
    address = client.wallet_address
    result = {"discovery_status": "unavailable", "transfer_status": "unavailable", "accounts": [], "transfers": []}
    try:
        role = await client.request_info({"type": "userRole", "user": address})
        if role["role"] == "subAccount":
            parent = normalize_evm_address((role.get("data") or {}).get("master") or "")
            if parent:
                result.update(account_role="subaccount", parent_uid=parent, discovery_status="not_applicable",
                              transfer_status="not_applicable")
            return result
        if role["role"] != "user":
            if role["role"] in {"vault", "agent", "missing"}:
                result.update(discovery_status="not_applicable", transfer_status="not_applicable")
            return result
        rows = await client.request_info({"type": "subAccounts", "user": address})
        # The public API uses null for a user who has never opened subaccounts.
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            return result
    except Exception:
        return result
    prices = {}
    children = set()
    result.update(discovery_status="current", account_role="master", parent_uid=address)
    for row in rows:
        if not isinstance(row, dict):
            result["discovery_status"] = "partial"
            continue
        uid = normalize_evm_address(str(row.get("subAccountUser") or ""))
        parent = normalize_evm_address(str(row.get("master") or ""))
        if not uid or parent != address or uid == address or uid in children:
            result["discovery_status"] = "partial"
            continue
        children.add(uid)
        child = {"uid": uid, "name": row.get("name") or uid, "balances": [],
                 "balance_scope": "spot, default perpetual market, vault equities"}
        result["accounts"].append(child)
        await _child_assets(client, row, child, prices)
    if not children and result["discovery_status"] == "current":
        result["transfer_status"] = "current"
        return result
    start = max(0, int(previous.get("transfers_through_ms") or 0) - 86_400_000)
    warnings = []
    try:
        rows = await client.get_ledger_updates(since_ms=start, warnings_out=warnings)
        for row in rows:
            delta = row["delta"]
            kind = delta["type"]
            if kind not in {"subAccountTransfer", "internalTransfer", "spotTransfer"}:
                continue
            source, dest = (normalize_evm_address(str(delta.get(key) or "")) for key in ("user", "destination"))
            if address not in {source, dest} or dest == source:
                continue
            uid = source if dest == address else dest
            if uid not in children:
                if kind == "subAccountTransfer":
                    warnings.append("Unknown subaccount in transfer history")
                continue
            if kind == "spotTransfer":
                currency = delta["token"].split(":", 1)[0].upper()
                amount = number(delta["amount"])
            else:
                currency = "USDC"
                amount = number(delta["usdc"])
            timestamp = int(row["time"])
            if amount <= 0 or timestamp <= 0 or not row.get("hash") or not currency:
                warnings.append("Incomplete transfer evidence")
                continue
            result["transfers"].append({"uid": uid, "direction": "from" if dest == address else "to",
                                       "amount": str(amount), "currency": currency, "time_ms": timestamp,
                                       "record_id": row["hash"], "status": "success"})
        if not warnings and result["discovery_status"] == "current":
            result.update(transfer_status="current", transfers_from_ms=start, transfers_through_ms=int(now_s * 1000))
        else:
            result["transfer_status"] = "partial"
    except Exception:
        if result["transfers"]:
            result["transfer_status"] = "partial"
    return result
