from __future__ import annotations

import asyncio
import hmac
import logging
import time
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode, urlsplit

import httpx

from opentradeledger.adapters.balance_validation import has_amount, wallet_rows
from opentradeledger.adapters.binance.hk_stocks import HK
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.adapters.read_transport import TRANSIENT_READ_ERRORS, retry_read_get
from opentradeledger.security.readonly_guard import ReadOnlyGuardError


def _parse_utc_str_ms(raw: str) -> int:
    val = (raw or "").strip()
    if not val:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return int(datetime.strptime(val, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    return 0


logger = logging.getLogger("gate_manual.binance")
INCOME_WINDOW_MS = 14 * 86400 * 1000
UM_TRADE_WINDOW_MS = 7 * 86400 * 1000 - 1000
CAPITAL_WINDOW_MS = 89 * 86400 * 1000
SAPI_30D_WINDOW_MS = 29 * 86400 * 1000
C2C_HISTORY_MS = 180 * 86400 * 1000
C2C_PATH = "/sapi/v1/c2c/orderMatch/listUserOrderHistory"
C2C_UNSETTLED_STATUSES = {
    "PENDING", "TRADING", "BUYER_PAYED", "DISTRIBUTING",
    "IN_APPEAL", "CANCELLED", "CANCELLED_BY_SYSTEM",
}
TRANSFER_HISTORY_MS = 180 * 86400 * 1000
_MISSING = object()
valid_spot_balances = partial(wallet_rows, names=("asset",), amounts=("free",), optional=("locked",))


def valid_wallet_balances(res: Any) -> bool:
    return wallet_rows(res, names=("walletName",), amounts=("balance",))


def _is_valid_binance_spot_account(res: Any) -> bool:
    if not isinstance(res, dict):
        return False
    rows = res.get("balances")
    return valid_spot_balances(rows)


def _is_valid_binance_papi_account(res: Any) -> bool:
    return has_amount(res, "accountEquity", "actualEquity")


def _is_valid_binance_fapi_account(res: Any) -> bool:
    return has_amount(res, "totalMarginBalance", "totalWalletBalance")


_SPOT_FALLBACK_BASES = (
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api3.binance.com",
)
_ALLOWED_GET_PATHS = frozenset(
    {
        # Spot & SAPI
        "/sapi/v1/simple-earn/flexible/position",
        "/sapi/v1/sub-account/list",
        "/sapi/v1/sub-account/status",
        "/sapi/v4/sub-account/assets",
        "/sapi/v1/sub-account/margin/account",
        "/sapi/v2/sub-account/futures/account",
        "/sapi/v1/sub-account/universalTransfer",
        "/sapi/v1/sub-account/sub/transfer/history",
        "/sapi/v1/sub-account/futures/internalTransfer",
        "/api/v3/time",
        "/api/v3/account",
        "/api/v3/klines",
        "/api/v3/ticker/price",
        "/api/v3/myTrades",
        "/sapi/v1/asset/wallet/balance",
        "/sapi/v1/asset/transfer",
        "/sapi/v1/copyTrading/futures/userStatus",
        "/sapi/v1/bnbBurn",
        "/sapi/v1/capital/deposit/hisrec",
        "/sapi/v1/capital/withdraw/history",
        C2C_PATH,
        "/sapi/v1/convert/tradeFlow",
        "/sapi/v1/pay/transactions",
        # Binance Stocks & Tokenized Equities (strictly read-only GET)
        "/sapi/v1/equity/market/exchangeInfo",
        "/sapi/v1/equity/market/tokenized-assets",
        "/sapi/v1/equity/market/quote",
        "/sapi/v1/equity/order/open-orders",
        "/sapi/v1/equity/order/history",
        "/sapi/v1/equity/order/detail",
        "/sapi/v1/equity/trade/history",
        "/sapi/v1/equity/tokenized/history",
        "/sapi/v1/equity/corp-action/history",
        HK + "/market/tokenized-assets",
        HK + "/market/quote",
        HK + "/fx/rate",
        HK + "/trade/history",
        HK + "/tokenized/history",
        # Portfolio Margin (Unified Account)
        "/papi/v1/account",
        "/papi/v1/balance",
        "/papi/v1/um/account",
        "/papi/v1/um/commissionRate",
        "/papi/v1/um/income",
        "/papi/v1/um/userTrades",
        "/papi/v1/um/openOrders",
        "/papi/v1/um/allOrders",
        "/papi/v1/um/order/asyn",
        "/papi/v1/um/order/asyn/id",
        # Classic USD-M Futures fallback
        "/fapi/v1/time",
        "/fapi/v1/exchangeInfo",
        "/fapi/v2/account",
        "/fapi/v2/balance",
        "/fapi/v2/positionRisk",
        "/fapi/v1/commissionRate",
        "/fapi/v1/openOrders",
        "/fapi/v1/income",
        "/fapi/v1/userTrades",
        "/fapi/v1/allOrders",
        "/fapi/v1/order/asyn",
        "/fapi/v1/order/asyn/id",
        "/fapi/v1/ticker/price",
    }
)


class BinanceApiError(RuntimeError):
    """Raised on HTTP >= 400 or negative Binance error code."""

    def __init__(self, status_code: int, path: str, detail: Any) -> None:
        self.status_code = status_code
        self.path = path
        self.detail = detail
        super().__init__(f"Binance GET {path} failed ({status_code}): {detail}")


def _is_fatal_binance_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, BinanceApiError):
        if exc.status_code == 0 or exc.status_code in (418, 429) or exc.status_code >= 500:
            return True
        if isinstance(exc.detail, dict):
            code = exc.detail.get("code")
            if code in (-1003, -1001, -1006, -1007, -1008, 429, 500, 502, 503, 504):
                return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 5",
            "http 429",
            "failed (0)",
            "failed (418)",
            "failed (429)",
            "-1003",
            "rate limit",
            "way too many",
            "too many requests",
            "too frequent",
            "busy",
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "internal server error",
            "connecttimeout",
            "readtimeout",
            "connecterror",
            "timed out",
            "timeout",
        )
    )


class BinanceTransport:
    """Authenticate requests and enforce the read-only endpoint allowlist."""

    def __init__(
        self,
        credentials: BinanceCredentials,
        *,
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        recv_window_ms: int = 10000,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.credentials = credentials
        self.recv_window_ms = int(recv_window_ms)
        self._custom_clock_ms = clock_ms
        self._time_offset_ms: int = 0
        self._next_time_sync = 0.0
        self._time_sync_lock = asyncio.Lock()
        self._pagination_warnings: list[str] = []
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec, connect=10.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _now_ms(self) -> int:
        if self._custom_clock_ms is not None:
            return int(self._custom_clock_ms())
        return int(time.time() * 1000) + self._time_offset_ms

    def _base_for_path(self, clean_path: str) -> str:
        if clean_path.startswith("/papi/"):
            return self.credentials.papi_base_url
        if clean_path.startswith("/fapi/"):
            return self.credentials.fapi_base_url
        return self.credentials.base_url

    async def _ensure_time_sync(self) -> None:
        if self._custom_clock_ms is not None:
            return
        async with self._time_sync_lock:
            if time.monotonic() < self._next_time_sync:
                return
            refresh_after = 5.0
            try:
                payload = await self._request("GET", "/api/v3/time", signed=False)
                if isinstance(payload, dict) and payload.get("serverTime") is not None:
                    self._time_offset_ms = int(payload["serverTime"]) - int(time.time() * 1000)
                    refresh_after = 60.0
            except Exception as exc:
                logger.debug("Binance server time sync skipped: %s", exc)
            self._next_time_sync = time.monotonic() + refresh_after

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
                f"BinanceReadOnlyClient strictly forbids non-GET method {method!r} on {path!r}"
            )
        clean_path = "/" + path.lstrip("/")
        if clean_path not in _ALLOWED_GET_PATHS:
            raise ReadOnlyGuardError(
                f"BinanceReadOnlyClient blocked non-whitelisted path {clean_path!r}"
            )

        if signed:
            await self._ensure_time_sync()

        filtered: list[tuple[str, str]] = [
            (k, str(v)) for k, v in query_params if v is not None and str(v) != ""
        ]
        headers: dict[str, str] = {"Accept": "application/json"}
        if signed:
            headers["X-MBX-APIKEY"] = self.credentials.api_key
        elif clean_path in {"/sapi/v1/equity/market/tokenized-assets", HK + "/market/tokenized-assets",
                            HK + "/market/quote", HK + "/fx/rate"}:
            headers["X-MBX-APIKEY"] = self.credentials.api_key

        primary_base = self._base_for_path(clean_path)
        spot_fallback = (
            self._owns_client
            and primary_base == "https://api.binance.com"
            and not clean_path.startswith(("/papi/", "/fapi/"))
        )

        bases = iter(_SPOT_FALLBACK_BASES if spot_fallback else ())

        async def send() -> httpx.Response:
            base = next(bases, primary_base)
            if signed:
                qs = urlencode([*filtered, ("timestamp", self._now_ms()), ("recvWindow", self.recv_window_ms)])
                signature = hmac.digest(self.credentials.api_secret.encode(), qs.encode(), "sha256").hex()
                qs = f"{qs}&signature={signature}"
            else:
                qs = urlencode(filtered)
            url = f"{base}{clean_path}"
            return await self._client.request("GET", f"{url}?{qs}" if qs else url, headers=headers)

        try:
            resp = await retry_read_get(send)
        except TRANSIENT_READ_ERRORS as exc:
            raise BinanceApiError(0, clean_path, f"{type(exc).__name__}: {exc}".rstrip(": ")) from exc

        is_json = "json" in resp.headers.get("content-type", "").lower()
        payload: Any
        if is_json and resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = resp.text
        else:
            payload = resp.text

        if resp.status_code >= 400:
            raise BinanceApiError(resp.status_code, clean_path, payload)
        if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] < 0:
            raise BinanceApiError(resp.status_code, clean_path, payload)
        return payload

    async def raw_get(
        self,
        path: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        return await self._request("GET", path, query_params, signed=signed)

    async def download_order_report(self, url: str) -> bytes:
        from opentradeledger.adapters.binance.order_archive import MAX_REPORT_BYTES

        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.username or parts.password or parts.port not in (443, None)
                or not host.endswith((".cloudfront.net", ".binance.com", ".bnbstatic.com", ".amazonaws.com"))):
            raise ValueError("unexpected Binance report host")
        # The CDN receives only the export link, without exchange headers or credentials.
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as public:
            async with public.stream("GET", url) as response:
                response.raise_for_status()
                content = bytearray()
                async for block in response.aiter_bytes():
                    if len(content) + len(block) > MAX_REPORT_BYTES:
                        raise ValueError("order report too large")
                    content.extend(block)
        return bytes(content)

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
            if _is_fatal_binance_error(exc):
                raise
            logger.debug("Binance optional GET %s skipped: %s", path, exc)
            if warnings is not None:
                warnings.append(f"{field_name or path}: {exc}")
            if failed_fields is not None and field_name and field_name not in failed_fields:
                failed_fields.append(field_name)
            return default
