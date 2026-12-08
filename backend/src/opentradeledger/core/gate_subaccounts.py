"""Public, UID-masked Gate family snapshots and one-source-per-UID equity."""

from collections import defaultdict

from opentradeledger.adapters.transfer_valuation import PRICE_KEY, transfer_usd
from opentradeledger.core.account_partition import mask_uid
from opentradeledger.core.venue_primitives import dec, f2


def gate_family_capital_flows(store, targets, credentials):
    """Route verified master transfer receipts to each participating account partition."""
    accounts = {}
    contexts = {}
    for adapter, account_id in targets:
        if adapter.meta.venue_id != "gate":
            continue
        scope = store.venue_scope(account_id)
        cred = credentials.get(account_id)
        uid = str(
            (cred.remote_uid if cred else "")
            or adapter.extract_cached_account_uid(store.for_account(account_id, "gate"))
            or ""
        )
        role = (cred.account_role if cred else "") or scope.get_kv("account_role")
        contexts[account_id] = {
            "receipts": [],
            "windows": [],
            "is_child": role == "subaccount",
        }
        if uid:
            accounts[uid] = account_id

    for parent_uid, parent_id in accounts.items():
        scope = store.venue_scope(parent_id)
        meta = scope.get_kv("gate_subaccounts", {}) or {}
        prices = scope.get_kv(PRICE_KEY, {}) or {}
        low, high = meta.get("transfers_from_ms"), meta.get("transfers_through_ms")
        if high and meta.get("transfer_retry_from_sec") is not None:
            high = min(high, meta["transfer_retry_from_sec"] * 1000 - 1)
        participants = set()
        for row in scope.load_records("gate_subaccount_transfers"):
            child_uid = str(row.get("uid") or "")
            if not child_uid or child_uid == parent_uid:
                continue
            if (
                row.get("direction") not in ("to", "from")
                or str(row.get("status") or "success").lower() != "success"
            ):
                continue
            amount = dec(row.get("amount"))
            if amount <= 0:
                continue
            child_change = amount if row["direction"] == "to" else -amount
            for account_id, change in (
                (parent_id, -child_change),
                (accounts.get(child_uid), child_change),
            ):
                if account_id is None:
                    continue
                participants.add(account_id)
                if account_id != parent_id:
                    contexts[account_id]["is_child"] = True
                currency, time_ms = row["currency"], row["time_ms"]
                contexts[account_id]["receipts"].append(
                    {
                        "currency": currency,
                        "time_ms": time_ms,
                        "change": change,
                        "value": transfer_usd(currency, change, time_ms, prices),
                    }
                )
        if low and high and low <= high:
            for account_id in participants:
                contexts[account_id]["windows"].append((low, high + 999))
    return contexts


def _status(value):
    return (
        "ok"
        if value == "current"
        else value
        if value in {"partial", "stale"}
        else "unavailable"
    )


def gate_family_view(scope, connected):
    meta = scope.get_kv("gate_subaccounts", {}) or {}
    if not meta or meta.get("discovery_status") == "not_applicable":
        return None
    by_child = defaultdict(list)
    for row in scope.load_records("gate_subaccount_transfers", desc=True):
        if str(row.get("status") or "success").lower() != "success":
            continue
        by_child[row["uid"]].append(
            {
                key: row[key]
                for key in ("record_id", "time_ms", "currency", "amount", "direction")
            }
        )
    discovery = _status(meta.get("discovery_status"))
    transfers = _status(meta.get("transfer_status"))
    children = []
    for child in meta.get("accounts", []):
        uid = child["uid"]
        children.append(
            {
                "name": child.get("name", ""),
                "masked_uid": mask_uid(uid),
                "connected": uid in connected,
                "discovered": child.get("discovered", True),
                "balances_status": _status(child.get("balance_status")),
                "balance_asof_ms": child.get("balance_asof_ms"),
                "balances": child.get("balances", []),
                "equity_usd": child.get("equity_usd"),
                "transfers_status": transfers,
                "transfers": by_child[uid],
            }
        )
    partial = transfers != "ok" or any(
        c["discovered"] and c["balances_status"] != "ok" for c in children
    )
    return {
        "status": "partial" if discovery == "ok" and partial else discovery,
        "discovery_status": discovery,
        "transfers_status": transfers,
        "updated_at_ms": meta.get("discovery_asof_ms"),
        "transfers_from_ms": meta.get("transfers_from_ms"),
        "accounts": children,
    }


def consolidate_gate_equity(store, raw_bundles, credentials):
    direct = set()
    observed = {}
    for adapter, acct_id, bundle in raw_bundles:
        if adapter.meta.venue_id != "gate":
            continue
        scope = store.venue_scope(acct_id)
        cred = credentials.get(acct_id)
        uid = str(
            (cred.remote_uid if cred else "")
            or scope.get_kv("account_uid")
            or adapter.extract_cached_account_uid(store.for_account(acct_id, "gate"))
            or ""
        )
        if uid:
            direct.add(uid)
        if not cred:
            continue
        meta = scope.get_kv("gate_subaccounts", {}) or {}
        if meta.get("discovery_status") != "current":
            continue
        for child in meta.get("accounts", []):
            if (
                child.get("balance_status") != "current"
                or child.get("equity_usd") is None
                or not child.get("discovered", True)
            ):
                continue
            child_uid = child["uid"]
            asof = child.get("balance_asof_ms") or 0
            if child_uid not in observed or asof > observed[child_uid][0]:
                observed[child_uid] = (
                    asof,
                    bundle.exchange_card,
                    dec(child["equity_usd"]),
                )

    for uid, (_, card, equity) in observed.items():
        if uid not in direct:
            card["gate_subaccount_equity_usd"] = f2(
                dec(card.get("gate_subaccount_equity_usd")) + equity, 2
            )
            card["equity_usd"] = f2(dec(card["equity_usd"]) + equity, 2)
