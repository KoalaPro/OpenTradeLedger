from __future__ import annotations

import asyncio
import time
from typing import Any, Optional, Sequence

import httpx

from opentradeledger.adapters.gate.stock_flows import token_pair, transaction_key
from opentradeledger.adapters.gate.stock_markets import deal_key, deal_metadata, order_id
from opentradeledger.adapters.gate.transport import (
    _MISSING,
    WINDOW_DAYS_SEC,
    GateApiHttpError,
    GateTransport,
    _is_fatal_gate_error,
    logger,
)
from opentradeledger.core.venue_primitives import dec


class GateHistory(GateTransport):
    """Page through exchange history using the authenticated transport."""

    async def _safe_get(
        self,
        subpath: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        default: Any = None,
        signed: bool = True,
        field_name: str = "",
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> Any:
        try:
            return await self.raw_get(subpath, query_params, signed=signed)
        except Exception as exc:
            if _is_fatal_gate_error(exc):
                raise
            # An unopened Unified account is an authoritative classic-mode response.
            # A generic permission denial must still retain the previous snapshot and warn.
            if (field_name == "unified" and subpath == "/unified/accounts" and not query_params
                    and isinstance(exc, GateApiHttpError) and exc.status_code == 403
                    and isinstance(exc.detail, dict) and exc.detail.get("label") == "REQUEST_FORBIDDEN"
                    and str(exc.detail.get("message", "")).strip().lower() == "please open the unified account"):
                return {"mode": "classic", "balances": {}}
            logger.debug("Optional Gate GET %s skipped: %s", subpath, exc)
            if warnings is not None:
                warnings.append(f"{field_name or subpath}: {exc}")
            if failed_fields is not None and field_name and field_name not in failed_fields:
                failed_fields.append(field_name)
            return default

    # ── Sliding-Window Historical Backfill & Incremental Pulls ─────────────────

    def _iter_windows(self, since_sec: int, until_sec: Optional[int] = None) -> list[tuple[int, int]]:
        end = int(until_sec if until_sec is not None else self._clock_sec())
        start_floor = max(0, int(since_sec))
        windows: list[tuple[int, int]] = []
        cursor = end
        while cursor > start_floor:
            w_from = max(start_floor, cursor - WINDOW_DAYS_SEC)
            windows.append((w_from, cursor))
            cursor = w_from
        return windows

    async def _paginate_futures_window_list(
        self,
        subpath: str,
        *,
        since_sec: int,
        extra_params: Sequence[tuple[str, str | int]] = (),
        max_empty_windows: int | None = 3,
        warnings: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_count = 0
            seen_ids: set[str] = set()
            while True:
                params: list[tuple[str, Optional[str | int]]] = [
                    *extra_params,
                    ("from", w_from),
                    ("to", w_to),
                    ("limit", 100),
                    ("offset", offset),
                ]
                rows = await self._safe_get(subpath, params, default=None, warnings=warnings)
                if not isinstance(rows, list):
                    if warnings is not None:
                        if not warnings:
                            warnings.append(f"{subpath}: missing order history list")
                        return results
                    break
                if not rows:
                    break
                if warnings is not None:
                    ids = {str(r.get("id") or "") for r in rows if isinstance(r, dict)}
                    if "" in ids or not ids - seen_ids:
                        warnings.append(f"{subpath}: missing order ID or repeated page")
                        return results
                    seen_ids.update(ids)
                results.extend(rows)
                window_count += len(rows)
                if len(rows) < 100:
                    break
                offset += 100
            if window_count == 0:
                empty_streak += 1
                if max_empty_windows is not None and empty_streak >= max_empty_windows:
                    break
            else:
                empty_streak = 0
        return results

    async def fetch_futures_closes(self, *, since_sec: int) -> list[dict[str, Any]]:
        rows = await self._paginate_futures_window_list(
            "/futures/usdt/position_close", since_sec=since_sec
        )
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = f"{r.get('contract')}_{r.get('first_open_time')}_{r.get('time')}_{r.get('side')}"
            dedup[key] = r
        return sorted(dedup.values(), key=lambda x: float(x.get("time") or 0), reverse=True)

    async def fetch_futures_trades(self, *, since_sec: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_count = 0
            while True:
                rows = await self._safe_get(
                    "/futures/usdt/my_trades_timerange",
                    [("from", w_from), ("to", w_to), ("limit", 500), ("offset", offset)],
                    default=[],
                )
                if not isinstance(rows, list) or not rows:
                    break
                results.extend(rows)
                window_count += len(rows)
                if len(rows) < 500:
                    break
                offset += 500
            if window_count == 0:
                empty_streak += 1
                if empty_streak >= 3:
                    break
            else:
                empty_streak = 0

        if not results:
            results = await self._paginate_futures_window_list(
                "/futures/usdt/my_trades", since_sec=since_sec
            )

        dedup: dict[str, dict[str, Any]] = {}
        for r in results:
            tid = str(r.get("id") or r.get("trade_id") or f"{r.get('order_id')}_{r.get('create_time')}_{r.get('size')}")
            dedup[tid] = {**r, "id": tid}
        return sorted(dedup.values(), key=lambda x: float(x.get("create_time") or 0), reverse=True)

    async def fetch_futures_finished_orders(self, *, since_sec: int) -> list[dict[str, Any]]:
        self.finished_order_warnings: list[str] = []
        since_sec = max(since_sec, int(self._clock_sec()) - 180 * 86400 + 60)
        rows = await self._paginate_futures_window_list(
            "/futures/usdt/orders_timerange", since_sec=since_sec,
            max_empty_windows=None, warnings=self.finished_order_warnings,
        )
        if self.finished_order_warnings:
            recent = await self._safe_get("/futures/usdt/orders", [("status", "finished"), ("limit", 100)], default=[])
            if isinstance(recent, list):
                rows.extend(recent)
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            oid = str(r.get("id") or "").strip()
            if oid and r.get("status") == "finished":
                dedup[oid] = r
        return sorted(dedup.values(), key=lambda x: float(x.get("create_time") or 0), reverse=True)

    async def fetch_partner_rebates(self, *, since_sec: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_rows: list[dict[str, Any]] = []
            while True:
                data = await self._safe_get(
                    "/rebate/partner/commission_history",
                    [("from", w_from), ("to", w_to), ("limit", 100), ("offset", offset)],
                    default={},
                )
                lst = data.get("list", []) if isinstance(data, dict) else []
                if not isinstance(lst, list) or not lst:
                    break
                window_rows.extend(lst)
                total = int(data.get("total") or 0) if isinstance(data, dict) else 0
                offset += len(lst)
                if len(lst) < 100 or (total > 0 and offset >= total):
                    break
            if not window_rows:
                empty_streak += 1
                if empty_streak >= 3:
                    break
            else:
                empty_streak = 0
                per_ts_occ: dict[str, int] = {}
                for r in sorted(window_rows, key=lambda x: (int(x.get("commission_time") or 0), str(x.get("commission_amount") or ""))):
                    base_k = f"{r.get('commission_time')}_{r.get('commission_amount')}_{r.get('commission_asset')}_{r.get('source')}"
                    occ = per_ts_occ.get(base_k, 0) + 1
                    per_ts_occ[base_k] = occ
                    results.append({**r, "_rebate_uid": f"{base_k}#{occ}"})

        dedup: dict[str, dict[str, Any]] = {}
        for r in results:
            dedup[str(r["_rebate_uid"])] = r
        return sorted(dedup.values(), key=lambda x: int(x.get("commission_time") or 0), reverse=True)

    async def fetch_spot_account_book(
        self,
        *,
        since_sec: Optional[int] = None,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        self.spot_book_warnings: list[str] = []
        dedup: dict[str, dict[str, Any]] = {}

        async def read_pages(bounds: list[tuple[str, int]], page_count: int) -> None:
            seen_in_window: set[str] = set()
            for page in range(1, page_count + 1):
                rows = await self._safe_get(
                    "/spot/account_book", [*bounds, ("limit", 100), ("page", page)],
                    default=[], field_name="spot_account_book", warnings=self.spot_book_warnings,
                )
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    self.spot_book_warnings.append("spot_account_book: invalid page")
                    return
                keys = set()
                for row in rows:
                    key = str(row.get("id") or f"{row.get('time')}_{row.get('type')}_{row.get('change')}")
                    keys.add(key)
                    dedup[key] = row
                if keys and keys <= seen_in_window:
                    self.spot_book_warnings.append("spot_account_book: repeated page")
                    return
                if len(rows) < 100:
                    return
                seen_in_window.update(keys)
            self.spot_book_warnings.append("spot_account_book: pagination limit reached")

        if since_sec is not None:
            for start, end in self._iter_windows(since_sec):
                # Gate accepts offsets up to 100,000 at 100 entries per page.
                await read_pages([("from", start), ("to", end)], 1001)
                if self.spot_book_warnings:
                    break
        if not dedup and not self.spot_book_warnings:
            await read_pages([], max_pages)
        return sorted(dedup.values(), key=lambda x: int(x.get("time") or 0), reverse=True)

    async def fetch_stock_token_history(
        self, *, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        # Unfiltered private fills also cover tokens sold before the first ledger sync.
        result = []
        for start, end in self._iter_windows(since_sec, until_sec):
            previous_first = None
            page = 1
            while True:
                try:
                    rows = await self.raw_get("/spot/my_trades", [
                        ("from", start), ("to", end), ("limit", 1000), ("page", page),
                    ])
                except (GateApiHttpError, httpx.TransportError) as exc:
                    warnings.append(f"stock_token_fills: {exc}")
                    return result
                if not isinstance(rows, list):
                    if not warnings:
                        warnings.append("stock_token_fills: missing Gate trade list")
                    return result
                if rows and not all(isinstance(r, dict) and r.get("id") and r.get("currency_pair") for r in rows):
                    warnings.append("stock_token_fills: invalid Gate trade")
                    return result
                if not rows:
                    break
                first = (rows[0]["currency_pair"], rows[0]["id"])
                if first == previous_first:
                    warnings.append("stock_token_fills: Gate pagination did not advance")
                    return result
                result.extend(r for r in rows if token_pair(r))
                if len(rows) < 1000:
                    break
                previous_first = first
                page += 1
        return result

    async def _stock_order_pages(self, path, params, *, page_size, max_pages, warnings, row_key):
        result = {}
        page = 1
        while max_pages is None or page <= max_pages:
            # Gate permits five requests/second on each stock endpoint.
            delay = self._last_stock_page_request.get(path, 0.0) + 0.2 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_stock_page_request[path] = time.monotonic()
            response = await self._safe_get(
                path, [*params, ("page", page), ("page_size", page_size)],
                default=_MISSING, field_name=path, warnings=warnings,
            )
            if response is _MISSING:
                break
            data = response.get("data") if isinstance(response, dict) else response
            rows = data.get("list") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not all(isinstance(r, dict) and row_key(r) for r in rows):
                warnings.append(f"{path}: invalid Gate stock records")
                break
            total_pages = int(dec(data.get("total_page"))) if isinstance(data, dict) else 0
            batch = {row_key(row): row for row in rows}
            if not batch:
                if page <= total_pages:
                    warnings.append(f"{path}: incomplete Gate stock page {page}")
                break
            if result.keys() >= batch.keys():
                warnings.append(f"{path}: Gate stock pagination did not advance")
                break
            result.update(batch)
            if page >= total_pages > 0 or (not total_pages and len(rows) < page_size):
                break
            page += 1
        return list(result.values())

    async def fetch_stock_orders_and_deals(
        self, *, max_pages: int = 10, known_quantities=None, warnings_out=None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        warnings = warnings_out if warnings_out is not None else []
        orders = await self._stock_order_pages(
            "/stock/orders/history", [], page_size=50, max_pages=max_pages,
            warnings=warnings, row_key=order_id,
        )
        deals = []
        for order in orders:
            oid = order_id(order)
            filled = dec(order.get("fill_volume") or order.get("filled_total") or order.get("filled_amount"))
            if filled <= 0 or (known_quantities or {}).get(oid) == filled:
                continue
            fills = await self._stock_order_pages(
                "/stock/orders/deals", [("order_id", oid)], page_size=100, max_pages=None,
                warnings=warnings, row_key=deal_key,
            )
            for fill in fills:
                if str(fill.get("order_id") or oid) != oid:
                    warnings.append(f"stock_deals: unexpected Gate order ID for {oid}")
                    continue
                deals.append({**deal_metadata(fill, order), "order_id": oid})
        return orders, deals

    async def fetch_stock_transactions(
        self, *, since_sec: int | None = None, until_sec: int | None = None,
        warnings_out: list[str] | None = None, max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        warnings = warnings_out if warnings_out is not None else []
        result: dict[str, dict[str, Any]] = {}
        # No time filter on first read: include all history the exchange exposes.
        # Subsequent reads have a fixed upper bound and overlap the previous
        # successful run. Gate restricts dated queries to three months per range.
        ranges = self._iter_windows(since_sec, until_sec) if since_sec is not None else [(None, None)]
        page_size = 500
        for start, end in ranges:
            page = 1
            seen = set()
            while True:
                params = [("page", page), ("page_size", page_size)]
                if start is not None:
                    params.extend([("begin_time", start), ("end_time", end)])
                try:
                    response = await self.raw_get("/stock/transactions", params)
                except (GateApiHttpError, httpx.TransportError, ValueError) as exc:
                    warnings.append(f"stock_transactions: {exc}")
                    return list(result.values())
                data = response.get("data") if isinstance(response, dict) else response
                rows = data.get("list") if isinstance(data, dict) else data
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    warnings.append("stock_transactions: missing Gate posting list")
                    return list(result.values())
                try:
                    total_pages = int(data.get("total_page") or 0) if isinstance(data, dict) else 0
                except (TypeError, ValueError):
                    warnings.append("stock_transactions: invalid Gate total pages")
                    return list(result.values())
                if not rows:
                    if page <= total_pages:
                        warnings.append("stock_transactions: incomplete Gate posting page")
                    break
                batch = {transaction_key(row): row for row in rows}
                if seen.issuperset(batch):
                    warnings.append("stock_transactions: Gate pagination did not advance")
                    return list(result.values())
                seen.update(batch)
                result.update(batch)
                if page >= total_pages > 0 or (not total_pages and len(rows) < page_size):
                    break
                if max_pages is not None and page >= max_pages:
                    warnings.append("stock_transactions: requested page limit reached")
                    return list(result.values())
                page += 1
        return list(result.values())
