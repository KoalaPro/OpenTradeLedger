"""On-demand public lead portfolio performance, separate from the trade/alert loop."""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Callable

import httpx

BASE = "/bapi/futures/v1/public/future/copy-trade/lead-portfolio/"
PERIODS = (7, 30, 90, 180)


def number(value: Any) -> float:
    if isinstance(value, bool) or not math.isfinite(result := float(value)):
        raise ValueError("Invalid performance value")
    return result


def series(rows: list, metric: str, days: int) -> dict[int, float]:
    if not isinstance(rows, list) or not 1 <= len(rows) <= days + 1:
        raise ValueError("Invalid chart size")
    values = {}
    for row in rows:
        ts = int(row["dateTime"])
        if row["dataType"] != metric or not 10**12 <= ts < 10**13 or ts in values:
            raise ValueError("Invalid chart sample")
        values[ts] = number(row["value"])
    return values


async def fetch(client, pid: str, days: int, summary: bool, requests: asyncio.Semaphore) -> dict:
    async def read(path, **params):
        async with requests:
            response = await client._public_get(client.web_base_url + BASE + path, {
                "portfolioId": pid, "timeRange": f"{days}D", **params,
            })
        response.raise_for_status()
        body = response.json()
        if body.get("code") != "000000":
            raise ValueError("Performance unavailable")
        return body["data"]

    if summary:
        perf = await read("performance")
    else:
        # Wait for all reads before closing the shared client, including on errors.
        responses = await asyncio.gather(
            read("performance"), read("chart-data", dataType="ROI"), read("chart-data", dataType="PNL"),
            return_exceptions=True,
        )
        for response in responses:
            if isinstance(response, BaseException):
                raise response
        perf, roi_rows, pnl_rows = responses
    result = {"roi": number(perf["roi"]), "pnl": number(perf["pnl"]), "mdd": number(perf["mdd"])}
    if not summary:
        roi = series(roi_rows, "ROI", days)
        pnl = series(pnl_rows, "PNL", days)
        if roi.keys() != pnl.keys():
            raise ValueError("Unaligned samples")
        end = max(roi)
        if abs(result["roi"] - roi[end]) > 0.01 or abs(result["pnl"] - pnl[end]) > 0.01:
            raise ValueError("Chart and summary are from different snapshots")
        result["points"] = [[ts, roi[ts], pnl[ts]] for ts in sorted(roi)]
    return result


class PerformanceCache:
    def __init__(self, client_factory: Callable):
        self.client_factory = client_factory
        self.cache: dict[tuple[str, int, bool], tuple[float, dict]] = {}
        self.locks = [asyncio.Lock() for _ in range(16)]
        self.limit = asyncio.Semaphore(3)
        self.requests = asyncio.Semaphore(3)

    async def get(self, pid: str, days: int, summary: bool) -> dict:
        key = pid, days, summary
        expiry, hit = self.cache.get(key, (0, {}))
        if expiry > time.monotonic():
            return hit
        async with self.locks[hash((pid, days)) % len(self.locks)]:
            now = time.monotonic()
            expiry, old = self.cache.get(key, (0, {}))
            if expiry > now:
                return old
            try:
                async with self.limit:
                    client = self.client_factory()
                    try:
                        result = await asyncio.wait_for(fetch(client, pid, days, summary, self.requests), 18)
                    finally:
                        await client.aclose()
                result.update(stale=False, fetched_at_ms=int(time.time() * 1000))
                ttl = 600
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError, httpx.HTTPError, TimeoutError):
                result = {**old, "stale": True}
                ttl = 60
            if len(self.cache) >= 512:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = now + ttl, result
            if not summary and not result["stale"]:
                self.cache[pid, days, True] = now + ttl, {k: v for k, v in result.items() if k != "points"}
            return result
