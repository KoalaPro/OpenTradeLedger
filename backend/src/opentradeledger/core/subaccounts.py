"""Public subaccount data and one equity source per exchange and owner UID."""

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from opentradeledger.core.account_partition import deterministic_uid_suffix, mask_uid
from opentradeledger.core.venue_primitives import dec, f2


def public_name(child):
    name = str(child.get("name") or "")
    if child["uid"].casefold() in name.casefold() or "@" in name:
        return ""
    return name


def _status(value):
    return (
        "ok"
        if value == "current"
        else value
        if value in {"partial", "stale", "not_applicable"}
        else "unavailable"
    )


def family_tree_links(snapshots, owner_uids):
    """Resolve one exchange's display relationships before masking any identity."""
    partitions = defaultdict(list)
    for account_id, uid in owner_uids.items():
        if uid:
            partitions[uid.casefold()].append(account_id)

    claims = defaultdict(set)
    for parent, snapshot in snapshots.items():
        if snapshot.get("discovery_status") not in {"current", "stale", "partial"}:
            continue
        for child in snapshot.get("accounts", []):
            uid = str(child.get("uid") or "").strip().casefold()
            if (
                uid
                and child.get("identity_verified", True)
                and child.get("discovered", True)
            ):
                claims[uid].add(parent)

    links = defaultdict(dict)
    parent_of = {}
    for uid, parents in claims.items():
        matches = partitions.get(uid, [])
        if len(parents) != 1 or len(matches) > 1:
            continue
        parent = next(iter(parents))
        child_id = matches[0] if matches else None
        if child_id != parent:
            links[parent][uid] = child_id
            if child_id:
                parent_of[child_id] = parent

    # Cyclic ownership claims are inconsistent. Keep the affected accounts visible as roots.
    for child_id in parent_of:
        ancestor = parent_of[child_id]
        seen = set()
        while ancestor in parent_of and ancestor not in seen:
            if ancestor == child_id:
                links[parent_of[child_id]].pop(owner_uids[child_id].casefold(), None)
                break
            seen.add(ancestor)
            ancestor = parent_of[ancestor]
    return dict(links)


def family_view(scope, connected, venue, *, meta=None, links=None):
    if meta is None:
        meta = scope.get_kv(f"{venue}_subaccounts", {}) or {}
    if not meta or meta.get("discovery_status") == "not_applicable":
        return None
    by_child = defaultdict(list)
    for row in scope.load_records(f"{venue}_subaccount_transfers", desc=True):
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
        relation = {}
        owner = uid.casefold()
        if links is not None and owner in links:
            relation["tree_key"] = deterministic_uid_suffix(venue, uid)
            if links[owner]:
                relation["linked_account_id"] = links[owner]
        children.append(
            {
                **relation,
                "name": public_name(child),
                "masked_uid": mask_uid(uid),
                "connected": uid.casefold() in connected,
                "balance_scope": child.get("balance_scope"),
                "discovered": child.get("discovered", True),
                "balances_status": _status(child.get("balance_status")),
                "balance_asof_ms": child.get("balance_asof_ms"),
                "balances": child.get("balances", []),
                "equity_usd": child.get("equity_usd"),
                "transfers_status": transfers,
                "transfers": by_child[uid],
            }
        )
    partial = transfers not in {"ok", "not_applicable"} or any(
        c["discovered"] and c["balances_status"] != "ok" for c in children
    )
    return {
        "status": "partial" if discovery == "ok" and partial else discovery,
        "discovery_status": discovery,
        "transfers_status": transfers,
        "updated_at_ms": meta.get("discovery_asof_ms"),
        "transfers_from_ms": meta.get("transfers_from_ms"),
        "accounts": children,
        "unattributed_transfer_count": meta.get("unattributed_transfer_count") or 0,
    }


def owner_uid(store, adapter, account_id, credentials):
    cred = credentials.get(account_id)
    scope = store.venue_scope(account_id)
    return str(
        (cred.remote_uid if cred else "")
        or scope.get_kv("account_uid")
        or adapter.extract_cached_account_uid(
            store.for_account(account_id, adapter.meta.venue_id)
        )
        or ""
    ).casefold()


def verified_family_peers(store, targets, credentials):
    """Join two wallets only through a verified, venue-local master/child relationship."""
    owners = {}
    families = defaultdict(list)
    for adapter, account_id in targets:
        venue = adapter.meta.venue_id
        uid = owner_uid(store, adapter, account_id, credentials)
        if not uid:
            continue
        owners[account_id] = (venue, uid)
        if account_id not in credentials:
            continue
        scope = store.venue_scope(account_id)
        meta = scope.get_kv(f"{venue}_subaccounts") or {}
        children = {
            str(c["uid"]).casefold()
            for c in meta.get("accounts", [])
            if c.get("identity_verified", True)
        }
        if children:
            family = children | {uid}
            for member in family:
                families[(venue, member)].append(family)

    peers = {}
    for account_id, key in owners.items():
        candidates = families.get(key, [])
        if candidates:
            # If parents disagree, use only counterparties confirmed in every list.
            peers[account_id] = set.intersection(*candidates) - {key[1]}
    return peers


def consolidate_family_equity(store, raw_bundles, credentials):
    direct = {}
    live_owners = set()
    observed = {}
    family_members = set()
    reported_children = defaultdict(set)
    partitions = Counter(a.meta.venue_id for a, _, _ in raw_bundles)
    unknown_owners = set()
    for adapter, account_id, bundle in raw_bundles:
        venue = adapter.meta.venue_id
        scope = store.venue_scope(account_id)
        cred = credentials.get(account_id)
        uid = owner_uid(store, adapter, account_id, credentials)
        if uid:
            direct[(venue, uid)] = bundle.exchange_card
            if cred:
                live_owners.add((venue, uid))
        else:
            unknown_owners.add(venue)
        if not cred:
            continue
        role = cred.account_role or scope.get_kv("account_role")
        if uid and role in {"subaccount", "sub"}:
            family_members.add((venue, uid))
        meta = scope.get_kv(f"{venue}_subaccounts", {}) or {}
        for child in meta.get("accounts", []):
            child_uid = str(child["uid"]).casefold()
            key = (venue, child_uid)
            if child_uid == uid:
                continue
            if child.get("discovered", True):
                reported_children[account_id].add(key)
            verified = child.get("identity_verified", True)
            if verified:
                family_members.add(key)
            if (
                meta.get("discovery_status") != "current"
                or child.get("balance_status") != "current"
                or not child.get("discovered", True)
                or child.get("equity_usd") is None
                or (not verified and partitions[venue] > 1)
            ):
                continue
            try:
                equity = Decimal(str(child["equity_usd"]))
            except (InvalidOperation, ValueError):
                continue
            if not equity.is_finite():
                continue
            asof = child.get("balance_asof_ms") or 0
            if key not in observed or asof > observed[key][0]:
                observed[key] = (asof, account_id, equity)

    totals = defaultdict(Decimal)
    for (venue, child_uid), (_, account_id, equity) in observed.items():
        key = (venue, child_uid)
        if key in live_owners or (venue in unknown_owners and partitions[venue] > 1):
            continue
        if key in direct:
            # The archive still contributes its history; show the live parent read for current equity.
            direct[key]["equity_usd"] = f2(equity, 2)
            continue
        totals[account_id] += equity
    for adapter, account_id, bundle in raw_bundles:
        if reported_children[account_id] - live_owners:
            bundle.exchange_card["net_principal_incomplete"] = True
        if account_id in totals:
            card = bundle.exchange_card
            amount = totals[account_id]
            card["subaccount_equity_usd"] = f2(amount, 2)
            if alias := getattr(adapter, "subaccount_equity_alias", None):
                card[alias] = card["subaccount_equity_usd"]
            card["equity_usd"] = f2(dec(card["equity_usd"]) + amount, 2)
    for key in family_members & direct.keys():
        card = direct[key]
        if card.get("net_principal_basis") == "equity_estimate":
            card.update(
                net_principal_usd=0.0,
                net_principal_incomplete=True,
                net_principal_basis=None,
            )
