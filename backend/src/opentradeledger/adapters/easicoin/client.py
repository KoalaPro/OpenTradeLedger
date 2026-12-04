"""Strictly read-only EasiCoin (易币) REST client (`GET` only, explicit path whitelist)."""

from __future__ import annotations

from functools import partial

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.balance_validation import wallet_rows
from opentradeledger.adapters.compat_creds import EasiCoinCredentials
from opentradeledger.adapters.easicoin.identity import EasiCoinIdentityError, account_uid
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

logger = logging.getLogger("gate_manual.easicoin")

WINDOW_DAYS_MS = 29 * 86400 * 1000
_MISSING = object()


def _balance_rows(payload: Any) -> Any:
    data = payload.get("data") if isinstance(payload, dict) else None
    return data.get("list") if isinstance(data, dict) else data


valid_spot_balances = partial(wallet_rows, names=("token_name", "coin"), amounts=("balance", "available"))
valid_funding_balances = partial(
    wallet_rows, names=("coin", "token_name"), amounts=("total_equity", "available_balance", "balance"),
)


def _extract_easicoin_futures_balances(payload: Any) -> list[dict[str, Any]]:
    rows = _balance_rows(payload)
    if not wallet_rows(
        rows, names=("coin",), amounts=("equity", "wallet_balance"), optional=("available_balance", "unrealised_pnl"),
    ):
        raise EasiCoinApiError(200, "/futures/private/v1/account/balance", "Malformed futures balance payload")
    return rows


def _extract_easicoin_funding_balances(payload: Any) -> Optional[list[dict[str, Any]]]:
    rows = _balance_rows(payload)
    return rows if valid_funding_balances(rows) else None


def _extract_easicoin_spot_balances(payload: Any) -> Optional[list[dict[str, Any]]]:
    rows = _balance_rows(payload)
    return rows if valid_spot_balances(rows) else None


_ALLOWED_GET_PATHS = frozenset(
    {
        "/futures/public/v1/market/time",
        "/futures/public/v1/market/tickers",
        "/futures/public/v1/instruments",
        "/asset-api/account/private/v1/userid",
        "/asset-api/account/private/v1/get-funding-account-balance",
        "/asset-api/account/private/v1/user-transfer-rercord/page",
        "/spot-api/account/private/v1/balance",
        "/spot-api/account/private/v1/bills",
        "/spot-api/market/public/v1/tickers",
        "/futures/private/v1/account/balance",
        "/futures/private/v1/account/fee-rate",
        "/futures/private/v1/position/list",
        "/futures/private/v1/position/closed-pnl",
        "/futures/private/v1/trade/activity-orders",
        "/futures/private/v1/trade/orders",
        "/futures/private/v1/trade/fills",
    }
)


class EasiCoinApiError(RuntimeError):
    """Raised on HTTP >= 400 or non-zero EasiCoin business status code."""

    def __init__(self, status_code: int, path: str, detail: Any) -> None:
        self.status_code = status_code
        self.path = path
        self.detail = detail
        super().__init__(f"EasiCoin GET {path} failed ({status_code}): {detail}")


def _is_fatal_easicoin_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, EasiCoinApiError):
        if exc.status_code == 0 or exc.status_code == 429 or exc.status_code >= 500:
            return True
        if isinstance(exc.detail, dict):
            code_str = str(exc.detail.get("code") or "").strip()
            if code_str in {"429", "500", "502", "503", "504", "-1003", "10006", "10016"}:
                return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 5",
            "http 429",
            "rate limit",
            "too frequent",
            "too many",
            "busy",
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "internal server error",
            "timed out",
            "timeout",
        )
    )


class EasiCoinReadOnlyClient:
    """HMAC-SHA256 hex signed strictly read-only client for EasiCoin (`https://api.easicoin.io`)."""

    def __init__(
        self,
        credentials: EasiCoinCredentials,
        *,
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 14.0,
        recv_window_ms: int = 10000,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.credentials = credentials
        self.recv_window_ms = int(recv_window_ms)
        self._custom_clock_ms = clock_ms
        self._time_offset_ms: int = 0
        self._last_time_sync_mono: float = 0.0
        self._transfer_warnings: list[str] = []
        self.trade_history_warnings: dict[str, str] = {}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=credentials.base_url,
            timeout=httpx.Timeout(timeout_sec, connect=7.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _now_ms(self) -> int:
        if self._custom_clock_ms is not None:
            return int(self._custom_clock_ms())
        return int(time.time() * 1000) + self._time_offset_ms

    async def _ensure_time_sync(self) -> None:
        if self._custom_clock_ms is not None:
            return
        if (time.monotonic() - self._last_time_sync_mono) < 60.0:
            return
        try:
            payload = await self._request("GET", "/futures/public/v1/market/time", signed=False)
            srv_ms: Optional[int] = None
            if isinstance(payload, dict):
                top_t = payload.get("time")
                if top_t is not None:
                    v = int(top_t)
                    srv_ms = v * 1000 if v < 10_000_000_000 else v
                elif isinstance(payload.get("data"), dict) and payload["data"].get("time") is not None:
                    v = int(payload["data"]["time"])
                    srv_ms = v * 1000 if v < 10_000_000_000 else v
            if srv_ms is not None:
                self._time_offset_ms = srv_ms - int(time.time() * 1000)
                self._last_time_sync_mono = time.monotonic()
        except Exception as exc:
            logger.debug("EasiCoin server time sync skipped: %s", exc)

    async def _request(
        self,
        method: str,
        path: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        if method.upper() != "GET":
            raise ReadOnlyGuardError(
                f"EasiCoinReadOnlyClient strictly forbids non-GET method {method!r} on {path!r}"
            )
        clean_path = "/" + path.lstrip("/")
        if clean_path not in _ALLOWED_GET_PATHS:
            raise ReadOnlyGuardError(
                f"EasiCoinReadOnlyClient blocked non-whitelisted path {clean_path!r}"
            )

        if signed:
            await self._ensure_time_sync()

        filtered: list[tuple[str, str]] = [
            (k, str(v)) for k, v in query_params if v is not None and str(v) != ""
        ]
        query_str = urlencode(filtered)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if signed:
            ts_str = str(self._now_ms())
            recv_str = str(self.recv_window_ms)
            sign_payload = f"{ts_str}{self.credentials.api_key}{recv_str}{query_str}"
            signature = hmac.new(
                self.credentials.api_secret.encode("utf-8"),
                sign_payload.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["Access-Key"] = self.credentials.api_key
            headers["Access-Timestamp"] = ts_str
            headers["Recv-Window"] = recv_str
            headers["Access-Sign"] = signature

        rel_url = f"{clean_path}?{query_str}" if query_str else clean_path
        url = rel_url if self._owns_client else f"{self.credentials.base_url}{rel_url}"
        resp = await self._client.request("GET", url, headers=headers)
        is_json = "json" in resp.headers.get("content-type", "").lower()
        payload = resp.json() if (is_json and resp.content) else resp.text
        if resp.status_code >= 400:
            raise EasiCoinApiError(resp.status_code, clean_path, payload)
        if isinstance(payload, dict):
            code = payload.get("code")
            if code not in (0, "0", None):
                raise EasiCoinApiError(resp.status_code, clean_path, payload)
        return payload

    async def raw_get(
        self,
        path: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        return await self._request("GET", path, query_params, signed=signed)

    async def _safe_get(
        self,
        path: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
        default: Any = None,
        field_name: str = "",
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> Any:
        try:
            return await self.raw_get(path, query_params, signed=signed)
        except Exception as exc:
            if _is_fatal_easicoin_error(exc):
                raise
            logger.warning("EasiCoin optional GET %s failed: %s", path, exc)
            if warnings is not None:
                warnings.append(f"{field_name or path}: {exc}")
            if failed_fields is not None and field_name and field_name not in failed_fields:
                failed_fields.append(field_name)
            return default

    async def fetch_live_overview_bundle(self) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        uid_response = await self.raw_get("/asset-api/account/private/v1/userid")
        uid_data = uid_response.get("data") if isinstance(uid_response, dict) else None
        uid = account_uid(uid_data.get("userid")) if isinstance(uid_data, dict) else ""
        if not uid:
            raise EasiCoinIdentityError("ACCOUNT_UID_UNAVAILABLE")
        fut_bal_res = await self.raw_get("/futures/private/v1/account/balance")
        futures_list = _extract_easicoin_futures_balances(fut_bal_res)
        pos_res = await self._safe_get(
            "/futures/private/v1/position/list",
            [("coin", "USDT")],
            default={},
            field_name="futures_positions",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        open_ord_res = await self._safe_get(
            "/futures/private/v1/trade/activity-orders",
            [("coin", "USDT")],
            default={},
            field_name="futures_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        fund_res = await self._safe_get(
            "/asset-api/account/private/v1/get-funding-account-balance",
            default=_MISSING,
            field_name="funding_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        spot_res = await self._safe_get(
            "/spot-api/account/private/v1/balance",
            default=_MISSING,
            field_name="spot_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        fee_res = await self._safe_get(
            "/futures/private/v1/account/fee-rate",
            default={},
            field_name="fee_rates",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        tickers_res = await self._safe_get(
            "/futures/public/v1/market/tickers",
            signed=False,
            default={},
            field_name="tickers",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        funding_list: list[dict[str, Any]] = []
        if fund_res is not _MISSING:
            parsed_funding = _extract_easicoin_funding_balances(fund_res)
            if parsed_funding is None:
                if "funding_balances" not in failed_fields:
                    failed_fields.append("funding_balances")
                warnings.append("funding_balances: malformed response structure")
                invalid_wallet_fields.append("funding_balances")
            else:
                funding_list = parsed_funding

        spot_list: list[dict[str, Any]] = []
        if spot_res is not _MISSING:
            parsed_spot = _extract_easicoin_spot_balances(spot_res)
            if parsed_spot is None:
                if "spot_balances" not in failed_fields:
                    failed_fields.append("spot_balances")
                warnings.append("spot_balances: malformed response structure")
                invalid_wallet_fields.append("spot_balances")
            else:
                spot_list = parsed_spot

        tickers_data = (tickers_res or {}).get("data") if isinstance(tickers_res, dict) else None
        tickers_list = (
            list(tickers_data.get("list") or [])
            if isinstance(tickers_data, dict)
            else (list(tickers_data) if isinstance(tickers_data, list) else [])
        )

        # Fallback: if daily red-packet / spot altcoins have no futures contract, query EasiCoin public spot ticker
        covered_bases: set[str] = {"USDT", "USDC", "USD1", "USD"}
        for tk in tickers_list:
            sym_u = str(tk.get("symbol") or "").upper()
            if not sym_u.endswith("USDT"):
                continue
            b_sym = sym_u[:-4]
            covered_bases.add(b_sym)
            for pfx in ("1000000", "100000", "10000", "1000", "100"):
                if b_sym.startswith(pfx) and len(b_sym) > len(pfx):
                    covered_bases.add(b_sym[len(pfx):])

        held_altcoins: set[str] = set()
        for fnd in funding_list:
            if float(fnd.get("total_equity") or fnd.get("available_balance") or 0) > 0:
                c_name = str(fnd.get("coin") or "").upper()
                if c_name and c_name not in covered_bases:
                    held_altcoins.add(c_name)
        for spb in spot_list:
            if float(spb.get("balance") or spb.get("available") or 0) > 0:
                c_name = str(spb.get("token_name") or spb.get("coin") or "").upper()
                if c_name and c_name not in covered_bases:
                    held_altcoins.add(c_name)

        for alt_c in sorted(held_altcoins)[:15]:
            sp_tk = await self._safe_get(
                "/spot-api/market/public/v1/tickers",
                [("symbol_name", f"{alt_c}USDT")],
                signed=False,
                default={},
            )
            sp_data = (sp_tk or {}).get("data") if isinstance(sp_tk, dict) else None
            if isinstance(sp_data, dict) and sp_data.get("last_price"):
                tickers_list.append({"symbol": f"{alt_c}USDT", "last_price": str(sp_data["last_price"])})

        held_ec_stocks: set[str] = set()
        for fnd in funding_list:
            if float(fnd.get("total_equity") or fnd.get("available_balance") or 0) > 0:
                c_nm = str(fnd.get("coin") or "").strip().upper()
                if classify_spot_stock_token(c_nm, exchange="EASICOIN"):
                    held_ec_stocks.add(c_nm)
        for spb in spot_list:
            if float(spb.get("balance") or spb.get("available") or 0) > 0:
                c_nm = str(spb.get("token_name") or spb.get("coin") or "").strip().upper()
                if classify_spot_stock_token(c_nm, exchange="EASICOIN"):
                    held_ec_stocks.add(c_nm)

        spot_stock_fills: dict[str, list[dict[str, Any]]] = {}
        if held_ec_stocks:
            bills_res = await self._safe_get(
                "/spot-api/account/private/v1/bills",
                [("limit", 100)],
                default={},
                field_name="stock_bundle",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            b_data = (bills_res or {}).get("data")
            b_rows = b_data.get("list") if isinstance(b_data, dict) else (b_data if isinstance(b_data, list) else [])
            for br in b_rows or []:
                if isinstance(br, dict):
                    c_b = str(br.get("token_name") or br.get("coin") or "").strip().upper()
                    if c_b in held_ec_stocks and str(br.get("type") or "").lower() in ("buy", "sell", "trade", ""):
                        spot_stock_fills.setdefault(c_b, []).append(dict(br))

        # Account-wide bills also include the debit after the last share was sold.
        # Only query when the venue has confirmed spot equity listings.
        stock_bills = []
        if VENUE_STOCK_LISTINGS.get("EASICOIN"):
            now = self._now_ms()
            intervals = [(max(0, now - 90 * 86400_000 + 1), now)]
            while intervals:
                left, right = intervals.pop()
                res = await self._safe_get(
                    "/spot-api/account/private/v1/bills",
                    [("start_time", left), ("end_time", right), ("limit", 100)], warnings=warnings,
                )
                rows = _balance_rows(res)
                if not isinstance(rows, list):
                    warnings.append("stock bills: incomplete history")
                    break
                for bill in rows:
                    if isinstance(bill, dict) and classify_spot_stock_token(bill.get("token_name"), exchange="EASICOIN"):
                        stock_bills.append(bill)
                if len(rows) < 100:
                    continue
                if left >= right or not all(isinstance(r, dict) and str(r.get("create_time")).isdecimal()
                                            and left <= int(r["create_time"]) <= right for r in rows):
                    warnings.append("stock bills: full window with no timestamp progress")
                    break
                middle = (left + right) // 2
                intervals.extend([(middle + 1, right), (left, middle)])

        out: dict[str, Any] = {
            "userid": uid,
            "futures_balances": futures_list,
            "funding_balances": funding_list,
            "spot_balances": spot_list,
            "futures_positions": list(((pos_res or {}).get("data") or {}).get("list") or []),
            "futures_open_orders": list(((open_ord_res or {}).get("data") or {}).get("list") or []),
            "fee_rates": list(((fee_res or {}).get("data") or {}).get("list") or []),
            "tickers": tickers_list,
            "stock_bundle": {"spot_stock_fills": spot_stock_fills, "spot_stock_bills": stock_bills},
        }
        if invalid_wallet_fields:
            out["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _trade_history(
        self, stream: str, path: str, time_field: str, id_field: str, since_sec: int, max_pages: int,
    ) -> list[dict[str, Any]]:
        self.trade_history_warnings.pop(stream, None)
        out: list[dict[str, Any]] = []
        cursor = ""
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        expected = 0
        oldest = float("inf")
        pages_without_progress = 0
        while True:
            params: list[tuple[str, Optional[str | int]]] = [("coin", "USDT"), ("limit", 100)]
            if cursor:
                params.append(("cursor", cursor))
            try:
                res = await self.raw_get(path, params)
            except EasiCoinApiError as exc:
                if stream != "orders" or _is_fatal_easicoin_error(exc):
                    raise
                self.trade_history_warnings[stream] = f"{stream}: {exc}"
                break
            data = res.get("data") if isinstance(res, dict) else None
            rows = data.get("list") if isinstance(data, dict) else None
            next_cursor = str(data.get("next_page_cursor") or "").strip() if isinstance(data, dict) else ""
            # Successful exhausted EasiCoin pages can explicitly return null or []
            # and echo the cursor we just sent. Missing list is a different response.
            if (rows is None and isinstance(data, dict) and "list" in data
                    and str(res.get("code")) == "0" and next_cursor in ("", cursor)):
                rows = []
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                self.trade_history_warnings[stream] = f"{stream}: malformed history page"
                break
            if str(data.get("total")).isdecimal():
                expected = max(expected, int(data["total"]))
            for row in rows:
                rid = str(row.get(id_field) or "")
                if rid and rid in seen_ids:
                    continue
                if rid:
                    seen_ids.add(rid)
                out.append(row)
            page_oldest = min((int(float(row.get(time_field) or 0)) for row in rows), default=0)
            if 0 < page_oldest < since_sec:
                break
            echoed_empty = not rows and cursor and next_cursor == cursor and str(res.get("code")) == "0"
            if not next_cursor or echoed_empty:
                if len(out) < expected:
                    self.trade_history_warnings[stream] = f"{stream}: incomplete history ({len(out)}/{expected})"
                break
            if not rows or next_cursor in seen_cursors:
                self.trade_history_warnings[stream] = f"{stream}: incomplete history (cursor did not advance)"
                break
            if 0 < page_oldest < oldest:
                oldest = page_oldest
                pages_without_progress = 0
            else:
                pages_without_progress += 1
                if pages_without_progress >= max_pages:
                    self.trade_history_warnings[stream] = f"{stream}: pagination limit without timestamp progress"
                    break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return out

    async def fetch_closed_pnl(self, *, since_sec: int, max_pages: int = 30) -> list[dict[str, Any]]:
        return await self._trade_history("closed_pnl", "/futures/private/v1/position/closed-pnl",
                                         "created_at", "order_id", since_sec, max_pages)

    async def fetch_trade_fills(self, *, since_sec: int, max_pages: int = 50) -> list[dict[str, Any]]:
        return await self._trade_history("fills", "/futures/private/v1/trade/fills",
                                         "exec_time", "exec_id", since_sec, max_pages)

    async def fetch_orders_history(self, *, since_sec: int, max_pages: int = 20) -> list[dict[str, Any]]:
        return await self._trade_history("orders", "/futures/private/v1/trade/orders",
                                         "created_time", "order_id", since_sec, max_pages)

    async def fetch_transfers(self, *, since_sec: int, max_windows: int = 13) -> list[dict[str, Any]]:
        self._transfer_warnings = []
        now_ms = self._now_ms()
        since_ms = int(since_sec) * 1000
        out: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for w in range(max_windows):
            if w > 0 and self._owns_client:
                await asyncio.sleep(0.25)
            end_ms = now_ms - w * WINDOW_DAYS_MS
            if end_ms < since_ms:
                break
            start_ms = max(since_ms - 86400 * 1000, end_ms - WINDOW_DAYS_MS)
            page_num = 1
            last_time_progress = 1
            oldest, newest = float("inf"), float("-inf")
            total: int | None = None
            window_ids: set[str] = set()
            while True:
                res = await self._safe_get(
                    "/asset-api/account/private/v1/user-transfer-rercord/page",
                    [
                        ("start_time", start_ms),
                        ("end_time", end_ms),
                        ("page_num", page_num),
                        ("page_size", 100),
                    ],
                    default=_MISSING,
                    warnings=self._transfer_warnings,
                    field_name="transfers",
                )
                if res is _MISSING:
                    break
                data = (res or {}).get("data") if isinstance(res, dict) else None
                rows = data.get("list") if isinstance(data, dict) else data
                if not isinstance(rows, list):
                    self._transfer_warnings.append(f"transfers: malformed page {page_num} in window [{start_ms}, {end_ms}]")
                    break
                total_raw = data.get("total") if isinstance(data, dict) else None
                if str(total_raw).isdecimal():
                    total = max(total or 0, int(total_raw))
                previous_count = len(window_ids)
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    timestamp = float(r.get("time") or 0)
                    if timestamp > 0 and (timestamp < oldest or timestamp > newest):
                        oldest, newest = min(oldest, timestamp), max(newest, timestamp)
                        last_time_progress = page_num
                    tid = str(r.get("transfer_id") or r.get("id") or "").strip()
                    dedup_k = (
                        f"id:{tid}"
                        if tid
                        else f"comp:{int(float(r.get('time') or 0))}_{r.get('coin')}_{r.get('amount')}_{r.get('from_wallet')}_{r.get('to_wallet')}_{r.get('transfer_status')}"
                    )
                    window_ids.add(dedup_k)
                    if dedup_k not in seen_keys:
                        seen_keys.add(dedup_k)
                        out.append(dict(r))
                if total is not None and len(window_ids) >= total:
                    break
                if len(rows) < 100 or len(window_ids) == previous_count:
                    if total is not None or len(rows) == 100:
                        self._transfer_warnings.append(
                            f"transfers: incomplete page {page_num} in window [{start_ms}, {end_ms}]"
                        )
                    break
                # Some responses omit total. Continue while dated rows advance,
                # but stop an unbounded stream of distinct IDs at the same timestamp.
                if total is None and page_num - last_time_progress >= 49:
                    self._transfer_warnings.append(
                        f"transfers: pagination limit (50 pages / 5000 rows) without timestamp progress in window [{start_ms}, {end_ms}]"
                    )
                    break
                page_num += 1
        return out
