"""Gate ordinary stock account instruments and their native trading currencies."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from opentradeledger.adapters.stock_channels import US_EQUITY_TICKERS
from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import dec, f2


MARKETS = {
    "US": ("US Equity", "美股正股"),
    "HK": ("HK Equity", "港股正股"),
    "KR": ("Korean Equity", "韩股正股"),
    "JP": ("Japanese Equity", "日股正股"),
}


def stock_market(row):
    code = str(row.get("exchange") or "").strip().upper()
    return code if code in MARKETS else ""


def position_market(row):
    market = stock_market(row)
    # Before Gate returned exchange tags, known US tickers used USD fields.
    if (not row.get("exchange") and str(row.get("symbol") or "").upper() in US_EQUITY_TICKERS
            and str(row.get("quote_currency") or "USD").upper() == "USD"):
        return "US"
    return market


def order_id(row):
    return str(row.get("order_id") or row.get("id") or "").strip()


def deal_key(row):
    # id is Gate's primary key; older payloads can have only the trade ID.
    if row.get("id") not in (None, ""):
        return str(row["id"])
    if row.get("deal_id") not in (None, ""):
        return f"order:{row.get('order_id')}:deal:{row['deal_id']}"
    return ""


def receipt_market(row, orders):
    detail = row.get("detail")
    detail = detail if isinstance(detail, Mapping) else {}
    market = stock_market(row) or stock_market(detail)
    if market:
        return market
    order = orders.get(str(detail.get("order_id") or row.get("order_id") or ""))
    if order and order.get("symbol") and order["symbol"] == row.get("symbol"):
        return stock_market(order)
    return ""


def currency_code(raw, market):
    currency = str(raw or "").strip().upper()
    # The Gate ordinary-stock catalog uses "K" for Korean won on KR instruments.
    return "KRW" if market == "KR" and currency == "K" else currency


def receipt_unit(row, market):
    unit = row.get("unit_text") or row.get("asset") or ""
    return "KRW" if market == "KR" and str(unit).strip().upper() == "K" else unit


def deal_metadata(deal, order):
    # A receipt's order can supply fields omitted by Gate's deal schema.
    # Check instrument identity before inheriting its currency or FX rate.
    if not order:
        return dict(deal)
    for field in ("symbol", "exchange", "quote_currency"):
        left, right = deal.get(field), order.get(field)
        if left and right and str(left).upper() != str(right).upper():
            return dict(deal)
    row = dict(deal)
    for field in ("symbol", "exchange", "quote_currency", "fx_rate", "side"):
        if row.get(field) in (None, "") and order.get(field) not in (None, ""):
            row[field] = order[field]
    return row


def quote_and_rate(row):
    currency = currency_code(row.get("quote_currency"), stock_market(row))
    # APIv4 defines fx_rate as quote currency to USD. A listing market alone
    # does not specify which currency an instrument trades in.
    rate = Decimal(1) if currency == "USD" else reported_amount(row.get("fx_rate"))
    return currency, (rate if rate is not None and rate > 0 else None)


def holding(row: Mapping[str, Any], meta):
    volume = dec(row.get("volume") or row.get("amount"))
    symbol = str(row.get("symbol") or "").strip().upper()
    if volume <= 0 or not symbol:
        return None
    market = position_market(row)
    channel, channel_zh = MARKETS.get(market, ("Stock Equity", "股票正股"))
    currency, rate = quote_and_rate(row)
    if not currency and not row.get("exchange") and market == "US":
        # Legacy snapshots of known US tickers predate the explicit currency field.
        currency, rate = "USD", Decimal(1)

    def amount(key, legacy_key):
        raw = row.get(key)
        return reported_amount(row.get(legacy_key) if raw in (None, "") else raw)

    cost = amount("avg_cost_price", "cost_price")
    pnl = amount("position_pnl", "profit")
    pct = amount("pnl_rate", "profit_rate")
    last = reported_amount(row.get("last_price"))
    market_value = reported_amount(row.get("market_value"))
    if market_value is None:
        # Preserve Gate's reported position P&L and the historical ledger's
        # valuation. The individually quoted last price may already be rounded.
        if cost is not None and pnl is not None:
            market_value = cost * volume + pnl
        elif last is not None:
            market_value = last * volume
    if last is None and market_value is not None:
        last = market_value / volume

    def usd(value):
        return f2(value * rate, 2) if value is not None and rate is not None else None

    return {
        "venue_id": "gate", "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
        "symbol": symbol, "name": row.get("symbol_desc") or row.get("name")
        or (US_EQUITY_TICKERS.get(symbol) if market == "US" else None) or symbol,
        "channel": channel, "channel_zh": channel_zh, **({"stock_market": market} if market else {}),
        "quote_currency": currency or None, "shares": f2(volume, 6),
        "avg_cost_native": float(cost) if cost is not None else None,
        "current_price_native": float(last) if last is not None else None,
        "market_value_native": float(market_value) if market_value is not None else None,
        "pnl_native": float(pnl) if pnl is not None else None,
        "avg_cost_usd": usd(cost), "current_price_usd": usd(last),
        "market_value_usd": usd(market_value), "pnl_usd": usd(pnl),
        "pnl_pct": f2(pct, 2) if pct is not None else None,
    }
