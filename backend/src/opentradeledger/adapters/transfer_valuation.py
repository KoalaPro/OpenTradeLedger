"""Value historical funds at the last completed one-minute USDT spot candle."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

import httpx

from opentradeledger.core.store import VenueDataScope
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, dec, norm_ms

PRICE_KEY = "transfer_minute_closes"
_RETRY_KEY = "transfer_price_retry_after"
_MINUTE = 60_000


def _minute(timestamp: Any) -> int:
    return norm_ms(timestamp) // _MINUTE * _MINUTE - _MINUTE


def transfer_usd(asset: str, quantity: Decimal, timestamp: Any, prices: Mapping[str, Any]) -> Decimal | None:
    coin = asset.strip().upper()
    if not quantity or coin in USD_CASH_ASSETS:
        return quantity
    price = dec(prices.get(f"{coin}:{_minute(timestamp)}"))
    return quantity * price if price > 0 else None


async def update_transfer_prices(
    scope: VenueDataScope,
    points: Iterable[tuple[str, Any]],
    fetch_close: Callable[[str, int], Awaitable[str | None]],
    now_s: int,
) -> None:
    wanted = set()
    for asset, timestamp in points:
        coin = asset.strip().upper()
        opened = _minute(timestamp)
        if coin and coin not in USD_CASH_ASSETS and 0 < opened <= now_s * 1000 - _MINUTE:
            wanted.add((coin, opened))
    if not wanted:
        return
    prices = scope.get_kv(PRICE_KEY, {})
    retries = scope.get_kv(_RETRY_KEY, {})
    due = []
    for coin, opened in wanted:
        key = f"{coin}:{opened}"
        retry_after = retries.get(key, 0)
        if dec(prices.get(key)) <= 0 and retry_after <= now_s:
            due.append((retry_after, opened, coin, key))

    found = {}
    missed = {}
    # Read untouched candles first so that an unavailable pair cannot starve old flows.
    for _, opened, coin, key in sorted(due)[:12]:
        try:
            price = dec(await fetch_close(coin, opened))
        except (httpx.HTTPError, TimeoutError, RuntimeError):
            # A transport or service failure can affect every pair. Retry later.
            missed[key] = now_s + 300
            break
        if price > 0:
            found[key] = str(price)
        else:
            missed[key] = now_s + 3600
    if found:
        with scope.edit_kv_dict(PRICE_KEY) as saved:
            for key, price in found.items():
                if dec(saved.get(key)) <= 0:
                    saved[key] = price
    if missed or any(key in retries for key in found):
        with scope.edit_kv_dict(_RETRY_KEY) as saved:
            saved.update(missed)
            for key in found:
                saved.pop(key, None)
