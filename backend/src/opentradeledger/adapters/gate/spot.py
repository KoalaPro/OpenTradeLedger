"""Gate spot units, Earn overlap and wallet valuation shared by sync and reporting."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, dec

ZERO = Decimal(0)


@dataclass(frozen=True)
class Balance:
    qty: Decimal
    funding: Decimal
    wallet: str
    usd: Decimal


def balances(unified, spot_accounts, earn_lends=None) -> dict[str, Balance]:
    # Classic spot and unified accounts can expose the same coins. Read one source per coin.
    rows = unified.get("balances")
    if not isinstance(rows, Mapping):
        rows = {}
    result = {}
    for symbol, row in rows.items():
        if not isinstance(row, Mapping):
            continue
        equity = dec(row.get("equity"))
        funding = max(ZERO, dec(row.get("funding")))
        if equity == 0 and not dec(row.get("total_liab")):
            locked = dec(row.get("freeze")) or dec(row.get("locked"))
            equity = dec(row.get("available")) + locked + funding
        qty = max(ZERO, equity)
        result[str(symbol).upper()] = Balance(qty, min(qty, funding), "UNIFIED", dec(row.get("equity_usd")))
    spot = {}
    for row in spot_accounts or ():
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("currency") or "").upper()
        if symbol:
            spot[symbol] = dec(row.get("available")) + dec(row.get("locked"))
            result.setdefault(symbol, Balance(spot[symbol], ZERO, "SPOT", ZERO))
    # Without Earn collateral, the lending endpoint is separate from available/locked.
    # Its amount includes lent/frozen portions. Never add those fields a second time.
    for symbol, amount in (earn_lends or {}).items():
        coin = result.get(symbol, Balance(ZERO, ZERO, "SPOT", ZERO))
        raw = rows.get(symbol) or {}
        if coin.funding or dec(raw.get("total_liab")) or dec(raw.get("equity")) < 0:
            continue
        funding = dec(amount)
        if funding <= 0:
            continue
        free = spot.get(symbol, dec(raw.get("available")) + (dec(raw.get("freeze")) or dec(raw.get("locked"))))
        qty = max(coin.qty, free + funding)
        result[symbol] = Balance(qty, min(funding, qty), coin.wallet, coin.usd if qty == coin.qty else ZERO)
    return {symbol: row for symbol, row in result.items() if row.qty > 0}


def spot_balances(live):
    return balances(live.get("unified") or {}, live.get("spot_accounts"), live.get("earn_lends"))


def spot_prices(live, coins) -> dict[str, Decimal]:
    tickers = (live.get("spot_stock_bundle") or {}).get("tickers") or {}
    prices = {str(s).upper(): price for s, p in tickers.items() if (price := dec(p)) > 0}
    for symbol, coin in coins.items():
        if coin.usd > 0:
            prices.setdefault(symbol, coin.usd / coin.qty)
        elif symbol in USD_CASH_ASSETS:
            prices.setdefault(symbol, Decimal(1))
    return prices


@dataclass(frozen=True)
class WalletAmounts:
    total: Decimal
    unified: Decimal
    usdt_savings: Decimal
    reserved_finance: Decimal


def wallet_amounts(live: Mapping[str, Any], quant: Decimal, stocks: Decimal) -> WalletAmounts:
    """Use reported total first. Unified equity already includes collateralized Earn."""
    wt = live.get("wallet_total") or {}
    details = wt.get("details") or {}
    uni = live.get("unified") or {}
    coins = spot_balances(live)
    prices = spot_prices(live, coins)
    unified = dec(uni.get("unified_account_total_equity") or uni.get("total_equity_usd"))
    finance = dec((details.get("finance") or {}).get("amount"))
    non_usdt = {s: b for s, b in coins.items() if s != "USDT" and b.funding > 0}
    funded_value = sum((b.funding * prices.get(s, ZERO) for s, b in non_usdt.items()), ZERO)
    rows = uni.get("balances")
    cash = rows.get("USDT") if isinstance(rows, Mapping) else None
    cash_funding = dec(cash.get("funding")) if isinstance(cash, Mapping) else ZERO
    # The USDT lending journal must never recognize stock or crypto principal as interest.
    if live.get("earn_lends"):
        savings = dec(live["earn_lends"].get("USDT"))
    elif cash_funding > 0 or (non_usdt and isinstance(cash, Mapping) and cash.get("funding") is not None):
        savings = cash_funding
    elif any(str(w).startswith("earn_lends:") for w in live.get("_warnings") or []):
        savings = ZERO
    elif all(s in prices for s in non_usdt):
        savings = max(ZERO, finance - funded_value)
    else:
        savings = ZERO

    spot = (details.get("spot") or {}).get("amount")
    if unified <= 0 and spot is not None:
        # Separate wallet subtotals exclude Earn. Never add finance again below.
        unified = dec(spot) + finance
        extra = ZERO
    elif unified <= 0:
        unified = sum((b.usd if b.usd > 0 else b.qty * prices.get(s, ZERO) for s, b in coins.items()), ZERO)
        extra = ZERO if live.get("earn_lends") else max(ZERO, savings - cash_funding)
    elif live.get("earn_lends"):
        # Only the units missing from unified equity can increase the fallback total.
        original = balances(uni, [])
        for symbol, coin in coins.items():
            if coin.funding:
                previous = original[symbol].qty if symbol in original else ZERO
                unified += max(ZERO, coin.qty - previous) * prices.get(symbol, ZERO)
        extra = ZERO
    else:
        extra = max(ZERO, savings - cash_funding)
    reported = (wt.get("total") or {}).get("amount")
    if reported is not None:
        total = dec(reported)
    else:
        fa = live.get("futures_account") or {}
        futures = (dec(fa["total"]) + dec(fa.get("unrealised_pnl"))
                   if fa.get("total") is not None else dec(fa.get("available")))
        total = max(unified, futures) + quant + stocks + extra
    return WalletAmounts(total, unified, savings, max(savings, cash_funding))
