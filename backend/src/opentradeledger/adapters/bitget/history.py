from __future__ import annotations

import asyncio
from typing import Any, Optional, Sequence

from opentradeledger.adapters.balance_validation import finite_amount
from opentradeledger.adapters.bitget.transport import (
    BG_FUTURES_CATEGORIES,
    BG_HISTORY_MAX_LOOKBACK_MS,
    BG_TAX_WINDOW_MS,
    BG_WINDOW_MS,
    BitgetApiError,
    BitgetTransport,
    _is_fatal_bitget_error,
    logger,
)


class BitgetHistory(BitgetTransport):
    """Page through exchange history using the authenticated transport."""

    async def _paginate_uta_cursor(
        self,
        path: str,
        base_params: Sequence[tuple[str, Any]],
        *,
        max_pages: int = 25,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(max_pages):
            q = list(base_params)
            if cursor:
                q.append(("cursor", cursor))
            res = await self._safe_get(path, q, default={})
            if not isinstance(res, dict):
                if isinstance(res, list):
                    out.extend(dict(r) for r in res if isinstance(r, dict))
                break
            rows = res.get("list") or []
            if not rows:
                break
            out.extend(dict(r) for r in rows if isinstance(r, dict))
            cursor = res.get("cursor")
            if not cursor:
                break
        return out

    async def _fetch_uta_windowed_cursor(
        self,
        path: str,
        *,
        category: str,
        start_ms: int,
        end_ms: int,
        warnings: list[str],
        limit: int = 100,
        max_pages_per_window: int = 50,
    ) -> list[dict[str, Any]]:
        """Query UTA cursor-paginated history in <=29d windows within Bitget's 90d retention."""
        out: list[dict[str, Any]] = []
        width = BG_WINDOW_MS
        cur_end = end_ms
        while cur_end >= start_ms:
            cur_start = max(start_ms, cur_end - width)
            base: list[tuple[str, Any]] = [
                ("category", category),
                ("startTime", cur_start),
                ("endTime", cur_end),
                ("limit", limit),
            ]
            cursor = ""
            seen: set[str] = set()
            pages = 0
            try:
                while pages < max_pages_per_window:
                    pages += 1
                    params = [*base, ("cursor", cursor)] if cursor else base
                    data = await self.get(path, params)
                    if isinstance(data, dict) and "list" in data and data["list"] is None and not data.get("cursor"):
                        break
                    page = data.get("list") if isinstance(data, dict) else data
                    if not isinstance(page, list):
                        warnings.append(f"{path}[{category}]: missing list payload")
                        return out
                    out.extend(dict(r) for r in page if isinstance(r, dict))
                    next_cursor = str(data.get("cursor") or "") if isinstance(data, dict) else ""
                    if not page or not next_cursor:
                        break
                    if next_cursor in seen:
                        warnings.append(f"{path}[{category}]: cursor repeated")
                        return out
                    seen.add(next_cursor)
                    cursor = next_cursor
                else:
                    warnings.append(f"{path}[{category}]: reached page limit ({max_pages_per_window})")
            except BitgetApiError as exc:
                msg = str(exc.detail).lower()
                is_cutoff = exc.code == "25200" or (
                    exc.code == "00001" and ("90" in msg or "time range" in msg)
                )
                if not cursor and is_cutoff:
                    if cur_end - cur_start < 60_000:
                        break
                    width = max(60_000, (cur_end - cur_start) // 2)
                    continue
                if _is_fatal_bitget_error(exc):
                    raise
                warnings.append(f"{path}[{category}]: Bitget {exc.code}")
                return out
            except Exception as exc:
                warnings.append(f"{path}[{category}]: {exc}")
                return out
            cur_end = cur_start - 1
        return out

    async def fetch_history_positions(
        self,
        *,
        since_sec: int,
        account_mode: str = "UTA",
        warnings_out: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        now_ms = self._clock_ms()
        if account_mode == "UTA":
            start_ms = max(int(since_sec) * 1000, now_ms - BG_HISTORY_MAX_LOOKBACK_MS)
            warns: list[str] = []
            out: list[dict[str, Any]] = []
            for cat in BG_FUTURES_CATEGORIES:
                out.extend(
                    await self._fetch_uta_windowed_cursor(
                        "/api/v3/position/history-position",
                        category=cat,
                        start_ms=start_ms,
                        end_ms=now_ms,
                        warnings=warns,
                    )
                )
            if warnings_out is not None:
                warnings_out.extend(warns)
            return out
        t_cur = max(0, int(since_sec) * 1000)
        out = []
        while t_cur < now_ms:
            t_end = min(now_ms, t_cur + BG_WINDOW_MS)
            id_less: str | None = None
            seen_ids: set[str] = set()
            for _ in range(50):
                params: list[tuple[str, Any]] = [
                    ("productType", "USDT-FUTURES"),
                    ("startTime", t_cur),
                    ("endTime", t_end),
                    ("limit", 100),
                ]
                if id_less:
                    params.append(("idLessThan", id_less))
                res = await self._safe_get("/api/v2/mix/position/history-position", params, default={})
                rows = (res.get("list") or []) if isinstance(res, dict) else (res if isinstance(res, list) else [])
                dict_rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
                out.extend(dict_rows)
                end_id = str(res.get("endId") or "") if isinstance(res, dict) else ""
                if len(dict_rows) < 100 or not end_id or end_id in seen_ids:
                    break
                seen_ids.add(end_id)
                id_less = end_id
            t_cur = t_end + 1
        return out

    async def fetch_fills(
        self,
        *,
        since_sec: int,
        account_mode: str = "UTA",
        warnings_out: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        now_ms = self._clock_ms()
        if account_mode == "UTA":
            start_ms = max(int(since_sec) * 1000, now_ms - BG_HISTORY_MAX_LOOKBACK_MS)
            warns: list[str] = []
            out: list[dict[str, Any]] = []
            for cat in BG_FUTURES_CATEGORIES:
                out.extend(
                    await self._fetch_uta_windowed_cursor(
                        "/api/v3/trade/fills",
                        category=cat,
                        start_ms=start_ms,
                        end_ms=now_ms,
                        warnings=warns,
                    )
                )
            if warnings_out is not None:
                warnings_out.extend(warns)
            return out
        t_cur = max(0, int(since_sec) * 1000)
        out = []
        while t_cur < now_ms:
            t_end = min(now_ms, t_cur + BG_WINDOW_MS)
            id_less: str | None = None
            seen_ids: set[str] = set()
            for _ in range(50):
                params: list[tuple[str, Any]] = [
                    ("productType", "USDT-FUTURES"),
                    ("startTime", t_cur),
                    ("endTime", t_end),
                    ("limit", 100),
                ]
                if id_less:
                    params.append(("idLessThan", id_less))
                res = await self._safe_get("/api/v2/mix/order/fills", params, default={})
                rows = (res.get("fillList") or res.get("list") or []) if isinstance(res, dict) else (res if isinstance(res, list) else [])
                dict_rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
                out.extend(dict_rows)
                end_id = str(res.get("endId") or "") if isinstance(res, dict) else ""
                if len(dict_rows) < 100 or not end_id or end_id in seen_ids:
                    break
                seen_ids.add(end_id)
                id_less = end_id
            t_cur = t_end + 1
        return out

    async def fetch_orders_history(
        self,
        *,
        since_sec: int,
        account_mode: str = "UTA",
        warnings_out: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        now_ms = self._clock_ms()
        if account_mode == "UTA":
            start_ms = max(int(since_sec) * 1000, now_ms - BG_HISTORY_MAX_LOOKBACK_MS)
            warns: list[str] = []
            out: list[dict[str, Any]] = []
            for cat in BG_FUTURES_CATEGORIES:
                out.extend(
                    await self._fetch_uta_windowed_cursor(
                        "/api/v3/trade/history-orders",
                        category=cat,
                        start_ms=start_ms,
                        end_ms=now_ms,
                        warnings=warns,
                    )
                )
            if warnings_out is not None:
                warnings_out.extend(warns)
            return out
        return []

    async def _fetch_uta_financial_history(
        self, path: str, extra: list[tuple[str, Any]], start: int, end: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        records = []
        width = BG_WINDOW_MS
        while end >= start:
            low = max(start, end - width)
            base = [*extra, ("startTime", low), ("endTime", end), ("limit", 100)]
            cursor = ""
            seen = set()
            try:
                while True:
                    data = await self.get(path, [*base, ("cursor", cursor)] if cursor else base)
                    if isinstance(data, dict) and "list" in data and data["list"] is None and not data.get("cursor"):
                        break
                    page = data.get("list") if isinstance(data, dict) else data
                    if not isinstance(page, list):
                        warnings.append(f"{path}: missing financial record list")
                        return records
                    records.extend(row for row in page if isinstance(row, dict))
                    if not page or not isinstance(data, dict) or not data.get("cursor"):
                        break
                    cursor = str(data["cursor"])
                    if cursor in seen:
                        warnings.append(f"{path}: financial history cursor repeated")
                        return records
                    seen.add(cursor)
            except BitgetApiError as exc:
                message = str(exc.detail).lower()
                cutoff = exc.code == "25200" or (exc.code == "00001" and "90" in message)
                if not cursor and cutoff:
                    # A rejected first timestamp can hide valid records later in the same window.
                    if end - low < 1000:
                        break
                    width = (end - low) // 2
                    continue
                if _is_fatal_bitget_error(exc):
                    raise
                warnings.append(f"{path}: Bitget {exc.code}")
                return records
            end = low - 1
        return records

    async def _fetch_uta_tax_windows(
        self, *, start_ms: int, end_ms: int, warnings: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read each seven-day tax window, paging by ID even for trades in the same millisecond."""
        dedup: dict[str, dict[str, Any]] = {}
        end = end_ms
        while end >= start_ms:
            start = max(start_ms, end - BG_TAX_WINDOW_MS)
            # Very short requests return 48001. Overlap a previously covered
            # hour at the oldest boundary and keep only the requested records.
            query_end = min(end_ms, max(end, start + 3_600_000))
            query_start = max(0, min(start, query_end - 3_600_000))
            cursor = ""
            seen = set()
            while True:
                if self._owns_client:
                    await asyncio.sleep(1.02)
                params = [("bizType", "USDT-FUTURES"), ("startTime", query_start), ("endTime", query_end), ("limit", 500)]
                if cursor:
                    params.append(("cursor", cursor))
                data = await self._safe_get("/api/v3/tax/records", params, default=None)
                rows = data.get("list", data.get("recordList")) if isinstance(data, dict) else data
                if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get("id") for r in rows):
                    if warnings is not None:
                        warnings.append("bitget_tax: tax history unavailable or missing receipt ID")
                    return list(dedup.values())
                for row in rows:
                    if start <= int(row.get("ts") or 0) <= end:
                        dedup[str(row["id"])] = {**row, "_source": "v3_uta_tax"}
                if len(rows) < 500:
                    break
                cursor = str((data.get("cursor") if isinstance(data, dict) else "") or rows[-1]["id"])
                if cursor in seen:
                    if warnings is not None:
                        warnings.append("bitget_tax: tax history cursor repeated")
                    return list(dedup.values())
                seen.add(cursor)
            end = start - 1
        return list(dedup.values())

    async def _fetch_transfer_bills(
        self, path: str, source: str, since_ms: int, now_ms: int, out: list[dict[str, Any]],
        warnings: list[str],
    ) -> None:
        classic = source == "v2_spot_bill"
        id_field = "billId" if classic else "orderId"
        cursor_param = "idLessThan" if classic else "cursor"
        start = since_ms
        while start <= now_ms:
            end = min(now_ms, start + BG_WINDOW_MS)
            params = {"startTime": start, "endTime": end, "limit": 100}
            try:
                while True:
                    result = await self.get(path, params)
                    rows = result.get("list") if isinstance(result, dict) else result
                    if not isinstance(rows, list):
                        raise ValueError("missing transfer list")
                    for row in rows:
                        if not isinstance(row, dict) or not (row.get(id_field) or row.get("id")):
                            raise ValueError("missing transfer ID")
                        amount = row.get("size") if row.get("size") is not None else row.get("amount")
                        ts = row.get("cTime") if classic else row.get("createdTime")
                        if (not row.get("coin") or not finite_amount(amount) or not finite_amount(ts)
                                or not row.get("businessType" if classic else "status")):
                            raise ValueError("invalid transfer fields")
                        out.append({**row, "_source": source})
                    if len(rows) < 100:
                        break
                    # Both APIs return newer IDs first. UTA takes the smallest orderId;
                    # Classic takes the oldest billId. A full page is never proof of EOF.
                    cursor = min(int(row[id_field]) for row in rows)
                    if cursor_param in params and cursor >= params[cursor_param]:
                        raise ValueError("transfer pagination did not advance")
                    params[cursor_param] = cursor
            except (BitgetApiError, ValueError, KeyError, TypeError) as exc:
                if _is_fatal_bitget_error(exc):
                    raise
                warning = f"{source}: {exc}"
                if warning not in warnings:
                    warnings.append(warning)
                if isinstance(exc, BitgetApiError) and exc.status_code in (401, 403):
                    return
            start = end + 1

    async def fetch_financial_bills(
        self,
        *,
        since_sec: int,
        account_mode: str = "UTA",
        include_tax_ledger: bool = False,
        transfer_since_sec: int | None = None,
        warnings_out: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch Bitget rebates, UTA futures tax ledger, funding records, and external deposits/withdrawals."""
        now_ms = self._clock_ms()
        t_cur = max(0, int(since_sec) * 1000)
        out: list[dict[str, Any]] = []

        transfer_warnings: list[str] = []
        transfer_start = t_cur if transfer_since_sec is None else max(0, int(transfer_since_sec) * 1000)
        sources = (("/api/v3/account/deposit-records", "v3_deposit"),
                   ("/api/v3/account/withdrawal-records", "v3_withdraw")) if account_mode == "UTA" else (
                       ("/api/v2/spot/account/bills", "v2_spot_bill"),)
        for path, source in sources:
            await self._fetch_transfer_bills(path, source, transfer_start, now_ms, out, transfer_warnings)
        if warnings_out is None and transfer_warnings:
            logger.warning("%s", "; ".join(transfer_warnings))

        if account_mode == "UTA":
            # 1. Recent UTA futures financial records & Funding Account financial records (rebate_rewards)
            uta_fin = await self._paginate_uta_cursor(
                "/api/v3/account/financial-records",
                [("category", "USDT-FUTURES"), ("limit", 100)],
                max_pages=10,
            )
            for r in uta_fin:
                out.append({**r, "_source": "v3_uta_fin"})

            fund_fin_recent = await self._paginate_uta_cursor(
                "/api/v3/account/funding-financial-records",
                [("limit", 100)],
                max_pages=10,
            )
            for r in fund_fin_recent:
                out.append({**r, "_source": "v3_funding_fin"})

            # 2. Fetch UTA futures tax ledger (full history on backfill, or latest 7d window for live Strategy/Copy runs)
            if include_tax_ledger:
                uta_tax_rows = await self._fetch_uta_tax_windows(
                    start_ms=max(t_cur, now_ms - 365 * 86400 * 1000),
                    end_ms=now_ms, warnings=transfer_warnings,
                )
            else:
                uta_tax_rows = await self._fetch_uta_tax_windows(
                    start_ms=max(t_cur, now_ms - BG_TAX_WINDOW_MS),
                    end_ms=now_ms, warnings=transfer_warnings,
                )
            out.extend(uta_tax_rows)

            if include_tax_ledger:
                for path, source, extra in (
                    ("/api/v3/account/financial-records", "v3_uta_fin", [("category", "USDT-FUTURES")]),
                    ("/api/v3/account/funding-financial-records", "v3_funding_fin", []),
                ):
                    history = await self._fetch_uta_financial_history(path, extra, t_cur, now_ms, transfer_warnings)
                    out.extend({**row, "_source": source} for row in history)

            # The spot tax archive has its own lookback.
            c_start = t_cur
            while include_tax_ledger and c_start < now_ms:
                c_end = min(now_ms, c_start + BG_WINDOW_MS)
                tax_res = await self._safe_get(
                    "/api/v2/tax/spot-record",
                    [("startTime", c_start), ("endTime", c_end), ("limit", 500)],
                    default={},
                )
                tax_rows = (
                    (tax_res.get("recordList") or tax_res.get("list") or [])
                    if isinstance(tax_res, dict)
                    else (tax_res if isinstance(tax_res, list) else [])
                )
                for tx in tax_rows or []:
                    if isinstance(tx, dict):
                        out.append({**dict(tx), "_source": "v2_spot_tax"})
                await asyncio.sleep(0.28)

                c_start = c_end + 1
            if warnings_out is not None:
                warnings_out.extend(transfer_warnings)
            return out

        if warnings_out is not None:
            warnings_out.extend(transfer_warnings)
        # Classic v2 mode
        c_start = t_cur
        while c_start < now_ms:
            c_end = min(now_ms, c_start + BG_WINDOW_MS)
            res_m = await self._safe_get(
                "/api/v2/mix/account/bill",
                [("productType", "USDT-FUTURES"), ("startTime", c_start), ("endTime", c_end), ("limit", 100)],
                default={},
            )
            rows_m = (res_m.get("bills") or []) if isinstance(res_m, dict) else (res_m if isinstance(res_m, list) else [])
            for r in rows_m or []:
                if isinstance(r, dict):
                    out.append({**dict(r), "_source": "v2_mix_bill"})
            c_start = c_end + 1
        return out

    async def fetch_symbol_fee_rates(
        self,
        symbols: Sequence[str],
        *,
        account_mode: str = "UTA",
    ) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for sym in sorted({s.strip().upper() for s in symbols if s and s.strip()}):
            res = None
            if account_mode == "UTA":
                res = await self._safe_get(
                    "/api/v3/account/fee-rate",
                    [("category", "USDT-FUTURES"), ("symbol", sym)],
                    default=None,
                )
                if not isinstance(res, dict) or (res.get("makerFeeRate") is None and res.get("takerFeeRate") is None):
                    res = await self._safe_get(
                        "/api/v3/user/fee-rate",
                        [("category", "USDT-FUTURES"), ("symbol", sym)],
                        default={},
                    )
            else:
                res = await self._safe_get(
                    "/api/v2/common/trade-rate",
                    [("symbol", sym), ("businessType", "mix")],
                    default={},
                )
            if isinstance(res, dict) and (res.get("makerFeeRate") is not None or res.get("takerFeeRate") is not None):
                out[sym] = {
                    "makerFeeRate": str(res.get("makerFeeRate") or "0"),
                    "takerFeeRate": str(res.get("takerFeeRate") or "0"),
                }
        return out
