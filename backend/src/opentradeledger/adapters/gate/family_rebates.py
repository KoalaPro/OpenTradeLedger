"""Attribute a Gate partner wallet credit only when its source fill can be distinguished."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from opentradeledger.adapters.gate.cashflows import book_status_ok
from opentradeledger.adapters.gate.subaccounts import _uid
from opentradeledger.core.venue_primitives import dec, norm_ms


@dataclass(frozen=True)
class Fill:
    account: str
    key: str
    time: int
    role: str
    fee: Decimal


@dataclass(frozen=True)
class Credit:
    recipient: str
    wallet_index: int
    time: int
    amount: Decimal
    currency: str
    receipt_time: int
    receipt_uid: str


def account_uids(scope) -> set[str]:
    identities = {_uid(scope.get_kv("account_uid"))}
    live = scope.get_kv("live_bundle") or {}
    if isinstance(live, Mapping):
        for section, field in (("account_detail", "user_id"), ("unified", "user_id"), ("futures_account", "user")):
            row = live.get(section)
            if isinstance(row, Mapping):
                identities.add(_uid(row.get(field)))
    identities.discard("")
    return identities


def _wallet_credits(recipient, scope):
    """A wallet row is cash. Only a mutually unique partner receipt identifies the product."""
    rows = [r for r in scope.load_records("spot_account_book")
            if r.get("type") == "pu_rebate" and isinstance(r.get("currency"), str) and r["currency"].strip()
            and dec(r.get("change")) > 0 and norm_ms(r.get("time")) and book_status_ok(r)]
    receipts = scope.load_records("partner_rebates")
    by_amount = defaultdict(list)
    for i, r in enumerate(receipts):
        key = (str(r.get("commission_asset") or "").strip().upper(), dec(r.get("commission_amount")))
        by_amount[key].append((i, norm_ms(r.get("commission_time"))))
    candidates = []
    for row in rows:
        when = norm_ms(row["time"])
        key = (row["currency"].strip().upper(), dec(row["change"]))
        candidates.append([i for i, ts in by_amount[key] if abs(when - ts) <= 10_000])
    uses = Counter(i for group in candidates for i in group)
    credits = []
    for idx, (row, group) in enumerate(zip(rows, candidates, strict=True)):
        rec = receipts[group[0]] if len(group) == 1 and uses[group[0]] == 1 else {}
        if rec and str(rec.get("source") or "").upper() not in {"", "FUTURES"}:
            continue
        currency = row["currency"].strip().upper()
        futures = currency == "USDT" and str(rec.get("source") or "").upper() == "FUTURES"
        credits.append(Credit(recipient, idx, norm_ms(row["time"]), dec(row["change"]), currency,
                              norm_ms(rec.get("commission_time")) if futures else 0,
                              _uid(rec.get("user_id")) if futures else ""))
    return credits


def _families(scopes, uids):
    by_uid = defaultdict(list)
    for account, uid in uids.items():
        if uid:
            by_uid[uid].append(account)
    directories = {}
    owners = defaultdict(set)
    metadata = {}
    for account, scope in scopes.items():
        meta = scope.get_kv("gate_subaccounts")
        metadata[account] = meta if isinstance(meta, Mapping) else {}
    for parent, meta in metadata.items():
        if meta.get("discovery_status") != "current" or not meta.get("discovery_asof_ms"):
            continue
        child_rows = meta.get("accounts") or []
        if not isinstance(child_rows, list) or any(not isinstance(r, Mapping) for r in child_rows):
            continue
        directory = [r for r in child_rows if r.get("discovered", True)]
        if directory:
            directories[parent] = directory
            for row in directory:
                owners[_uid(row.get("uid"))].add(parent)

    families = {}
    for parent, directory in directories.items():
        parent_uid = uids[parent]
        if not parent_uid or len(by_uid[parent_uid]) != 1 or scopes[parent].get_kv("account_role") == "subaccount":
            continue
        parent_role = metadata[parent].get("role_evidence") or {}
        parent_proven = (isinstance(parent_role, Mapping) and parent_role.get("role") == "master"
                         and _uid(parent_role.get("uid")) == parent_uid and bool(parent_role.get("time_ms")))
        if parent_role and not parent_proven:
            continue
        children = set()
        for row in directory:
            uid = _uid(row.get("uid"))
            if uid == parent_uid or len(by_uid[uid]) != 1 or len(owners[uid]) != 1:
                break
            child, = by_uid[uid]
            child_role = (metadata[child] or {}).get("role_evidence") or {}
            child_proven = (isinstance(child_role, Mapping) and child_role.get("role") == "subaccount"
                            and _uid(child_role.get("uid")) == uid and bool(child_role.get("time_ms")))
            if (child_role and not child_proven) or scopes[child].get_kv("account_role") == "master":
                break
            # Gate's native directory predates identity_verified. Verify it against
            # independent signed role/UID observations from both account partitions.
            if row.get("identity_verified", parent_proven and child_proven) is not True:
                break
            children.add(child)
        else:
            if len(children) == len(directory):
                families[parent] = children
    return families


def _fee_fills(scopes):
    fills = {}
    for account, scope in scopes.items():
        result = []
        for row in scope.load_records("futures_trades"):
            fee = dec(row.get("fee"))
            key = str(row.get("id") or row.get("trade_id") or "")
            ts = norm_ms(row.get("create_time_ms") or row.get("create_time"))
            if key and ts and fee > 0:
                result.append(Fill(account, key, ts, str(row.get("role") or "").lower(), fee))
        fills[account] = result
    return fills


def _candidate_edges(credits, recipient, fills, uids):
    """Use only observed fees in Gate's delayed futures commission window."""
    fills = sorted(fills, key=lambda f: f.time)
    times = [f.time for f in fills]
    edges = {}
    for credit in credits:
        ct = credit.receipt_time
        if not ct or not credit.receipt_uid:
            continue
        nearby = fills[bisect_left(times, ct - 64_800_000):bisect_right(times, ct - 20_000)]
        candidates = []
        for f in nearby:
            # For a parent's receipt Gate may repeat the parent's UID for a child fill.
            if credit.receipt_uid not in (uids[recipient], uids[f.account]):
                continue
            rate = credit.amount / f.fee
            if 0 < rate <= 1 and rate * 10000 == (rate * 10000).to_integral_value() and f.fee * rate == credit.amount:
                candidates.append((f, rate))
        edges[credit] = candidates
    return edges


def _supported_matches(edges, recipient):
    # Establish a rate from distinct own-account fees with one possible fill and one
    # possible receipt at that rate. A candidate child never trains its own rate.
    anchor_uses = Counter((f, rate) for candidates in edges.values() for f, rate in candidates)
    anchors = defaultdict(dict)
    for credit, candidates in edges.items():
        if len(candidates) != 1:
            continue
        f, rate = candidates[0]
        if f.account == recipient and f.role in ("maker", "taker") and anchor_uses[f, rate] == 1:
            earliest = anchors[f.role, rate].get(f.fee, credit.receipt_time)
            anchors[f.role, rate][f.fee] = min(earliest, credit.receipt_time)
    established = {key: sorted(fees.values())[1] for key, fees in anchors.items() if len(fees) >= 2}
    proposals = {}
    uses = Counter()
    for credit, candidates in edges.items():
        qualifying = []
        for f, rate in candidates:
            # Missing role evidence can create a collision but cannot support attribution.
            roles = [f.role] if f.role in ("maker", "taker") else ["maker", "taker"]
            if any((role, rate) in established and (
                    f.account == recipient or established[role, rate] < f.time
            ) for role in roles):
                qualifying.append((f, rate))
                uses[f] += 1
        if len(qualifying) == 1 and qualifying[0][0].role in ("maker", "taker"):
            proposals[credit] = qualifying[0]
    # Ambiguity on either side prevents attribution. Keep even the multi-candidate
    # receipts in the reverse check, so iteration order cannot free up a shared fill.
    return {c: (f, rate) for c, (f, rate) in proposals.items() if uses[f] == 1}


def prepare_gate_family_rebate_context(store, account_ids):
    scopes = {account: store.venue_scope(account) for account in account_ids}
    identities = {account: account_uids(scope) for account, scope in scopes.items()}
    uids = {account: next(iter(found)) if len(found) == 1 else "" for account, found in identities.items()}
    families = _families(scopes, uids)
    credits = {account: _wallet_credits(account, scope) for account, scope in scopes.items()}
    fills = _fee_fills(scopes)
    proposals = {}
    for account, cash in credits.items():
        members = {account, *families.get(account, ())}
        nearby = [f for member in members for f in fills[member]]
        edges = _candidate_edges(cash, account, nearby, uids)
        proposals.update(_supported_matches(edges, account))

    # A directly corroborated own-wallet receipt has priority over remote claims.
    # Only one remaining receipt across the entire family may claim a source fill.
    local = {f for c, (f, _) in proposals.items() if f.account == c.recipient}
    claims = Counter(f for c, (f, _) in proposals.items() if f.account == c.recipient or f not in local)
    contexts = {}
    participants = set(families).union(*families.values())
    for account, cash in credits.items():
        if not cash and account not in participants:
            continue
        role = scopes[account].get_kv("account_role")
        label = "Gate 主账户" if account in families or role == "master" else (
            "Gate 子账户" if role == "subaccount" else "Gate"
        )
        contexts[account] = dict(paired={}, cash=[], unassigned_rebate_receipts=[], recipient_label=label)
    for parent, children in families.items():
        family = {parent, *children}
        for member in family:
            contexts[member]["peer_receipts"] = {
                (c.receipt_time, c.amount) for other in family - {member} for c in credits[other] if c.receipt_time
            }
    for account, cash in credits.items():
        for c in cash:
            ctx = contexts[account]
            proposal = proposals.get(c)
            f, rate = proposal if proposal else (None, None)
            attributed = f is not None and claims[f] == 1 and (f.account == account or f not in local)
            if c.currency == "USDT":
                ctx["cash"].append({"time_ms": c.time, "amount": c.amount,
                                    "own_fill": bool(attributed and f.account == account)})
            receipt = dict(recipient_account_id=account, recipient_label=ctx["recipient_label"],
                           amount=format(c.amount, "f"), currency=c.currency)
            if attributed:
                contexts[f.account]["paired"][f.key] = dict(
                    rebate_usd=c.amount, ratio=rate, commission_time=c.time // 1000,
                    role=f.role, fee=f.fee, attribution={**receipt, "source_basis": "matched"},
                )
            else:
                ctx["unassigned_rebate_receipts"].append({**receipt, "time_ms": c.time, "source_basis": "unknown"})
    return contexts
