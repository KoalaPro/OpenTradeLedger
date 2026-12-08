"""Reconcile Gate internal transfer receipts with account-book entries."""

from opentradeledger.adapters.transfer_valuation import PRICE_KEY, transfer_usd
from opentradeledger.core.venue_primitives import dec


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
