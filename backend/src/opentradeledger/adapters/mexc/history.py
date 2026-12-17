from __future__ import annotations

from typing import Any, Mapping

from opentradeledger.adapters.balance_validation import finite_amount
from opentradeledger.adapters.mexc.transport import (
    _DAY_MS,
    SPOT_HISTORY_DAYS,
    MexcApiError,
    MexcTransport,
    _is_fatal_mexc_error,
    logger,
)


class MexcHistory(MexcTransport):
    """Page through exchange history using the authenticated transport."""

    async def fetch_history_positions(self, *, since_sec: int, max_pages: int = 20) -> list[dict[str, Any]]:
        """Paginate closed positions from `/api/v1/private/position/list/history_positions`."""
        since_ms = int(since_sec) * 1000
        seen: dict[str, dict[str, Any]] = {}
        for page_num in range(1, max_pages + 1):
            res = await self.futures_request(
                "GET",
                "/api/v1/private/position/list/history_positions",
                [("page_num", page_num), ("page_size", 100)],
                signed=True,
            )
            rows = (res.get("data") or []) if isinstance(res, Mapping) else []
            if not isinstance(rows, list) or not rows:
                break
            oldest_ms = None
            for r in rows:
                pid = str(r.get("positionId") or "")
                ut = int(float(r.get("updateTime") or r.get("createTime") or 0))
                if pid:
                    seen[pid] = dict(r)
                if oldest_ms is None or ut < oldest_ms:
                    oldest_ms = ut
            if len(rows) < 100 or (oldest_ms is not None and oldest_ms < since_ms):
                break
        return list(seen.values())

    async def fetch_order_deals(self, *, since_sec: int, max_pages: int = 30) -> list[dict[str, Any]]:
        """Paginate execution fills from `/api/v1/private/order/list/order_deals`."""
        since_ms = int(since_sec) * 1000
        seen: dict[str, dict[str, Any]] = {}
        for page_num in range(1, max_pages + 1):
            res = await self.futures_request(
                "GET",
                "/api/v1/private/order/list/order_deals",
                [("page_num", page_num), ("page_size", 100)],
                signed=True,
            )
            rows = (res.get("data") or []) if isinstance(res, Mapping) else []
            if not isinstance(rows, list) or not rows:
                break
            oldest_ms = None
            for r in rows:
                did = str(r.get("id") or "")
                ts = int(float(r.get("timestamp") or 0))
                if did:
                    seen[did] = dict(r)
                if oldest_ms is None or ts < oldest_ms:
                    oldest_ms = ts
            if len(rows) < 100 or (oldest_ms is not None and oldest_ms < since_ms):
                break
        return list(seen.values())

    async def fetch_history_orders(self, *, since_sec: int, max_pages: int = 30) -> list[dict[str, Any]]:
        """Paginate historical orders (`positionId`, `makerFeeRate`, `takerFeeRate`, `externalOid`)."""
        since_ms = int(since_sec) * 1000
        seen: dict[str, dict[str, Any]] = {}
        for page_num in range(1, max_pages + 1):
            res = await self.futures_request(
                "GET",
                "/api/v1/private/order/list/history_orders",
                [("page_num", page_num), ("page_size", 100)],
                signed=True,
            )
            rows = (res.get("data") or []) if isinstance(res, Mapping) else []
            if not isinstance(rows, list) or not rows:
                break
            oldest_ms = None
            for r in rows:
                oid = str(r.get("orderId") or "")
                ut = int(float(r.get("updateTime") or r.get("createTime") or 0))
                if oid:
                    seen[oid] = dict(r)
                if oldest_ms is None or ut < oldest_ms:
                    oldest_ms = ut
            if len(rows) < 100 or (oldest_ms is not None and oldest_ms < since_ms):
                break
        return list(seen.values())

    async def fetch_funding_records(self, *, since_sec: int, max_pages: int = 15) -> list[dict[str, Any]]:
        """Paginate funding settlements from `/api/v1/private/position/funding_records`."""
        since_ms = int(since_sec) * 1000
        seen: dict[str, dict[str, Any]] = {}
        for page_num in range(1, max_pages + 1):
            res = await self.futures_request(
                "GET",
                "/api/v1/private/position/funding_records",
                [("page_num", page_num), ("page_size", 100)],
                signed=True,
            )
            data_obj = res.get("data") if isinstance(res, Mapping) else None
            rows = (data_obj.get("resultList") if isinstance(data_obj, Mapping) else data_obj) or []
            if not isinstance(rows, list) or not rows:
                break
            oldest_ms = None
            for r in rows:
                fid = str(r.get("id") or f"{r.get('symbol')}_{r.get('settleTime')}")
                st = int(float(r.get("settleTime") or 0))
                seen[fid] = dict(r)
                if oldest_ms is None or st < oldest_ms:
                    oldest_ms = st
            if len(rows) < 100 or (oldest_ms is not None and oldest_ms < since_ms):
                break
        return list(seen.values())

    async def _fetch_spot_transfer_history(
        self, *, path: str, source: str, prefix: str, time_field: str,
        since_ms: int, until_ms: int, items: dict[str, dict[str, Any]], warnings: list[str],
    ) -> None:
        # The API has a 7-day request limit, 90-day retention, and no offset.
        # Query the oldest window first while it is still available.
        retention_ms = SPOT_HISTORY_DAYS * _DAY_MS
        start = max(since_ms, int(self._clock_ms()) - retention_ms)
        retried_retention_edge = False
        limit = 1000
        while start <= until_ms:
            end = min(until_ms, start + 6 * _DAY_MS - 1)
            pending = [(start, end)]
            while pending:
                left, right = pending.pop()
                try:
                    rows = await self.spot_request(
                        "GET", path, [("startTime", left), ("endTime", right), ("limit", limit)], signed=True,
                    )
                    if not isinstance(rows, list):
                        raise MexcApiError("expected a list of transfers", code=rows.get("code") if isinstance(rows, Mapping) else None)
                    times = []
                    for row in rows:
                        ts = int(row[time_field])
                        if not left <= ts <= right:
                            raise ValueError("transfer timestamp outside requested window")
                        row_id = row.get("id") or row.get("txId")
                        if not row_id or not row.get("coin") or row.get("status") in (None, ""):
                            raise ValueError("missing transfer ID, coin, or status")
                        amount = row.get("amount")
                        if not finite_amount(amount) or float(amount) < 0:
                            raise ValueError("invalid transfer amount")
                        key = f"{prefix}_{row_id}"
                        items[key] = {**row, "_source": source, "_key": key, "_time_ms": ts}
                        times.append(ts)
                    if len(rows) >= limit:
                        if left == right:
                            raise ValueError("page limit reached within one millisecond")
                        # Partition inclusive windows without skipping tied timestamps.
                        pivot = (min(times) + max(times)) // 2
                        if not left <= pivot < right:
                            pivot = (left + right) // 2
                        pending.extend([(pivot + 1, right), (left, pivot)])
                except Exception as exc:
                    if isinstance(exc, MexcApiError) and (exc.status_code in (401, 403) or str(exc.code) == "700007"):
                        warnings.append(f"MEXC {source}: permission denied")
                        return
                    if _is_fatal_mexc_error(exc):
                        raise
                    # In flight, the oldest milliseconds may expire. Retry the
                    # remainder of that one window before moving to the next.
                    floor = int(self._clock_ms()) - retention_ms
                    if (isinstance(exc, MexcApiError) and str(exc.code) == "33333"
                            and not retried_retention_edge and left <= floor < right):
                        retried_retention_edge = True
                        pending.append((min(floor + 1000, right), right))
                        continue
                    warnings.append(f"MEXC {source} [{left}, {right}]: {exc}")
            start = end + 1

    async def fetch_cashflows_and_rebates(
        self,
        *,
        since_sec: int,
        do_full: bool = False,
        spot_since_sec: int | None = None,
        warnings_out: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch Futures transfer records (`ContractHold_` daily yield + capital IN/OUT) and Spot rebates/deposits/withdrawals."""
        since_ms = int(since_sec) * 1000
        now_ms = int(self._clock_ms())
        items: dict[str, dict[str, Any]] = {}

        # 1. Futures transfer_record
        max_tr_pages = 20 if do_full else 4
        for page_num in range(1, max_tr_pages + 1):
            res = await self.futures_request(
                "GET",
                "/api/v1/private/account/transfer_record",
                [("page_num", page_num), ("page_size", 100)],
                signed=True,
            )
            data_obj = res.get("data") if isinstance(res, Mapping) else None
            rows = (data_obj.get("resultList") if isinstance(data_obj, Mapping) else data_obj) or []
            if not isinstance(rows, list) or not rows:
                break
            oldest_ms = None
            for r in rows:
                tid = str(r.get("id") or r.get("txid") or "")
                ct = int(float(r.get("createTime") or 0))
                k = f"fut_tr_{tid}"
                items[k] = {**dict(r), "_source": "fut_transfer", "_key": k, "_time_ms": ct}
                if oldest_ms is None or ct < oldest_ms:
                    oldest_ms = ct
            if len(rows) < 100 or (oldest_ms is not None and oldest_ms < since_ms):
                break

        # 2. Check Spot rebate kickback & detail (real-time commission return if user ever activates referral kickback)
        reb_windows = 6 if do_full else 1
        for w in range(reb_windows):
            t1 = now_ms - w * 28 * 86400 * 1000
            t0 = max(since_ms, t1 - 28 * 86400 * 1000)
            if t1 <= since_ms:
                break
            for r_path, r_src in (
                ("/api/v3/rebate/detail/kickback", "spot_kickback"),
                ("/api/v3/rebate/detail", "spot_rebate"),
            ):
                try:
                    rb = await self.spot_request(
                        "GET",
                        r_path,
                        [("startTime", t0), ("endTime", t1)],
                        signed=True,
                    )
                    rows_rb = (rb.get("data") if isinstance(rb, Mapping) else rb) or []
                    if isinstance(rows_rb, list):
                        for idx_r, rr in enumerate(rows_rb):
                            ts_r = int(float(rr.get("createTime") or rr.get("time") or t1))
                            rk = f"{r_src}_{ts_r}_{rr.get('asset') or rr.get('coin')}_{rr.get('amount') or rr.get('rebateAmount')}_{idx_r}"
                            items[rk] = {**dict(rr), "_source": r_src, "_key": rk, "_time_ms": ts_r}
                except Exception as exc:
                    if _is_fatal_mexc_error(exc):
                        raise
                    logger.debug("MEXC %s check skipped: %s", r_path, exc)

        # 2b. Check Universal Transfer (`/api/v3/capital/transfer`) for Spot <-> RealStocks (`STOCK`/`TRADFI`) flows
        for tr_dir in (("SPOT", "STOCK"), ("STOCK", "SPOT")):
            try:
                q_tr: list[tuple[str, str | int | float]] = [
                    ("fromAccountType", tr_dir[0]),
                    ("toAccountType", tr_dir[1]),
                    ("startTime", since_ms),
                    ("endTime", now_ms),
                    ("size", 100),
                ]
                ut_res = await self.spot_request("GET", "/api/v3/capital/transfer", q_tr, signed=True)
                ut_rows = (
                    (ut_res.get("rows") or ut_res.get("data") or [])
                    if isinstance(ut_res, Mapping)
                    else (ut_res if isinstance(ut_res, list) else [])
                )
                if isinstance(ut_rows, list):
                    for ur in ut_rows:
                        if not isinstance(ur, Mapping):
                            continue
                        ts_u = int(float(ur.get("timestamp") or ur.get("createTime") or now_ms))
                        tid_u = str(ur.get("tranId") or ur.get("id") or f"{ts_u}_{ur.get('amount')}")
                        uk = f"uni_tr_{tid_u}"
                        items[uk] = {**dict(ur), "_source": "universal_transfer", "_key": uk, "_time_ms": ts_u}
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                logger.debug("MEXC universal transfer check skipped: %s", exc)

        spot_warnings: list[str] = []
        for path, source, prefix, time_field in (
            ("/api/v3/capital/deposit/hisrec", "spot_deposit", "spot_dep", "insertTime"),
            ("/api/v3/capital/withdraw/history", "spot_withdraw", "spot_wd", "applyTime"),
        ):
            await self._fetch_spot_transfer_history(
                path=path, source=source, prefix=prefix, time_field=time_field,
                since_ms=since_ms if spot_since_sec is None else spot_since_sec * 1000,
                until_ms=now_ms, items=items, warnings=spot_warnings,
            )
        if warnings_out is not None:
            warnings_out.extend(spot_warnings)
        elif spot_warnings:
            logger.warning("%s", "; ".join(spot_warnings))

        return list(items.values())
