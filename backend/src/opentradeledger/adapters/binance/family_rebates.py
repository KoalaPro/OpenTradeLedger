"""Connect separate Binance wallets only through verified family and signed execution references."""

from collections import defaultdict

from opentradeledger.core.subaccounts import family_tree_links
from opentradeledger.core.venue_primitives import dec, norm_ms


def execution_key(row, field):
    symbol, trade_id = row.get("symbol"), row.get(field)
    return str(symbol or "").strip().upper(), str(trade_id or "").strip()


def cash_key(row):
    return (str(row.get("tranId") or ""), str(row.get("asset") or "").strip().upper(),
            *execution_key(row, "tradeId"), norm_ms(row.get("time")), dec(row.get("income")))


def distinct_rebate_income(income):
    """Keep a signed cash event once across native and legacy storage keys."""
    seen = set()
    for row in income:
        if row.get("incomeType") == "COMMISSION_REBATE" and row.get("tranId"):
            key = cash_key(row)
            if key in seen:
                continue
            seen.add(key)
        yield row


def prepare_binance_family_rebate_context(store, account_ids):
    if len(account_ids) < 2:
        return {}
    scopes = {a: store.venue_scope(a) for a in account_ids}
    owners = {a: str(sc.get_kv("account_uid") or "") for a, sc in scopes.items()}
    current = {}
    for a, sc in scopes.items():
        directory = sc.get_kv("binance_subaccounts") or {}
        if directory.get("discovery_status") == "current" and owners[a]:
            current[a] = directory
    links = family_tree_links(current, owners)
    related = defaultdict(set)
    for parent, children in links.items():
        for child in children.values():
            if child:
                related[parent].add(child)
                related[child].add(parent)
    if not related:
        return {}

    fills = defaultdict(list)
    for account, scope in scopes.items():
        for fill in scope.load_records("fills"):
            key = execution_key(fill, "id")
            if all(key):
                fills[key].append((account, norm_ms(fill.get("time"))))
    contexts = {}
    for recipient, peers in related.items():
        for row in distinct_rebate_income(scopes[recipient].load_records("income")):
            key = execution_key(row, "tradeId")
            if not all(key) or row.get("incomeType") != "COMMISSION_REBATE" or not row.get("tranId") or dec(row.get("income")) <= 0:
                continue
            matches = fills.get(key, [])
            if not any(account in peers for account, _ in matches):
                continue
            # A market execution can appear on both sides, including two of our own accounts.
            receipt = cash_key(row)
            ctx = contexts.setdefault(recipient, {})
            ctx.setdefault("suppress_local_claim", set()).add(receipt)
            if len(matches) != 1:
                continue
            owner, fill_time = matches[0]
            if owner not in peers or not (0 < fill_time <= norm_ms(row.get("time"))):
                continue
            ctx.setdefault("linked_elsewhere", set()).add(receipt)
            contexts.setdefault(owner, {}).setdefault("incoming", []).append({**row, "_recipient_account_id": recipient})
    return contexts
