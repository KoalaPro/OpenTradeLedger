"""USD valuation of settled fiat orders using evidence from the order or its date."""

from decimal import Decimal

from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, dec, f2


def fiat_order_usd(
    asset: str,
    quantity: Decimal,
    *,
    fiat_currency: str = "",
    fiat_total: object = None,
    fiat_unit_price: object = None,
    historical_asset_price: object = None,
) -> Decimal | None:
    if fiat_currency.upper() in USD_CASH_ASSETS:
        total = dec(fiat_total)
        if total > 0:
            return total.copy_sign(quantity)
        unit_price = dec(fiat_unit_price)
        if unit_price > 0:
            return quantity * unit_price
    if asset.upper() in USD_CASH_ASSETS:
        return quantity
    usd_price = dec(historical_asset_price)
    return quantity * usd_price if usd_price > 0 else None


def reported_fiat_buys(total: Decimal, incomplete: bool) -> float | None:
    return f2(total, 2) if total > 0 or not incomplete else None
