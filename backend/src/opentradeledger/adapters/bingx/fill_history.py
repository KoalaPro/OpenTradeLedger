"""Read and reconcile BingX capped order fills and paged execution details."""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

import httpx


DAY = 86_400_000
WEEK_WINDOW = 7 * DAY - 60_000
FILL_PATH = "/openApi/swap/v2/trade/allFillOrders"
DETAIL_PATH = "/openApi/swap/v2/trade/fillHistory"
ORDER_PATH = "/openApi/swap/v2/trade/allOrders"
REQUEST_ERRORS = (RuntimeError, ValueError, httpx.HTTPError)


def parse_bingx_ts_ms(raw: Any) -> int:
    if raw in (None, ""):
        return 0
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return 0
        return int(val) if val > 1e10 else int(round(val * 1000.0))
    s = str(raw).strip()
    if not s:
        return 0
    try:
        val = float(s)
        if val <= 0:
            return 0
        return int(val) if val > 1e10 else int(round(val * 1000.0))
    except ValueError:
        pass
    iso_s = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int(round(dt.timestamp() * 1000.0)))
    except ValueError:
        return 0


def fill_time(row: dict) -> int:
    return parse_bingx_ts_ms(row.get("filledTm") or row.get("filledTime") or row.get("time") or row.get("updateTime"))


def _amount(raw: Any) -> str:
    try:
        amount = Decimal(str(raw))
        # Store keys are stringified. Strip insignificant zeros without rounding.
        if not amount.is_finite():
            return str(raw)
        sign, digits, exponent = amount.as_tuple()
        coefficient = "".join(map(str, digits)).rstrip("0")
        if not coefficient:
            return "0"
        return f"{'-' if sign else ''}{coefficient}e{exponent + len(digits) - len(coefficient)}"
    except InvalidOperation:
        return str(raw)


def _execution(row: dict) -> tuple:
    # Both API shapes contain these fields even when the legacy shape lacks tradeId.
    return (str(row.get("symbol") or ""), str(row.get("orderId") or ""), fill_time(row),
            _amount(row.get("price")), _amount(row.get("qty", row.get("volume"))),
            _amount(row.get("commission", row.get("fee"))))


def _has_trade_id(row: dict) -> bool:
    return row.get("tradeId") not in ("", None)


def fill_key(row: dict) -> tuple:
    if _has_trade_id(row):
        return ("trade", str(row["tradeId"]))
    return ("anonymous", *_execution(row), row.get("_occurrence", 0))


def fill_sort_key(row: dict) -> tuple:
    tid = str(row.get("tradeId") or "")
    return (fill_time(row), int(tid) if tid.isdigit() else 0, tid, str(row.get("orderId") or ""), row.get("_occurrence", 0))


def _index_page(rows: list[dict]) -> dict[tuple, dict]:
    index = {}
    occurrences = Counter()
    for row in rows:
        if not _has_trade_id(row):
            signature = _execution(row)
            occurrence = occurrences[signature]
            if occurrence:
                row = {**row, "_occurrence": occurrence}
            occurrences[signature] += 1
        index[fill_key(row)] = row
    return index


def reconcile_fills(rows) -> list[dict]:
    # An identified detail supersedes one matching anonymous execution, preserving
    # multiple identical fills for the same order and millisecond.
    identified = Counter(_execution(r) for r in rows if _has_trade_id(r))
    return sorted((r for r in rows if _has_trade_id(r) or
                   r.get("_occurrence", 0) >= identified[_execution(r)]), key=fill_sort_key)


def _page(data: Any, *keys: str) -> list[dict]:
    raw = data
    if isinstance(data, dict):
        raw = next((data[k] for k in keys if isinstance(data.get(k), list)), None)
    if not isinstance(raw, list) or any(not isinstance(r, dict) for r in raw):
        raise ValueError("Unexpected BingX history page")
    return raw


def _saturated(rows: list[dict]) -> bool:
    # The documented cap is 512. Some deployed API versions return at most 500.
    return len(rows) == 500 or len(rows) >= 512


class IncompleteFills(RuntimeError):
    def __init__(self, rows: list[dict], gaps: list[dict]):
        super().__init__(gaps[0]["warning"])
        self.rows, self.gaps = rows, gaps


class FillRateLimit(Exception):
    """The historical read remained throttled after a bounded retry."""


class FillHistory:
    def __init__(self, request: Callable[..., Awaitable[Any]], now: int):
        self.request = request
        self.now = now
        self.send_limit = True
        self.rows: dict[tuple, dict] = {}
        self.gaps: list[dict] = []

    async def _get(self, path: str, params: dict) -> Any:
        for attempt in range(2):
            try:
                return await self.request("GET", path, params)
            except RuntimeError as exc:
                if not any(code in str(exc) for code in ("HTTP 429", "code=100410", "code=429")):
                    raise
                if attempt:
                    raise FillRateLimit("rate limit persisted after retry") from exc
                await asyncio.sleep(1)

    def result(self) -> list[dict]:
        return reconcile_fills(self.rows.values())

    def _gap(self, start: int, end: int, reason: str, count: int = 0) -> None:
        self.gaps.append({"start": start, "end": end, "known": count,
                          "warning": f"fills: BingX history incomplete [{start}, {end}]: {reason}"})

    async def _legacy_page(self, lo: int, hi: int, filters: dict) -> list[dict]:
        params = {"tradingUnit": "COIN", "startTs": lo, "endTs": hi, **filters}
        if self.send_limit:
            params["limit"] = 512
        try:
            raw = await self._get(FILL_PATH, params)
        except RuntimeError as exc:
            if not self.send_limit or "100400" not in str(exc) or "limit" not in str(exc).lower():
                raise
            self.send_limit = False
            del params["limit"]
            raw = await self._get(FILL_PATH, params)
        return _page(raw, "fill_orders")

    async def _legacy(self, lo: int, hi: int, **filters) -> list[dict]:
        # Accommodate both (start, end] and [start, end]. A saturated inclusive
        # page containing the padding millisecond must be read again without it.
        pad = max(0, lo - 1)
        rows = await self._legacy_page(pad, hi, filters)
        if pad < lo and any(fill_time(r) == pad for r in rows):
            if _saturated(rows):
                return await self._legacy_page(lo, hi, filters)
            return [r for r in rows if fill_time(r) != pad]
        return rows

    async def _details(self, ts: int, seed: list[dict], **filters) -> bool:
        size, index = 1000, 1
        total = None
        items: dict[tuple, dict] = {}
        while True:
            raw = await self._get(DETAIL_PATH, {
                "startTs": ts - 1, "endTs": ts, "pageIndex": index, "pageSize": size, **filters,
            })
            rows = _page(raw, "fill_history_orders", "fill_orders")
            if any(fill_time(r) != ts or not _has_trade_id(r) or
                   any(str(r.get(k)) != str(v) for k, v in filters.items()) for r in rows):
                return False
            old_count = len(items)
            for row in rows:
                row = dict(row)
                if "filledTime" in row:
                    row.setdefault("filledTm", row["filledTime"])
                if "realisedPNL" in row:
                    row.setdefault("realizedPnl", row["realisedPNL"])
                key = fill_key(row)
                items[key] = row
                self.rows[key] = row
            if isinstance(raw, dict) and raw.get("total") is not None:
                reported = int(raw["total"])
                if total is not None and reported != total:
                    return False
                total = reported
            if rows and len(items) == old_count:
                return False
            if total is not None:
                if len(items) > total or (not rows and len(items) < total):
                    return False
                if len(items) == total:
                    break
            elif len(rows) < size and len(rows) not in (500, 512):
                if not rows and len(items) in (500, 512, 1000):
                    return False
                break
            index += 1

        if not items or any(fill_key(r) not in items for r in seed if _has_trade_id(r)):
            return False
        return Counter(_execution(r) for r in seed) <= Counter(_execution(r) for r in items.values())

    async def _order_ids(self, lo: int, hi: int, ts: int, by_symbol: dict) -> None:
        cursor = 0
        while True:
            # With no orderId the default page contains the latest orders. Start
            # before the first positive id to walk subsequent orders in the range.
            raw = await self._get(ORDER_PATH, {
                "startTime": lo, "endTime": hi, "limit": 1000, "orderId": cursor,
            })
            page = _page(raw, "orders")
            for row in page:
                updated = parse_bingx_ts_ms(row.get("updateTime"))
                terminal = row.get("status") in {"FILLED", "CANCELED", "CANCELLED", "FAILED"}
                if terminal and updated and updated < ts:
                    continue
                if row.get("symbol") and row.get("orderId") not in (None, ""):
                    by_symbol[str(row["symbol"])].add(str(row["orderId"]))
            if len(page) < 1000:
                break
            ids = [int(str(r["orderId"])) for r in page if str(r.get("orderId")).isdigit()]
            if not ids or max(ids) <= cursor:
                break
            cursor = max(ids)

    async def _recover_ms(self, ts: int, seed: list[dict]) -> None:
        try:
            if await self._details(ts, seed):
                return
        except REQUEST_ERRORS:
            pass
        orders = defaultdict(set)
        # A resting order may have been placed well before its execution.
        end, floor = ts, max(self.now - 93 * DAY, 0)
        while end >= floor:
            start = max(floor, end - WEEK_WINDOW)
            try:
                await self._order_ids(start, end, ts, orders)
            except REQUEST_ERRORS:
                break
            end = start - 1
        for row in seed:
            if row.get("symbol") and row.get("orderId") not in ("", None):
                orders.setdefault(str(row["symbol"]), set()).add(str(row["orderId"]))
        for symbol, order_ids in sorted(orders.items()):
            sym_seed = [r for r in seed if r.get("symbol") == symbol]
            try:
                if await self._details(ts, sym_seed, symbol=symbol):
                    continue
            except REQUEST_ERRORS:
                pass
            try:
                sym_rows = await self._legacy(ts, ts, symbol=symbol)
                valid = [r for r in sym_rows if r.get("symbol") == symbol and fill_time(r) == ts]
                self.rows.update(_index_page(valid))
                if (valid and not _saturated(sym_rows) and len(valid) == len(sym_rows)
                        and Counter(_execution(r) for r in sym_seed) <= Counter(_execution(r) for r in valid)):
                    continue
                order_ids.update(str(r["orderId"]) for r in valid if r.get("orderId") not in (None, ""))
            except REQUEST_ERRORS:
                pass
            for oid in sorted(order_ids):
                try:
                    rows = await self._legacy(ts, ts, orderId=oid)
                except REQUEST_ERRORS:
                    break
                valid = [r for r in rows if str(r.get("orderId")) == oid and fill_time(r) == ts]
                self.rows.update(_index_page(valid))
                if len(valid) != len(rows):
                    break  # Server ignored the order filter.
        known = sum(fill_time(r) == ts for r in self.result())
        self._gap(ts, ts, "capped fill page; account-wide execution count could not be verified", known)

    async def _window(self, start: int, end: int) -> bool:
        pending = [(start, end)]
        had_rows = False
        while pending:
            lo, hi = pending.pop()
            page = await self._legacy(lo, hi)
            rows = [r for r in page if lo <= fill_time(r) <= hi]
            self.rows.update(_index_page(rows))
            had_rows |= bool(rows)
            if len(rows) != len(page):
                self._gap(lo, hi, "exchange returned fills outside its requested window")
                continue
            if not _saturated(rows):
                continue
            times = [fill_time(r) for r in rows]
            low, high = min(times), max(times)
            if low == high:
                try:
                    await self._recover_ms(low, rows)
                except FillRateLimit:
                    known = sum(fill_time(r) == low for r in self.result())
                    self._gap(low, low, "rate limit interrupted the capped fill page", known)
                    raise
                if low > lo:
                    pending.append((lo, low - 1))
                if high < hi:
                    pending.append((high + 1, hi))
            else:
                # Split both halves even when the venue returns ascending or unsorted pages.
                mid = (low + high) // 2
                pending.extend(((lo, mid), (mid + 1, hi)))
        return had_rows

    async def scan(self, since: int, max_windows: int, empty_limit: int, hint: int) -> None:
        end, empty = self.now, 0
        cap = max(1, int(max_windows))
        floor = max(since, self.now - cap * (WEEK_WINDOW + 1) + 1, 0)
        for _ in range(cap):
            if end < floor:
                break
            start = max(floor, end - WEEK_WINDOW)
            try:
                had_rows = await self._window(start, end)
            except (*REQUEST_ERRORS, FillRateLimit) as exc:
                # Full scans also probe beyond the published retention when there
                # is older activity. A failed speculative probe must not create
                # an unrepairable year-long gap on an otherwise empty account.
                retry_floor = floor if since else max(floor, min(hint or self.now, self.now - 93 * DAY))
                self._gap(min(retry_floor, start), end, f"fill request failed ({type(exc).__name__})")
                break
            empty = 0 if had_rows else empty + 1
            if not since and empty_limit > 0 and empty >= empty_limit and not (hint and start > hint):
                break
            end = start - 1
