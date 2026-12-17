from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from functools import partial
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.balance_validation import wallet_rows
from opentradeledger.adapters.compat_creds import MexcCredentials

logger = logging.getLogger("gate_manual.mexc")
SPOT_HISTORY_DAYS = 90
_DAY_MS = 86_400_000


class MexcReadOnlyViolationError(PermissionError):
    """Raised whenever any caller attempts a non-GET request or unapproved MEXC path."""


valid_spot_balances = partial(wallet_rows, names=("asset",), amounts=("free", "balance"), optional=("locked",))
valid_futures_assets = partial(
    wallet_rows, names=("currency",), amounts=("equity", "cashBalance"),
    optional=("availableBalance", "bonus", "unrealized", "positionMargin"),
)


def _stock_market(row: Mapping[str, Any]) -> tuple[str, dict[str, str]] | None:
    base = str(row.get("baseAsset") or "").strip().upper()
    pair = str(row.get("symbol") or "").strip().upper()
    if not base or pair != base + "USDT":
        return None
    tags = {str(tag).strip().lower() for tag in (row.get("conceptPlates") or [])}
    if not tags.intersection({"tokenized stocks", "stock tokens", "xstocks", "股票代币", "代币化股票"}):
        return None
    return base, {"spot_pair": pair, "underlying": str(row.get("underlyingSymbol") or ""),
                  "name": str(row.get("fullName") or ""), "series": "MEXC 美股代币"}


class MexcApiError(RuntimeError):
    """Raised when MEXC returns a non-200 HTTP response or non-success business code."""

    def __init__(self, message: str, *, status_code: int = 0, code: Any = None) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


def _is_fatal_mexc_error(exc: BaseException) -> bool:
    if isinstance(exc, MexcReadOnlyViolationError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, MexcApiError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        if exc.status_code in (0, 200) and str(exc.code or "").strip() in {"-1003", "429", "500", "502", "503", "504", "510", "700007"}:
            return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 5",
            "http 429",
            "(500)",
            "(502)",
            "(503)",
            "(504)",
            "(429)",
            "code=-1003",
            "code=429",
            "code=510",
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


_ALLOWED_SPOT_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/v3/time",
        "/api/v3/sub-account/list",
        "/api/v3/sub-account/asset",
        "/api/v3/capital/sub-account/universalTransfer",
        "/api/v3/exchangeInfo",
        "/api/v3/ticker/price",
        "/api/v3/klines",
        "/api/v3/account",
        "/api/v3/uid",
        "/api/v3/myTrades",
        "/api/v3/mxDeduct/enable",
        "/api/v3/rebate/referCode",
        "/api/v3/rebate/detail",
        "/api/v3/rebate/detail/kickback",
        "/api/v3/rebate/taxQuery",
        "/api/v3/capital/deposit/hisrec",
        "/api/v3/capital/withdraw/history",
        "/api/v3/capital/transfer",
    }
)
_ALLOWED_FUTURES_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/contract/ping",
        "/api/v1/contract/detail",
        "/api/v1/contract/ticker",
        "/api/v1/private/account/assets",
        "/api/v1/private/account/transfer_record",
        "/api/v1/private/account/tiered_fee_rate",
        "/api/v1/private/position/open_positions",
        "/api/v1/private/position/list/history_positions",
        "/api/v1/private/position/funding_records",
        "/api/v1/private/order/list/open_orders",
        "/api/v1/private/order/list/history_orders",
        "/api/v1/private/order/list/order_deals",
    }
)


class MexcTransport:
    """Authenticate requests and enforce the read-only endpoint allowlist."""

    def __init__(
        self,
        credentials: MexcCredentials,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        clock_ms: Optional[Callable[[], int]] = None,
        recv_window_ms: int = 10_000,
    ) -> None:
        self.credentials = credentials
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            headers={"Accept": "application/json"},
        )
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._recv_window_ms = recv_window_ms
        self._sem = asyncio.Semaphore(5)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def build_spot_signed_query(self, params: Sequence[tuple[str, str | int | float]] = ()) -> str:
        items: list[tuple[str, str | int | float]] = [
            (str(k), v) for k, v in params if v is not None and str(v) != ""
        ]
        items.append(("timestamp", int(self._clock_ms())))
        items.append(("recvWindow", self._recv_window_ms))
        qs = urlencode(items)
        sig = hmac.new(
            self.credentials.api_secret.encode("utf-8"),
            qs.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{qs}&signature={sig}"

    def build_futures_headers_and_query(
        self,
        params: Sequence[tuple[str, str | int | float]] = (),
        *,
        signed: bool = True,
    ) -> tuple[dict[str, str], str]:
        sorted_items = sorted(
            (str(k), str(v)) for k, v in params if v is not None and str(v) != ""
        )
        qs = urlencode(sorted_items)
        headers: dict[str, str] = {"Accept": "application/json"}
        if signed:
            req_time = str(int(self._clock_ms()))
            prehash = f"{self.credentials.api_key}{req_time}{qs}"
            sig = hmac.new(
                self.credentials.api_secret.encode("utf-8"),
                prehash.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["ApiKey"] = self.credentials.api_key
            headers["Request-Time"] = req_time
            headers["Signature"] = sig
        return headers, qs

    async def spot_request(
        self,
        method: str,
        path: str,
        params: Sequence[tuple[str, str | int | float]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        verb = (method or "").strip().upper()
        if verb != "GET":
            raise MexcReadOnlyViolationError(
                f"MEXC Spot client strictly forbids non-GET HTTP method: {verb!r} ({path})"
            )
        clean_path = (path or "").strip()
        if clean_path not in _ALLOWED_SPOT_GET_PATHS:
            raise MexcReadOnlyViolationError(
                f"Unapproved MEXC Spot GET path blocked by read-only guard: {clean_path!r}"
            )
        headers: dict[str, str] = {"Accept": "application/json"}
        if signed:
            full_qs = self.build_spot_signed_query(params)
            headers["X-MEXC-APIKEY"] = self.credentials.api_key
        else:
            full_qs = urlencode([(str(k), v) for k, v in params if v is not None and str(v) != ""])
        url = f"{self.credentials.spot_base_url}{clean_path}" + (f"?{full_qs}" if full_qs else "")
        async with self._sem:
            resp = await self._http.request("GET", url, headers=headers)
        if resp.status_code != 200:
            try:
                error = resp.json()
            except ValueError:
                error = {}
            raise MexcApiError(
                f"MEXC Spot GET {clean_path} failed ({resp.status_code}): {resp.text[:240]}",
                status_code=resp.status_code,
                code=error.get("code") if isinstance(error, Mapping) else None,
            )
        body = resp.json()
        if isinstance(body, Mapping):
            b_code = str(body.get("code") or "").strip()
            if b_code in {"-1003", "429", "500", "502", "503", "504", "510", "700007"}:
                raise MexcApiError(
                    f"MEXC Spot GET {clean_path} rejected (code={b_code}): {body.get('msg') or body.get('message')}",
                    status_code=resp.status_code,
                    code=body.get("code"),
                )
        return body

    async def futures_request(
        self,
        method: str,
        path: str,
        params: Sequence[tuple[str, str | int | float]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        verb = (method or "").strip().upper()
        if verb != "GET":
            raise MexcReadOnlyViolationError(
                f"MEXC Futures client strictly forbids non-GET HTTP method: {verb!r} ({path})"
            )
        clean_path = (path or "").strip()
        if clean_path not in _ALLOWED_FUTURES_GET_PATHS:
            raise MexcReadOnlyViolationError(
                f"Unapproved MEXC Futures GET path blocked by read-only guard: {clean_path!r}"
            )
        headers, qs = self.build_futures_headers_and_query(params, signed=signed)
        url = f"{self.credentials.futures_base_url}{clean_path}" + (f"?{qs}" if qs else "")
        async with self._sem:
            resp = await self._http.request("GET", url, headers=headers)
        if resp.status_code != 200:
            raise MexcApiError(
                f"MEXC Futures GET {clean_path} failed ({resp.status_code}): {resp.text[:240]}",
                status_code=resp.status_code,
            )
        body = resp.json()
        if isinstance(body, Mapping) and body.get("success") is False:
            raise MexcApiError(
                f"MEXC Futures GET {clean_path} rejected (code={body.get('code')}): {body.get('message')}",
                status_code=resp.status_code,
                code=body.get("code"),
            )
        return body
