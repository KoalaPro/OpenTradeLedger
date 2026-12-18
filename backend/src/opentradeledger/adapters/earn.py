"""Snapshot-only Earn balances. Never infer holdings or income from subscription flows."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping

from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, dec


def earn_totals(rows, asset: str, quantity: str, *, identity: str = "") -> dict[str, str]:
    """Aggregate distinct open positions. Interest, pending and locked subsets are not extra units."""
    totals = defaultdict(Decimal)
    seen = set()
    if not isinstance(rows, list):
        raise ValueError("Invalid Earn position list")
    for row in rows:
        if not isinstance(row, Mapping) or not row.get(asset) or row.get(quantity) in (None, ""):
            raise ValueError("Invalid Earn position")
        symbol = str(row[asset]).strip().upper()
        amount = dec(row[quantity])
        if not symbol or amount <= 0:
            continue
        if identity and row.get(identity):
            key = (symbol, str(row[identity]))
            if key in seen:
                continue
            seen.add(key)
        totals[symbol] += amount
    return {symbol: str(amount) for symbol, amount in totals.items()}


def earn_rows(snapshot: Mapping[str, Any], prices: Mapping[str, Any]):
    """Only for distinct Earn wallets. Platforms with aggregate totals use these rows for display only."""
    for symbol, amount in (snapshot.get("earn_balances") or {}).items():
        qty = dec(amount)
        if qty > 0:
            price = Decimal(1) if symbol in USD_CASH_ASSETS else max(Decimal(0), dec(prices.get(symbol)))
            yield symbol, float(qty), float(qty * price), "EARN"


def earn_equity(snapshot: Mapping[str, Any]) -> float:
    return sum(row[2] for row in earn_rows(snapshot, snapshot.get("tickers") or {}))


def merge_secondary_stock_wallets(holdings, raw_rows, prices):
    """A unified holding would otherwise hide its Funding/Earn units during stock exclusion."""
    by_symbol = {h["symbol"]: h for h in holdings}
    for symbol, qty, usd, wallet in raw_rows:
        if wallet not in {"FUNDING", "EARN"} or qty <= 0 or symbol not in by_symbol:
            continue
        holding = by_symbol[symbol]
        value = usd or qty * (prices.get(symbol) or holding["current_price_usd"])
        holding["shares"] = round(holding["shares"] + qty, 8)
        holding["market_value_usd"] = round(holding["market_value_usd"] + value, 2)
        # The cost basis supplied by the trading account covers only its own units.
        holding.update(avg_cost_usd=None, pnl_usd=None, pnl_pct=None)
