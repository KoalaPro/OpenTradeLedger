"""Read each native Bitget wallet rebate once across funding and tax history."""

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from typing import Any

from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import norm_ms


def bitget_rebate_receipts(bills: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    # Scope is one Bitget account. Compare IDs, never just time and amount:
    # two distinct postings can have the same timestamp, currency and value.
    by_id = defaultdict(dict)
    conflicting = set()
    for row in bills:
        source = row.get("_source")
        if source == "v2_spot_tax":
            kind = str(row.get("spotTaxType") or "").strip().lower().replace(" ", "_")
        elif source == "v3_funding_fin":
            kind = str(row.get("type") or "").strip().lower()
        else:
            continue
        if kind != "rebate_rewards":
            continue
        bill_id = str(row.get("id") or "").strip()
        coin = str(row.get("coin") or "").strip().upper()
        amount = reported_amount(row.get("amount"))
        timestamp = reported_amount(row.get("ts"))
        if not bill_id or not coin or amount is None or amount < 0 or not timestamp:
            continue
        when = norm_ms(timestamp)
        if not 0 < when < 253402214400000:
            continue
        posting = (coin, when, amount)
        reports = by_id[bill_id]
        if source in reports and reports[source][0] != posting:
            conflicting.add(bill_id)
        reports[source] = (posting, row)

    for bill_id, reports in by_id.items():
        if bill_id in conflicting:
            continue
        tax = reports.get("v2_spot_tax")
        funding = reports.get("v3_funding_fin")
        if tax and funding:
            (coin, when, amount), _ = tax
            (fund_coin, fund_when, fund_amount), _ = funding
            # Funding truncates USDT to eight decimals. Keep the native tax
            # precision only when the two sources describe the same posting.
            same_amount = amount == fund_amount or (
                coin == "USDT" and fund_amount.as_tuple().exponent >= -8
                and 0 < amount - fund_amount < Decimal("0.00000001")
            )
            if (coin, when) != (fund_coin, fund_when) or not same_amount:
                continue
        posting, row = tax or funding
        if posting[2] > 0:
            yield row
