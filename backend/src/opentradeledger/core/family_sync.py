"""Store ordinary subaccount reads in the credential owner's partition, separate from cash flows."""

from decimal import Decimal, InvalidOperation
from hashlib import sha256


def _archive_receipt(row):
    if row.get("status") != "success" or row.get("direction") not in {"to", "from"}:
        return None
    try:
        amount = Decimal(str(row["amount"]))
        time_ms = int(row["time_ms"])
        uid = str(row["uid"]).strip()
        currency = str(row["currency"]).strip()
        receipt = str(row["record_id"]).strip()
    except (KeyError, InvalidOperation, ValueError, TypeError):
        return None
    if (
        not amount.is_finite()
        or amount <= 0
        or time_ms <= 0
        or not all((uid, currency, receipt))
    ):
        return None
    key = sha256(f"{uid}\0{receipt}".encode()).hexdigest()
    return {
        "record_id": key,
        "uid": uid,
        "direction": row["direction"],
        "time_ms": time_ms,
        "amount": str(amount),
        "currency": currency,
        "status": "success",
    }


def persist_family(scope, venue, fresh, now_s):
    key, stream = f"{venue}_subaccounts", f"{venue}_subaccount_transfers"
    old = scope.get_kv(key) or {}
    discovery = fresh["discovery_status"]
    if discovery == "not_applicable":
        scope.set_kv(
            key, {"discovery_status": discovery, "checked_at_ms": now_s * 1000}
        )
        return
    prior = {r["uid"]: r for r in old.get("accounts", [])}
    children = {}
    transfer_status = fresh.get("transfer_status", "unavailable")
    receipts = []
    for row in fresh.get("transfers", []):
        receipt = _archive_receipt(row)
        if receipt:
            receipts.append(receipt)
        elif row.get("status") == "success":
            transfer_status = "partial"
    scope.upsert_records(
        stream,
        receipts,
        key_fn=lambda r: r["record_id"],
        ts_fn=lambda r: r["time_ms"] / 1000,
    )
    for account in fresh.get("accounts", []):
        uid = str(account.get("uid") or "").strip()
        if not uid:
            discovery = "partial"
            continue
        row = {**account, "uid": uid}
        previous = prior.get(uid, {})
        if row.get("balance_status") in {"unavailable", "stale"} and previous.get(
            "balance_asof_ms"
        ):
            for field in ("balances", "equity_usd", "balance_scope", "balance_asof_ms"):
                if field in previous:
                    row[field] = previous[field]
            row["balance_status"] = "stale"
        elif row.get("balance_status") in {"current", "partial"}:
            row.setdefault("balance_asof_ms", now_s * 1000)
        children[uid] = row

    archived = {r["uid"] for r in scope.load_records(stream)}
    for uid in (set(prior) | archived) - set(children):
        if discovery == "current" and uid not in archived:
            continue
        row = dict(prior.get(uid, {"uid": uid, "discovered": False, "balances": []}))
        if discovery == "current":
            row["discovered"] = False
        if row.get("balance_asof_ms"):
            row["balance_status"] = "stale"
        children[uid] = row

    meta = {
        **old,
        **{
            k: v
            for k, v in fresh.items()
            if k
            not in {
                "transfers",
                "accounts",
                "transfers_from_ms",
                "transfers_through_ms",
            }
        },
    }
    if discovery == "current":
        meta["discovery_asof_ms"] = now_s * 1000
    elif discovery == "unavailable" and old.get("discovery_asof_ms"):
        discovery = "stale"
    if transfer_status == "current":
        low, high = fresh.get("transfers_from_ms"), fresh.get("transfers_through_ms")
        if low is not None and high is not None and low <= high:
            # Display the start of the latest contiguous period only.
            if old.get("transfers_through_ms", 0) >= low - 1:
                low = min(old.get("transfers_from_ms", low), low)
            meta.update(transfers_from_ms=low, transfers_through_ms=high)
    elif transfer_status == "unavailable" and archived:
        transfer_status = "stale"
    meta.update(
        discovery_status=discovery,
        transfer_status=transfer_status,
        accounts=list(children.values()),
        checked_at_ms=now_s * 1000,
    )
    scope.set_kv(key, meta)


async def sync_family(adapter, client, store, now_s, force_full, identity):
    if adapter.family_client_type is None or not isinstance(
        client, adapter.family_client_type
    ):
        return
    venue = adapter.meta.venue_id
    scope = store.venue_scope(venue)
    previous = scope.get_kv(f"{venue}_subaccounts", {}) or {}
    if (
        not force_full
        and previous.get("checked_at_ms")
        and now_s * 1000 - previous["checked_at_ms"] < 300_000
    ):
        return
    role = identity.get("account_role") or scope.get_kv("account_role") or ""
    uid = (
        identity.get("remote_uid")
        or scope.get_kv("account_uid")
        or adapter.extract_cached_account_uid(store)
    )
    if role in {"subaccount", "sub"}:
        fresh = {"discovery_status": "not_applicable"}
    else:
        try:
            fresh = await adapter.fetch_family(
                client, now_s, {**previous, "parent_uid": uid, "account_role": role}
            )
        except Exception:
            # Optional reads have independent permissions. Retain verified rows on any upstream failure.
            fresh = {
                "discovery_status": "unavailable",
                "transfer_status": "unavailable",
            }
    persist_family(scope, venue, fresh, now_s)
