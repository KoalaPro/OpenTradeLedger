from __future__ import annotations

import asyncio
from typing import Any, Optional, Sequence

import httpx

from opentradeledger.adapters.balance_validation import has_amount
from opentradeledger.adapters.binance.transport import (
    C2C_HISTORY_MS,
    C2C_PATH,
    C2C_UNSETTLED_STATUSES,
    CAPITAL_WINDOW_MS,
    INCOME_WINDOW_MS,
    SAPI_30D_WINDOW_MS,
    TRANSFER_HISTORY_MS,
    UM_TRADE_WINDOW_MS,
    BinanceApiError,
    BinanceTransport,
    _is_fatal_binance_error,
    _parse_utc_str_ms,
)


class BinanceHistory(BinanceTransport):
    """Page through exchange history using the authenticated transport."""

    async def fetch_um_income(
        self,
        *,
        since_sec: int,
        account_mode: str = "PAPI",
    ) -> list[dict[str, Any]]:
        path = "/papi/v1/um/income" if account_mode == "PAPI" else "/fapi/v1/income"
        now_ms = self._now_ms()
        t_cur = max(0, int(since_sec) * 1000)
        out: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()

        while t_cur < now_ms:
            t_end = min(now_ms, t_cur + INCOME_WINDOW_MS)
            page_start = t_cur
            for _ in range(8):
                rows = await self._safe_get(
                    path,
                    [("startTime", page_start), ("endTime", t_end), ("limit", 1000)],
                    default=[],
                )
                if not isinstance(rows, list) or not rows:
                    break
                max_t = page_start
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    rt = int(r.get("time") or 0)
                    if rt > max_t:
                        max_t = rt
                    dedup_k = (
                        r.get("tranId"),
                        r.get("incomeType"),
                        rt,
                        r.get("income"),
                        r.get("asset"),
                        r.get("tradeId"),
                    )
                    if dedup_k not in seen:
                        seen.add(dedup_k)
                        out.append(dict(r))
                if len(rows) < 1000 or max_t <= page_start:
                    break
                page_start = max_t + 1
            t_cur = t_end + 1
            if self._owns_client and t_cur < now_ms:
                await asyncio.sleep(0.05)
        return out

    async def _fetch_um_symbol_time_windows(
        self,
        path: str,
        sym: str,
        *,
        start_ms: int,
        end_ms: int,
        id_field: str,
        time_field: str,
        page_limit: int,
        dedup: dict[str, dict[str, Any]],
    ) -> None:
        w_cur = max(0, int(start_ms))
        cursor_param = "fromId" if id_field == "id" else "orderId"
        while w_cur <= end_ms:
            w_end = min(end_ms, w_cur + UM_TRADE_WINDOW_MS)
            page_start = w_cur
            while page_start <= w_end:
                rows = await self._safe_get(
                    path,
                    [("symbol", sym), ("startTime", page_start), ("endTime", w_end), ("limit", page_limit)],
                    default=[],
                )
                if not isinstance(rows, list) or not rows:
                    break
                min_t: Optional[int] = None
                max_t = 0
                max_id_int = -1
                new_in_page = 0
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    rid = str(r.get(id_field) or f"{r.get('orderId')}_{r.get(time_field)}_{r.get('qty') or r.get('origQty')}")
                    if rid not in dedup:
                        dedup[rid] = dict(r)
                        new_in_page += 1
                    rt = int(r.get(time_field) or 0)
                    if min_t is None or rt < min_t:
                        min_t = rt
                    if rt > max_t:
                        max_t = rt
                    try:
                        rid_val = int(r.get(id_field))  # type: ignore[arg-type]
                        if rid_val > max_id_int:
                            max_id_int = rid_val
                    except (TypeError, ValueError):
                        pass

                if len(rows) < page_limit:
                    break
                if new_in_page == 0 and max_t < page_start:
                    # Static mock ignoring startTime and returning rows strictly older than page_start
                    break

                eff_max_t = max(max_t, page_start)
                if (min_t is not None and min_t == max_t) or (new_in_page == 0 and max_t <= page_start):
                    id_cursor_advanced = False
                    max_seen_rt = eff_max_t
                    if max_id_int >= 0:
                        cur_from_id = max_id_int + 1
                        while True:
                            id_rows = await self._safe_get(
                                path,
                                [("symbol", sym), (cursor_param, cur_from_id), ("limit", page_limit)],
                                default=[],
                            )
                            if not isinstance(id_rows, list) or not id_rows:
                                break
                            batch_max_id = -1
                            exceeded_w_end = False
                            progressed_id = 0
                            for ir in id_rows:
                                if not isinstance(ir, dict):
                                    continue
                                irt = int(ir.get(time_field) or 0)
                                ir_id_val = -1
                                try:
                                    ir_id_val = int(ir.get(id_field))  # type: ignore[arg-type]
                                except (TypeError, ValueError):
                                    pass
                                if ir_id_val >= cur_from_id:
                                    id_cursor_advanced = True
                                    progressed_id += 1
                                if ir_id_val > batch_max_id:
                                    batch_max_id = ir_id_val
                                if start_ms <= irt <= w_end:
                                    ir_key = str(
                                        ir.get(id_field)
                                        or f"{ir.get('orderId')}_{ir.get(time_field)}_{ir.get('qty') or ir.get('origQty')}"
                                    )
                                    if ir_key not in dedup:
                                        dedup[ir_key] = dict(ir)
                                    if irt > max_seen_rt:
                                        max_seen_rt = irt
                                elif irt > w_end:
                                    exceeded_w_end = True
                            if (
                                exceeded_w_end
                                or len(id_rows) < page_limit
                                or batch_max_id < cur_from_id
                                or progressed_id == 0
                            ):
                                break
                            cur_from_id = batch_max_id + 1

                    if not id_cursor_advanced:
                        warn_msg = (
                            f"{path}({sym}): same-millisecond page limit ({page_limit}) reached at {eff_max_t}; "
                            f"{cursor_param} cursor did not advance"
                        )
                        if warn_msg not in self._pagination_warnings:
                            self._pagination_warnings.append(warn_msg)
                    page_start = max(eff_max_t, max_seen_rt) + 1
                else:
                    page_start = max_t if (new_in_page > 0 and max_t > page_start) else (eff_max_t + 1)

            w_cur = w_end + 1

    async def fetch_um_trades_for_symbols(
        self,
        symbols: Sequence[str],
        *,
        account_mode: str = "PAPI",
        since_sec: Optional[int] = None,
        do_full: bool = False,
        max_pages: int = 50,
    ) -> list[dict[str, Any]]:
        path = "/papi/v1/um/userTrades" if account_mode == "PAPI" else "/fapi/v1/userTrades"
        now_ms = self._now_ms()
        out: list[dict[str, Any]] = []
        for sym in sorted({s.strip().upper() for s in symbols if s and s.strip()}):
            sym_dedup: dict[str, dict[str, Any]] = {}
            if since_sec is not None and since_sec > 0 and not do_full:
                await self._fetch_um_symbol_time_windows(
                    path,
                    sym,
                    start_ms=max(0, int(since_sec) * 1000),
                    end_ms=now_ms,
                    id_field="id",
                    time_field="time",
                    page_limit=1000,
                    dedup=sym_dedup,
                )
            else:
                from_id = 0
                saturated = False
                for page_idx in range(max_pages):
                    rows = await self._safe_get(
                        path,
                        [("symbol", sym), ("fromId", from_id), ("limit", 1000)],
                        default=[],
                    )
                    if not isinstance(rows, list) or not rows:
                        break
                    max_id = from_id
                    new_cnt = 0
                    for r in rows:
                        if isinstance(r, dict):
                            rid_int = int(r.get("id") or 0)
                            rid_key = str(rid_int or f"{r.get('orderId')}_{r.get('time')}_{len(sym_dedup)}")
                            if rid_key not in sym_dedup:
                                sym_dedup[rid_key] = dict(r)
                                new_cnt += 1
                            if rid_int > max_id:
                                max_id = rid_int
                    if len(rows) < 1000 or max_id <= from_id or new_cnt == 0:
                        break
                    if page_idx == max_pages - 1:
                        saturated = True
                    from_id = max_id + 1

                if saturated:
                    recent_rows = await self._safe_get(
                        path,
                        [("symbol", sym), ("limit", 1000)],
                        default=[],
                    )
                    if isinstance(recent_rows, list):
                        for r in recent_rows:
                            if isinstance(r, dict):
                                rid_key = str(r.get("id") or f"{r.get('orderId')}_{r.get('time')}_{len(sym_dedup)}")
                                sym_dedup[rid_key] = dict(r)
                    tail_start = max(
                        int(since_sec) * 1000 if since_sec else 0,
                        now_ms - 30 * 86400 * 1000,
                    )
                    await self._fetch_um_symbol_time_windows(
                        path,
                        sym,
                        start_ms=max(0, tail_start),
                        end_ms=now_ms,
                        id_field="id",
                        time_field="time",
                        page_limit=1000,
                        dedup=sym_dedup,
                    )

            out.extend(sym_dedup.values())
            if self._owns_client:
                await asyncio.sleep(0.04)
        return out

    async def fetch_um_orders_for_symbols(
        self,
        symbols: Sequence[str],
        *,
        account_mode: str = "PAPI",
        since_sec: Optional[int] = None,
        do_full: bool = False,
        max_pages: int = 30,
    ) -> list[dict[str, Any]]:
        path = "/papi/v1/um/allOrders" if account_mode == "PAPI" else "/fapi/v1/allOrders"
        now_ms = self._now_ms()
        out: list[dict[str, Any]] = []
        for sym in sorted({s.strip().upper() for s in symbols if s and s.strip()}):
            sym_dedup: dict[str, dict[str, Any]] = {}
            if since_sec is not None and since_sec > 0 and not do_full:
                await self._fetch_um_symbol_time_windows(
                    path,
                    sym,
                    start_ms=max(0, int(since_sec) * 1000),
                    end_ms=now_ms,
                    id_field="orderId",
                    time_field="time",
                    page_limit=500,
                    dedup=sym_dedup,
                )
            else:
                from_oid = 0
                saturated = False
                for page_idx in range(max_pages):
                    rows = await self._safe_get(
                        path,
                        [("symbol", sym), ("orderId", from_oid), ("limit", 500)],
                        default=[],
                    )
                    if not isinstance(rows, list) or not rows:
                        break
                    max_oid = from_oid
                    new_cnt = 0
                    for r in rows:
                        if isinstance(r, dict):
                            oid_val = int(r.get("orderId") or 0)
                            oid_key = str(oid_val or f"{r.get('time')}_{len(sym_dedup)}")
                            if oid_key not in sym_dedup:
                                sym_dedup[oid_key] = dict(r)
                                new_cnt += 1
                            if oid_val > max_oid:
                                max_oid = oid_val
                    if len(rows) < 500 or max_oid <= from_oid or new_cnt == 0:
                        break
                    if page_idx == max_pages - 1:
                        saturated = True
                    from_oid = max_oid + 1

                if saturated:
                    recent_rows = await self._safe_get(
                        path,
                        [("symbol", sym), ("limit", 500)],
                        default=[],
                    )
                    if isinstance(recent_rows, list):
                        for r in recent_rows:
                            if isinstance(r, dict):
                                oid_key = str(r.get("orderId") or f"{r.get('time')}_{len(sym_dedup)}")
                                sym_dedup[oid_key] = dict(r)
                    tail_start = max(
                        int(since_sec) * 1000 if since_sec else 0,
                        now_ms - 30 * 86400 * 1000,
                    )
                    await self._fetch_um_symbol_time_windows(
                        path,
                        sym,
                        start_ms=max(0, tail_start),
                        end_ms=now_ms,
                        id_field="orderId",
                        time_field="time",
                        page_limit=500,
                        dedup=sym_dedup,
                    )

            out.extend(sym_dedup.values())
            if self._owns_client:
                await asyncio.sleep(0.03)
        return out

    async def fetch_um_commission_rates(
        self,
        symbols: Sequence[str],
        *,
        account_mode: str = "PAPI",
    ) -> dict[str, dict[str, str]]:
        """Fetch live base Maker/Taker commission rates per symbol directly from Binance API."""
        path = "/papi/v1/um/commissionRate" if account_mode == "PAPI" else "/fapi/v1/commissionRate"
        out: dict[str, dict[str, str]] = {}
        for sym in sorted({s.strip().upper() for s in symbols if s and s.strip()}):
            res = await self._safe_get(path, [("symbol", sym)], default={})
            if isinstance(res, dict) and (
                res.get("makerCommissionRate") is not None or res.get("takerCommissionRate") is not None
            ):
                out[sym] = {
                    "makerCommissionRate": str(res.get("makerCommissionRate") or "0"),
                    "takerCommissionRate": str(res.get("takerCommissionRate") or "0"),
                }
            if self._owns_client:
                await asyncio.sleep(0.02)
        return out

    async def _read_c2c_window(
        self, side: str, start: int, end: int, events: dict[str, dict[str, Any]],
    ) -> None:
        seen: set[str] = set()
        expected_total = None
        page = 1
        while True:
            payload = await self.raw_get(C2C_PATH, [
                ("tradeType", side), ("startTimestamp", start), ("endTimestamp", end),
                ("rows", 100), ("page", page),
            ])
            if (
                not isinstance(payload, dict) or payload.get("code") != "000000"
                or payload.get("success") is not True or not isinstance(payload.get("data"), list)
            ):
                raise ValueError("missing successful C2C response")
            total = payload.get("total")
            if type(total) is not int or total < 0 or (expected_total is not None and total != expected_total):
                raise ValueError("invalid or changing order total")
            expected_total = total
            before = len(seen)
            for row in payload["data"]:
                if not isinstance(row, dict):
                    raise ValueError("invalid order")
                order_id = str(row.get("orderNumber") or "").strip()
                try:
                    timestamp = int(row.get("createTime"))
                except (ValueError, TypeError):
                    raise ValueError("invalid order timestamp") from None
                status = str(row.get("orderStatus") or "")
                if not order_id or row.get("tradeType") != side or not start <= timestamp <= end:
                    raise ValueError("invalid order identity, side or timestamp")
                seen.add(order_id)
                if status in C2C_UNSETTLED_STATUSES:
                    continue
                if status not in ("COMPLETED", "4"):
                    raise ValueError("unknown order status")
                if not row.get("asset") or not has_amount(row, "amount") or float(row["amount"]) <= 0:
                    raise ValueError("invalid completed order amount or asset")
                key = f"c2c_{order_id}"
                events[key] = {
                    "cf_key": key, "cf_type": f"C2C_{side}", "time_ms": timestamp,
                    "asset": str(row["asset"]).upper(), "amount": str(row["amount"]),
                    "fiat_price": str(row.get("totalPrice") or "0"),
                    "fee": str(row.get("commission") or "0"), "raw": dict(row),
                }
            if len(seen) == total:
                return
            if len(seen) == before or len(seen) > total:
                raise ValueError(f"received {len(seen)} distinct orders of {total} on page {page}")
            page += 1

    async def fetch_c2c_history(self, *, since_sec: int) -> tuple[list[dict[str, Any]], list[str]]:
        """Read BUY and SELL, including partial rows if a window cannot be verified."""
        end = self._now_ms()
        start = max(0, int(since_sec) * 1000, end - C2C_HISTORY_MS)
        events: dict[str, dict[str, Any]] = {}
        warnings = []
        while start <= end:
            window_end = min(end, start + SAPI_30D_WINDOW_MS)
            for side in ("BUY", "SELL"):
                context = f"Binance C2C {side} [{start}, {window_end}]"
                try:
                    await self._read_c2c_window(side, start, window_end, events)
                except ValueError as exc:
                    warnings.append(f"{context}: {exc}")
                except BinanceApiError as exc:
                    # A blocked endpoint must not be hammered once per side and window.
                    warnings.append(f"{context}: request failed (HTTP {exc.status_code})")
                    return list(events.values()), warnings
                except (httpx.TransportError, TimeoutError) as exc:
                    warnings.append(f"{context}: {type(exc).__name__}")
                    return list(events.values()), warnings
            start = window_end + 1
            if self._owns_client and start <= end:
                await asyncio.sleep(0.04)
        return list(events.values()), warnings

    async def _capital_history_window(
        self, path: str, start: int, end: int, failures: dict[str, str],
    ) -> list[dict[str, Any]]:
        if path in failures:
            return []
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        while True:
            try:
                page = await self.raw_get(path, [
                    ("startTime", start), ("endTime", end), ("offset", len(records)), ("limit", 1000),
                ])
                if not isinstance(page, list) or any(not isinstance(r, dict) for r in page):
                    raise ValueError("expected a list of capital records")
                page_ids = {str(r.get("id") or r.get("txId") or "") for r in page}
                if page and ("" in page_ids or (len(page) == 1000 and not page_ids - seen)):
                    raise ValueError("missing record ID or repeated page")
            except (BinanceApiError, httpx.TransportError, TimeoutError, ValueError) as exc:
                if _is_fatal_binance_error(exc):
                    raise
                failures[path] = f"{path} [{start}, {end}]: {exc}"
                break
            records.extend(page)
            seen.update(page_ids)
            if len(page) < 1000:
                break
        return records

    async def _pay_history(self, start: int, end: int, warnings: list[str]) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        windows = [(low, min(low + CAPITAL_WINDOW_MS, end))
                   for low in range(start, end + 1, CAPITAL_WINDOW_MS + 1)]
        while windows:
            low, high = windows.pop()
            page = await self._safe_get("/sapi/v1/pay/transactions", [
                ("startTime", low), ("endTime", high), ("limit", 100),
            ], default=None)
            rows = page.get("data") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                warnings.append("binance_pay: payment history unavailable")
                break
            if any(not isinstance(row, dict) or not (row.get("transactionId") or row.get("orderId"))
                   or not low <= int(row.get("transactionTime") or 0) <= high for row in rows):
                warnings.append("binance_pay: invalid receipt or date outside the requested range")
                break
            for row in rows:
                ident = row.get("transactionId") or row.get("orderId")
                records[str(ident)] = row
            if len(rows) >= 100:
                if low == high:
                    warnings.append("binance_pay: one millisecond reached the payment history limit")
                    continue
                middle = (low + high) // 2
                windows.extend([(low, middle), (middle + 1, high)])
        return list(records.values())

    async def _internal_transfer_window(
        self, direction: str, low: int, high: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        page_number = 1
        while True:
            page = await self._safe_get("/sapi/v1/asset/transfer", [
                ("type", direction), ("startTime", low), ("endTime", high),
                ("current", page_number), ("size", 100),
            ], default=None)
            rows = page.get("rows") if isinstance(page, dict) else None
            if isinstance(page, dict) and page.get("total") in (0, "0") and rows is None:
                break
            if not isinstance(rows, list):
                warnings.append(f"binance_transfer: {direction} history unavailable")
                break
            previous = len(records)
            for row in rows:
                if isinstance(row, dict) and row.get("tranId"):
                    records[str(row["tranId"])] = row
            total = int(page.get("total") or 0)
            if (total and len(records) >= total) or (not total and len(rows) < 100):
                break
            if len(records) == previous:
                warnings.append(f"binance_transfer: {direction} pagination did not advance")
                break
            page_number += 1
        return list(records.values())

    async def fetch_cashflows(
        self, *, since_sec: int, do_full: bool = False, include_c2c: bool = True,
        capital_warnings: list[str] | None = None, wallet_warnings: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch external deposits, withdrawals, C2C trades, Pay crypto-boxes, and BNB converts."""
        now_ms = self._now_ms()
        start_ms = max(0, int(since_sec) * 1000)
        events: list[dict[str, Any]] = []

        capital_failures: dict[str, str] = {}
        # 1. On-chain Deposits & Withdrawals (89d max window)
        t0 = start_ms
        while t0 < now_ms:
            t1 = min(now_ms, t0 + CAPITAL_WINDOW_MS)
            deps = await self._capital_history_window(
                "/sapi/v1/capital/deposit/hisrec", t0, t1, capital_failures,
            )
            if isinstance(deps, list):
                for d in deps:
                    if int(d.get("status") or 0) == 1:
                        ts = int(d.get("insertTime") or 0)
                        events.append(
                            {
                                "cf_key": f"dep_{d.get('id') or d.get('txId') or ts}",
                                "cf_type": "DEPOSIT",
                                "time_ms": ts,
                                "asset": str(d.get("coin") or "").upper(),
                                "amount": str(d.get("amount") or "0"),
                                "fee": "0",
                                "raw": dict(d),
                            }
                        )
            wds = await self._capital_history_window(
                "/sapi/v1/capital/withdraw/history", t0, t1, capital_failures,
            )
            if isinstance(wds, list):
                for w in wds:
                    if int(w.get("status") or 0) == 6:
                        # applyTime is "YYYY-MM-DD HH:MM:SS" UTC or completeTime
                        wid = str(w.get("id") or w.get("txId") or "")
                        apply_str = str(w.get("applyTime") or w.get("completeTime") or "")
                        w_ts = int(w.get("timestamp") or 0) or _parse_utc_str_ms(apply_str)
                        events.append(
                            {
                                "cf_key": f"wd_{wid}",
                                "cf_type": "WITHDRAW",
                                "time_ms": w_ts,
                                "apply_time_utc": apply_str,
                                "asset": str(w.get("coin") or "").upper(),
                                "amount": str(w.get("amount") or "0"),
                                "fee": str(w.get("transactionFee") or "0"),
                                "raw": dict(w),
                            }
                        )
            t0 = t1 + 1
            if not do_full:
                break
            if self._owns_client:
                await asyncio.sleep(0.05)

        if capital_warnings is not None:
            capital_warnings.extend(capital_failures.values())

        # 2. C2C Fiat Buy / Sell & Convert (29d windows)
        if include_c2c:
            c2c, warnings = await self.fetch_c2c_history(since_sec=since_sec)
            events.extend(c2c)
            self._pagination_warnings.extend(warnings)
        t0 = start_ms
        while t0 < now_ms:
            t1 = min(now_ms, t0 + SAPI_30D_WINDOW_MS)
            cv_res = await self._safe_get(
                "/sapi/v1/convert/tradeFlow",
                [("startTime", t0), ("endTime", t1), ("limit", 100)],
                default={},
            )
            for cv in (cv_res.get("list") if isinstance(cv_res, dict) else None) or []:
                if str(cv.get("orderStatus") or "") in ("SUCCESS", "PROCESS", ""):
                    oid = str(cv.get("orderId") or cv.get("quoteId") or cv.get("createTime") or "")
                    ct = int(cv.get("createTime") or 0)
                    events.append(
                        {
                            "cf_key": f"cv_{oid}",
                            "cf_type": "CONVERT",
                            "time_ms": ct,
                            "asset": str(cv.get("toAsset") or "").upper(),
                            "amount": str(cv.get("toAmount") or "0"),
                            "from_asset": str(cv.get("fromAsset") or "").upper(),
                            "from_amount": str(cv.get("fromAmount") or "0"),
                            "fee": "0",
                            "raw": dict(cv),
                        }
                    )
            t0 = t1 + 1
            if self._owns_client and t0 < now_ms:
                await asyncio.sleep(0.04)

        # 3. Binance Pay (Crypto Box red packets / internal transfers)
        if wallet_warnings is None:
            wallet_warnings = []
        for p in await self._pay_history(start_ms, now_ms, wallet_warnings):
            pt = int(p.get("transactionTime") or 0)
            if pt >= start_ms:
                tid = str(p.get("transactionId") or p.get("orderId") or pt)
                events.append(
                    {
                        "cf_key": f"pay_{tid}",
                        "cf_type": "PAY",
                        "time_ms": pt,
                        "asset": str(p.get("currency") or "").upper(),
                        "amount": str(p.get("amount") or "0"),
                        "fee": "0",
                        "raw": dict(p),
                    }
                )

        # 4. Internal Universal Transfers across Spot / Funding / UM Futures (for Copy Trading conservation)
        for tr_dir in (
            "FUNDING_MAIN",
            "MAIN_FUNDING",
            "MAIN_UMFUTURE",
            "UMFUTURE_MAIN",
            "FUNDING_UMFUTURE",
            "UMFUTURE_FUNDING",
        ):
            t0 = max(start_ms, now_ms - TRANSFER_HISTORY_MS + 1000)
            while t0 < now_ms:
                t1 = min(now_ms, t0 + SAPI_30D_WINDOW_MS)
                warnings_before = len(wallet_warnings)
                for tr in await self._internal_transfer_window(tr_dir, t0, t1, wallet_warnings):
                    if str(tr.get("status") or "").upper() in ("CONFIRMED", "SUCCESS", ""):
                        ts_tr = int(tr.get("timestamp") or 0)
                        tid_tr = str(tr.get("tranId") or ts_tr)
                        events.append(
                            {
                                "cf_key": f"tr_{tr_dir}_{tid_tr}",
                                "cf_type": "INTERNAL_TRANSFER",
                                "tran_dir": tr_dir,
                                "tran_id": tid_tr,
                                "time_ms": ts_tr,
                                "asset": str(tr.get("asset") or "").upper(),
                                "amount": str(tr.get("amount") or "0"),
                                "fee": "0",
                                "raw": dict(tr),
                            }
                        )
                t0 = t1 + 1
                if not do_full or len(wallet_warnings) > warnings_before:
                    break
                if self._owns_client and t0 < now_ms:
                    await asyncio.sleep(0.03)

        return events
