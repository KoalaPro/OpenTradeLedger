"""Bitget funding balance includes frozen units when the total is available."""
from decimal import Decimal

from opentradeledger.core.venue_primitives import dec


def funding_units(row) -> Decimal:
    if row.get("balance") not in (None, ""):
        return dec(row["balance"])
    return dec(row.get("available")) + dec(row.get("frozen"))
