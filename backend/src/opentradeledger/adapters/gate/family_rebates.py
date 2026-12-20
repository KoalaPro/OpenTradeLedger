"""Attribute a Gate partner wallet credit only when its source fill can be distinguished."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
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
    order: str
    contract: str


@dataclass(frozen=True)
class Credit:
    recipient: str
    wallet_index: int
    time: int
    amount: Decimal
    currency: str
    receipt_time: int
    receipt_uid: str
    source_id: str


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
    """Corroborate wallet cash with Gate's partner report, preserving multiplicity."""
    rows = [r for r in scope.load_records("spot_account_book")
            if r.get("type") == "pu_rebate" and isinstance(r.get("currency"), str) and r["currency"].strip()
            and dec(r.get("change")) > 0 and norm_ms(r.get("time")) and book_status_ok(r)]
    # Older imports may have a different storage key for the same wallet ID.
    # Distinct IDs at the same timestamp and amount remain distinct payments.
    postings = defaultdict(dict)
    for index, row in enumerate(rows):
        key = str(row.get("id") or "").strip() or index
        identity = (norm_ms(row["time"]), row["currency"].strip().upper(), dec(row["change"]))
        postings[key].setdefault(identity, row)
    rows = [next(iter(group.values())) for group in postings.values() if len(group) == 1]
    conflicting = len(rows) != len(postings)
    receipts = scope.load_records("partner_rebates")
    by_amount = defaultdict(list)
    for i, r in enumerate(receipts):
        key = (str(r.get("commission_asset") or "").strip().upper(), dec(r.get("commission_amount")))
        by_amount[key].append((i, norm_ms(r.get("commission_time"))))
    candidates = []
    for row in rows:
        when = norm_ms(row["time"])
        key = (row["currency"].strip().upper(), dec(row["change"]))
        candidates.append(tuple(i for i, ts in by_amount[key] if abs(when - ts) <= 10_000))
    uses = Counter(i for group in candidates for i in group)
    wallets = defaultdict(list)
    for index, group in enumerate(candidates):
        wallets[group].append(index)
    confirmed = {}
    for group, indices in wallets.items():
        if not group or len(group) != len(indices) or any(uses[i] != len(group) for i in group):
            continue
        if len(group) > 1:
            # Separate wallet postings and partner rows can be indistinguishable
            # in amount and time. Certify their common product, UID and report time
            # only for a closed, equally numerous group on both sides.
            reports = [receipts[i] for i in group]
            terms = {(str(r.get("source") or "").upper(), _uid(r.get("user_id")), norm_ms(r.get("commission_time")))
                     for r in reports}
            wallet_ids = {str(rows[i].get("id") or "") for i in indices}
            if len(wallet_ids) != len(indices) or "" in wallet_ids or len(terms) != 1:
                continue
        confirmed[group] = receipts[group[0]]
    credits = []
    totals, other_products = defaultdict(Decimal), defaultdict(Decimal)
    for idx, (row, group) in enumerate(zip(rows, candidates, strict=True)):
        rec = confirmed.get(group, {})
        currency = row["currency"].strip().upper()
        totals[currency] += dec(row["change"])
        if rec and str(rec.get("source") or "").upper() not in {"", "FUTURES"}:
            # Already handled outside futures. Include the wallet posting only
            # in the independent cash check, never in futures candidate edges.
            other_products[currency] += dec(row["change"])
            continue
        futures = currency == "USDT" and str(rec.get("source") or "").upper() == "FUTURES"
        credits.append(Credit(recipient, idx, norm_ms(row["time"]), dec(row["change"]), currency,
                              norm_ms(rec.get("commission_time")) if futures else 0,
                              _uid(rec.get("user_id")) if futures else "", str(row.get("id") or "").strip()))
    return credits, dict(totals), dict(other_products), conflicting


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
                result.append(Fill(account, key, ts, str(row.get("role") or "").lower(), fee,
                                   str(row.get("order_id") or "").strip(), str(row.get("contract") or "")))
        fills[account] = result
    return fills


_RATE_STEP = Decimal("0.0001")
_COMMISSION_UNIT = Decimal("0.0000000001")


def _reported_rate(amount: Decimal, fee: Decimal) -> Decimal | None:
    if amount > fee:
        return None
    # Gate's USDT partner report truncates commission to ten decimals. The
    # first basis-point rate at or above the observed ratio must reproduce it.
    rate = (amount / fee).quantize(_RATE_STEP, rounding=ROUND_CEILING)
    exact = fee * rate
    if amount != amount.quantize(_COMMISSION_UNIT):
        return rate if amount == exact else None
    if not amount <= exact < amount + _COMMISSION_UNIT:
        return None
    # A tiny fee can yield the same reported cash at multiple basis-point rates.
    if rate < 1 and fee * (rate + _RATE_STEP) < amount + _COMMISSION_UNIT:
        return None
    return rate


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
            rate = _reported_rate(credit.amount, f.fee)
            if rate is not None:
                candidates.append((f, rate))
        edges[credit] = candidates
    return edges


def _supported_candidates(edges, recipient):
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
    supported = {}
    for credit, candidates in edges.items():
        qualifying = []
        for f, rate in candidates:
            # Missing role evidence can create a collision but cannot support attribution.
            roles = [f.role] if f.role in ("maker", "taker") else ["maker", "taker"]
            if any((role, rate) in established and (
                    f.account == recipient or established[role, rate] < f.time
            ) for role in roles):
                qualifying.append((f, rate))
        supported[credit] = qualifying
    return supported


def _split_order_matches(edges, established):
    """A second fill can corroborate a rare rate, never establish it by itself."""
    uses = Counter(f for candidates in edges.values() for f, _ in candidates)
    anchors = defaultdict(list)
    siblings = set()
    unique = {}
    for credit, candidates in edges.items():
        if len(candidates) != 1 or not credit.source_id:
            continue
        f, rate = candidates[0]
        if uses[f] != 1 or not f.order or not f.contract or f.role not in ("maker", "taker"):
            continue
        batch = (credit.recipient, credit.receipt_uid, credit.receipt_time, credit.currency,
                 f.account, f.contract, f.order, f.role)
        unique[credit] = batch
        if credit in established:
            siblings.add(batch)
        if f.account == credit.recipient:
            anchors[credit.recipient, f.role, rate].append((credit, f))

    extra = {}
    for c, batch in unique.items():
        if c in established or batch not in siblings:
            continue
        f, rate = edges[c][0]
        # Only use independent earlier evidence in the receiving wallet. Neither
        # this fill nor another inferred sibling is allowed to train the rule.
        if any(max(prev.receipt_time, prev.time) < f.time and prev_fill.fee != f.fee
               and prev_fill.order != f.order for prev, prev_fill in anchors[c.recipient, f.role, rate]):
            extra[c] = (f, rate)
    return extra


def _corroborated_single_matches(edges, established, split_extra):
    """Allow a unique child fill once the rate has >=2 prior independent family proofs (incl. >=1 own)."""
    uses = Counter(f for candidates in edges.values() for f, _ in candidates)
    own_anchors = defaultdict(list)
    family_anchors = defaultdict(list)
    for credit, candidates in edges.items():
        if len(candidates) != 1 or not credit.source_id:
            continue
        f, rate = candidates[0]
        if uses[f] != 1 or not f.order or not f.contract or f.role not in ("maker", "taker"):
            continue
        if f.account == credit.recipient:
            own_anchors[credit.recipient, f.role, rate].append((credit, f))
            family_anchors[credit.recipient, f.role, rate].append((credit, f))
    for credit, (f, rate) in split_extra.items():
        family_anchors[credit.recipient, f.role, rate].append((credit, f))

    corroborated = {}
    for c, candidates in edges.items():
        if c in established or c in split_extra or len(candidates) != 1 or not c.source_id:
            continue
        f, rate = candidates[0]
        if uses[f] != 1 or not f.order or not f.contract or f.role not in ("maker", "taker"):
            continue
        key = (c.recipient, f.role, rate)
        prior_own = [
            (prev, pf) for prev, pf in own_anchors[key]
            if max(prev.receipt_time, prev.time) < f.time and pf.fee != f.fee and pf.order != f.order
        ]
        if not prior_own:
            continue
        prior_distinct = {
            (pf.order, pf.fee) for prev, pf in family_anchors[key]
            if max(prev.receipt_time, prev.time) < f.time and pf.fee != f.fee and pf.order != f.order
        }
        if len(prior_distinct) >= 2:
            corroborated[c] = (f, rate)
    return corroborated


@dataclass(frozen=True)
class OrderRebateGroup:
    order: str
    role: str
    fills: frozenset[str]
    possible_fills: frozenset[str]
    credits: tuple[Credit, ...]
    account: str = ""
    recipient: str = ""
    recipient_label: str = ""


def _order_groups(edges, supported, reverse, labels=None):
    by_fills = defaultdict(list)
    for credit, candidates in supported.items():
        fills = frozenset(f for f, _ in candidates)
        if len(fills) < 2:
            continue
        first = next(iter(fills))
        if not first.order or not first.contract or first.role not in ("maker", "taker"):
            continue
        if any((f.account, f.order, f.contract, f.role) != (first.account, first.order, first.contract, first.role)
               for f in fills):
            continue
        # An alternative raw fee at another order must not be silently discarded
        # to manufacture an order-level proof.
        if any((f.account, f.order, f.contract, f.role) != (first.account, first.order, first.contract, first.role)
               for f, _ in edges[credit]):
            continue
        by_fills[credit.recipient, fills].append(credit)
    groups = []
    for (recipient, fills), credits in by_fills.items():
        members = set(credits)
        # Every receipt permits every fill in this order subset, and no other
        # eligible receipt (even from another account) can claim any member.
        if len(credits) != len(fills) or any(reverse[f] != members for f in fills):
            continue
        first = next(iter(fills))
        possible_fills = frozenset(f.key for c in credits for f, _ in edges[c])
        groups.append(OrderRebateGroup(
            first.order, first.role, frozenset(f.key for f in fills), possible_fills,
            tuple(sorted(credits, key=lambda c: (c.time, c.wallet_index))),
            account=first.account, recipient=recipient, recipient_label=(labels or {}).get(recipient, ""),
        ))
    return groups


def prepare_gate_family_rebate_context(store, account_ids):
    scopes = {account: store.venue_scope(account) for account in account_ids}
    identities = {account: account_uids(scope) for account, scope in scopes.items()}
    uids = {account: next(iter(found)) if len(found) == 1 else "" for account, found in identities.items()}
    families = _families(scopes, uids)
    credits, totals, other, conflicts = {}, {}, {}, {}
    for account, scope in scopes.items():
        credits[account], totals[account], other[account], conflicts[account] = _wallet_credits(account, scope)
    fills = _fee_fills(scopes)
    proposals = {}
    all_edges, all_supported = {}, {}
    reverse = defaultdict(set)
    for account, cash in credits.items():
        members = {account, *families.get(account, ())}
        nearby = [f for member in members for f in fills[member]]
        edges = _candidate_edges(cash, account, nearby, uids)
        supported = _supported_candidates(edges, account)
        uses = Counter(f for candidates in supported.values() for f, _ in candidates)
        for credit, candidates in supported.items():
            for f, _ in candidates:
                reverse[f].add(credit)
            if len(candidates) == 1:
                f, rate = candidates[0]
                if uses[f] == 1 and f.role in ("maker", "taker"):
                    proposals[credit] = (f, rate)
        all_edges.update(edges)
        all_supported.update(supported)
    extra = _split_order_matches(all_edges, proposals)
    corroborated = _corroborated_single_matches(all_edges, proposals, extra)
    for credit, (f, rate) in {**extra, **corroborated}.items():
        proposals[credit] = (f, rate)
        all_supported[credit] = [(f, rate)]
        reverse[f].add(credit)

    # A directly corroborated own-wallet receipt has priority over remote claims.
    # Only one remaining receipt across the entire family may claim a source fill.
    local = {f for c, (f, _) in proposals.items() if f.account == c.recipient}
    claims = Counter(f for c, (f, _) in proposals.items() if f.account == c.recipient or f not in local)
    contexts = {}
    participants = set(families).union(*families.values())
    labels = {}
    for account, cash in credits.items():
        if not totals[account] and account not in participants and not conflicts[account]:
            continue
        role = scopes[account].get_kv("account_role")
        label = "Gate 主账户" if account in families or role == "master" else (
            "Gate 子账户" if role == "subaccount" else "Gate"
        )
        labels[account] = label
        contexts[account] = dict(paired={}, cash=[], cash_totals=totals[account], other_products=other[account],
                                 conflicts=conflicts[account], unassigned_rebate_receipts=[], recipient_label=label)
    groups = _order_groups(all_edges, all_supported, reverse, labels)
    grouped = {credit for group in groups for credit in group.credits}
    for parent, children in families.items():
        family = {parent, *children}
        for member in family:
            contexts[member]["peer_receipts"] = {
                (c.receipt_time, c.amount) for other in family - {member} for c in credits[other] if c.receipt_time
            }
    for group in groups:
        owner = group.account or group.recipient
        contexts[owner].setdefault("order_groups", []).append(group)
        if group.recipient and group.recipient != owner:
            contexts[group.recipient]["linked_cash"] = (
                contexts[group.recipient].get("linked_cash", Decimal(0))
                + sum((c.amount for c in group.credits), Decimal(0))
            )
    for account, cash in credits.items():
        for c in cash:
            ctx = contexts[account]
            proposal = proposals.get(c)
            f, rate = proposal if proposal else (None, None)
            attributed = f is not None and claims[f] == 1 and (f.account == account or f not in local)
            if c.currency == "USDT":
                ctx["cash"].append({"time_ms": c.time, "amount": c.amount,
                                    "wallet_index": c.wallet_index,
                                    "own_fill": bool(attributed and f.account == account)})
            receipt = dict(recipient_account_id=account, recipient_label=ctx["recipient_label"],
                           amount=format(c.amount, "f"), currency=c.currency)
            if attributed:
                ctx["linked_cash"] = ctx.get("linked_cash", Decimal(0)) + c.amount
                if c in extra:
                    receipt["match_method"] = "split_order"
                elif c in corroborated:
                    receipt["match_method"] = "corroborated_rate"
                contexts[f.account]["paired"][f.key] = dict(
                    rebate_usd=c.amount, ratio=rate, commission_time=c.time // 1000,
                    role=f.role, fee=f.fee, attribution={**receipt, "source_basis": "matched", "time_ms": c.time},
                )
            elif c not in grouped:
                if c.source_id and c.receipt_time and c.receipt_uid and c.receipt_uid == uids[account] and not all_edges.get(c):
                    ctx.setdefault("unmatched_own_futures_ids", set()).add(c.source_id)
                ctx["unassigned_rebate_receipts"].append({**receipt, "time_ms": c.time, "source_basis": "unknown",
                                                          "source_type": "pu_rebate", "source_id": c.source_id})
    return contexts
