"""Read-only reconciliation of received rebates against closed-trade evidence."""

from collections import defaultdict
from decimal import Decimal

from opentradeledger.core.venue_primitives import dec

# These adapters allocate a single stablecoin pool in USD. Keep all other
# currencies separate, including BNB and the native Gate/Binance USD assets.
_STABLE_POOLS = {"htx", "kucoin", "bingx"}
_PRICED_POOLS = {"bitget", "mexc"}
_LINKS = {"receipt", "matched", "position_window", "order_matched"}


def _review_reason(trade):
    if trade.get("rebate_basis") in ("estimate", "fee_offset") or dec(trade.get("pending_rebate_usd")) > 0:
        return None
    origins = trade.get("rebate_attributions") or []
    if trade.get("rebate_status") == "PENDING" and not dec(trade.get("settled_rebate_usd")):
        return None
    if any(o.get("source_basis") == "unknown" and dec(o.get("amount")) > 0 for o in origins):
        return "unverified"
    if not origins and dec(trade.get("settled_rebate_usd")) > 0 and not dec(trade.get("account_allocated_rebate_usd")):
        return "unverified"
    if dec(trade.get("account_allocated_rebate_usd")) or not origins:
        return None
    # A large discrepancy is a prompt to review comparable legs, never a
    # substitute for a missing receipt. Do not compare maker with taker.
    entry, exit_leg = trade.get("entry_leg") or {}, trade.get("exit_leg") or {}
    if entry.get("role") not in ("MAKER", "TAKER") or entry["role"] != exit_leg.get("role"):
        return None
    if not any(o.get("source_basis") in ("matched", "order_matched", "position_window") for o in origins):
        return None
    fees = [dec(leg.get("gross_fee_usd")) for leg in (entry, exit_leg)]
    if min(fees) <= 0:
        return None
    rates = [dec(leg.get("rebate_usd")) / fee for leg, fee in zip((entry, exit_leg), fees)]
    if max(rates) >= Decimal("0.10") and min(rates) * 10 <= max(rates):
        return "leg_gap"
    return None


def _money(amount):
    return format(amount.normalize(), "f") if amount else "0"


def audit_rebates(entries, venue_filter, incomplete=()):
    """Count wallet cash once, including when a different account traded.

    Work on the full ledger before applying the receiving-account filter. This
    view never feeds equity, principal, cash flows, or the underlying trades' PnL.
    """
    linked = defaultdict(lambda: defaultdict(Decimal))
    allocated = defaultdict(Decimal)
    reviews = defaultdict(int)
    for _, bundle in entries:
        for trade in bundle.trades:
            reason = _review_reason(trade)
            if reason:
                trade["rebate_review"] = reason
                reviews[bundle.venue_id] += 1
            allocated[bundle.venue_id] += dec(trade.get("account_allocated_rebate_usd"))
            for origin in trade.get("rebate_attributions") or []:
                if (origin.get("source_basis") not in _LINKS or origin.get("fill_fee")
                        or origin.get("valuation") == "usd_equivalent"):
                    continue  # Fee credits are already present in the execution.
                owner = origin.get("recipient_account_id")
                if owner and origin.get("currency"):
                    linked[owner][origin["currency"]] += dec(origin.get("amount"))

    rows = []
    for adapter, bundle in entries:
        owner = bundle.venue_id
        if venue_filter not in ("", "all", owner):
            continue
        venue = adapter.meta.venue_id
        cash = defaultdict(Decimal)
        for asset, amount in bundle.fee_context.get("_rebate_cash", {}).items():
            if venue in _STABLE_POOLS and asset in {"USD", "USDC", "USDT"}:
                asset = "USD"
            if dec(amount) > 0:
                cash[asset] += dec(amount)
        pool = "USDT" if venue == "easicoin" else "USD"
        currencies = set(cash) | set(linked[owner])
        exact_share = bundle.fee_context.get("_allocated_cash", allocated[owner])
        if exact_share or allocated[owner]:
            currencies.add(pool)
        # Raw pool receipts have no execution ID. Summing that list again as
        # unassigned would double count every amount already spread over trades.
        unmatched = defaultdict(Decimal)
        for receipt in bundle.fee_context.get("unassigned_rebate_receipts", []):
            if not receipt.get("fill_fee") and receipt.get("currency"):
                unmatched[receipt["currency"]] += dec(receipt.get("amount"))
        amounts = []
        for asset in sorted(currencies):
            paid, matched = cash[asset], linked[owner][asset]
            share = exact_share if asset == pool else Decimal(0)
            # Gate may already have linked the receipt to an execution whose
            # position is still open. Include it once, outside closed-trade PnL.
            executions = bundle.fee_context.get("_linked_cash", {}).get(asset, matched)
            outside_closed = max(executions - matched, Decimal(0))
            other_products = bundle.fee_context.get("_other_rebate_cash", {}).get(asset, Decimal(0))
            remaining = paid - matched - outside_closed - share - other_products
            mismatch = executions < matched or (
                asset == pool and abs(share - allocated[owner]) > abs(share) * Decimal("1e-15"))
            # Only absorb float conversion noise in derived shares, never a
            # rounded-away native receipt.
            if share and "_allocated_cash" not in bundle.fee_context and abs(remaining) <= abs(paid) * Decimal("1e-15"):
                share += remaining
                remaining = Decimal(0)
            pooled = (venue in _PRICED_POOLS or venue == "easicoin"
                      or (venue in _STABLE_POOLS and asset == "USD"))
            amounts.append(dict(currency=asset, received=_money(paid), linked=_money(matched),
                                outside_closed=_money(outside_closed), other_products=_money(other_products),
                                allocated=_money(share),
                                unassigned=_money(max(remaining, 0)),
                                excess=_money(max(-remaining, 0)),
                                review=mismatch or remaining < 0 or (not pooled and unmatched[asset] != remaining)))
        rows.append(dict(venue_id=owner, amounts=amounts, review_count=reviews[owner],
                         incomplete=owner in incomplete or bundle.fee_context.get("_rebate_conflicts", False)))
    return rows
