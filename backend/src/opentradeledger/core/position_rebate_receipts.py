"""Match posted cash to scoped derivatives positions before calculating projected rebates."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS


@dataclass(frozen=True)
class RebateReceipt:
    id: str
    symbol: str
    order: str
    currency: str
    amount: Decimal
    time: int


def cash_receipt(ref, symbol, order, currency, amount, timestamp):
    value, when = reported_amount(amount), reported_amount(timestamp)
    if not ref or not currency or value is None or value <= 0 or when is None or not 0 < when < 253402214400000:
        return None
    return RebateReceipt(str(ref), str(symbol or "").upper(), str(order or ""), str(currency).upper(), value, int(when))


def unique_cash(rows):
    by_id = defaultdict(set)
    for row in rows:
        if row:
            by_id[row.id].add(row)
    return [next(iter(group)) for group in by_id.values() if len(group) == 1]


@dataclass
class RebateWindow:
    symbol: str
    start: int
    end: int
    entries: set[str]
    exits: set[str]


def match_receipts(windows, receipts):
    by_symbol = defaultdict(list)
    for index, window in enumerate(windows):
        by_symbol[window.symbol].append((index, window))
    matches = defaultdict(list)
    for cash in receipts:
        if cash.currency not in USD_CASH_ASSETS or not cash.symbol:
            continue
        candidates = []
        for index, window in by_symbol[cash.symbol]:
            if not window.start or cash.time < window.start - 5_000:
                continue
            if cash.order:
                entry = cash.order in window.entries
                exit_ = cash.order in window.exits
                if entry or exit_:
                    candidates.append((index, "entry" if entry and not exit_ else "exit" if exit_ and not entry else ""))
            elif window.end and cash.time <= window.end + 86_400_000:
                candidates.append((index, ""))
        if len(candidates) == 1:
            index, leg = candidates[0]
            matches[index].append((cash, leg))
    return matches


def rebate_state(settled, pending):
    if pending:
        return "PENDING"
    return "SETTLED" if settled else "NONE"
