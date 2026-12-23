from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.balance_validation import finite_amount, has_amount, wallet_rows
from opentradeledger.adapters.compat_creds import BitgetCredentials
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

logger = logging.getLogger("gate_manual.bitget")
BG_WINDOW_MS = 29 * 86400 * 1000
BG_HISTORY_MAX_LOOKBACK_MS = 90 * 86400 * 1000 - 60_000
BG_TAX_WINDOW_MS = 7 * 86400 * 1000 - 1000
BG_FUTURES_CATEGORIES = ("USDT-FUTURES", "USDC-FUTURES", "COIN-FUTURES")
_MISSING = object()


def _is_valid_bitget_uta_assets(res: Any) -> bool:
    if isinstance(res, dict):
        return has_amount(res, "accountEquity", "usdtEquity", "totalEquity")
    return isinstance(res, list) and all(has_amount(row, "accountEquity", "usdtEquity", "equity") for row in res)


def valid_funding_assets(res: Any) -> bool:
    return wallet_rows(res, names=("coin",), amounts=("balance", "available")) and all(
        "frozen" not in row or finite_amount(row["frozen"]) for row in res
    )


def _is_valid_bitget_spot_assets(res: Any) -> bool:
    return wallet_rows(res, names=("coin",), amounts=("available",), optional=("frozen", "locked"))


_ALLOWED_GET_PATHS = frozenset(
    {
        "/api/v3/user/sub-list",
        "/api/v2/user/virtual-subaccount-list",
        "/api/v3/account/sub-unified-assets",
        "/api/v3/account/sub-transfer-record",
        "/api/v2/spot/account/subaccount-assets",
        "/api/v2/mix/account/sub-account-assets",
        "/api/v2/spot/account/sub-main-trans-record",
        "/api/v2/earn/savings/assets",
        # Public market quotes
        "/api/v2/spot/market/tickers",
        "/api/v3/market/history-candles",
        "/api/v2/mix/market/tickers",
        "/api/v2/mix/market/contracts",
        # Unified Account (UTA v3)
        "/api/v3/account/assets",
        "/api/v3/account/funding-assets",
        "/api/v3/account/settings",
        "/api/v3/account/fee-rate",
        "/api/v3/user/fee-rate",
        "/api/v3/position/current-position",
        "/api/v3/position/history-position",
        "/api/v3/trade/unfilled-orders",
        "/api/v3/trade/history-orders",
        "/api/v3/trade/fills",
        "/api/v3/account/financial-records",
        "/api/v3/account/funding-financial-records",
        "/api/v3/account/deposit-records",
        "/api/v3/account/withdrawal-records",
        "/api/v3/tax/records",
        # Full-year tax / rebate ledger (read-only)
        "/api/v2/tax/spot-record",
        "/api/v2/tax/future-record",
        # Classic Account (v2) fallback & wallet deposit/withdraw
        "/api/v2/spot/account/info",
        "/api/v2/spot/account/assets",
        "/api/v2/account/all-account-balance",
        "/api/v2/common/trade-rate",
        "/api/v2/mix/account/accounts",
        "/api/v2/mix/position/all-position",
        "/api/v2/mix/position/history-position",
        "/api/v2/mix/order/orders-pending",
        "/api/v2/mix/order/orders-history",
        "/api/v2/mix/order/fills",
        "/api/v2/mix/account/bill",
        "/api/v2/spot/account/bills",
        "/api/v2/spot/wallet/deposit-records",
        "/api/v2/spot/wallet/withdrawal-records",
        "/api/v2/spot/trade/fills",
        # Bitget Stock+ (Real US Stocks & ETFs sub-account, strictly read-only GET)
        "/api/v3/stockplus/asset/account",
        "/api/v3/stockplus/asset/stock-position",
        "/api/v3/stockplus/asset/cash-flow",
        "/api/v3/stockplus/asset/transfer-records",
        "/api/v3/stockplus/trade/today-orders",
        "/api/v3/stockplus/trade/history-orders",
        "/api/v3/stockplus/trade/today-executions",
        "/api/v3/stockplus/trade/history-executions",
    }
)


class BitgetApiError(RuntimeError):
    """Raised on HTTP >= 400 or non-00000 Bitget response code."""

    def __init__(self, status_code: int, path: str, code: str, detail: Any) -> None:
        self.status_code = status_code
        self.path = path
        self.code = code
        self.detail = detail
        super().__init__(f"Bitget GET {path} failed ({status_code} / {code}): {detail}")


def _is_fatal_bitget_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, BitgetApiError):
        if exc.status_code == 0 or exc.status_code == 429 or exc.status_code >= 500:
            return True
        if str(exc.code or "").strip() in {"429", "40015", "40010", "50001", "50004", "50011"}:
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
            "system is abnormal",
            "timed out",
            "timeout",
        )
    )


class BitgetTransport:
    """Authenticate requests and enforce the read-only endpoint allowlist."""

    def __init__(
        self,
        credentials: BitgetCredentials,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        clock_ms: Optional[Callable[[], int]] = None,
        timeout_sec: float = 20.0,
    ) -> None:
        self.credentials = credentials
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout_sec)
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def build_signed_headers(
        self,
        method: str,
        path: str,
        query_string: str = "",
        timestamp_ms: Optional[int] = None,
    ) -> dict[str, str]:
        verb = (method or "").upper()
        if verb != "GET":
            raise ReadOnlyGuardError(
                f"READ-ONLY VIOLATION: attempted non-GET HTTP method {verb!r} on Bitget {path!r}"
            )
        if path not in _ALLOWED_GET_PATHS:
            raise ReadOnlyGuardError(
                f"READ-ONLY VIOLATION: path {path!r} is not in Bitget read-only whitelist"
            )
        ts = str(int(timestamp_ms if timestamp_ms is not None else self._clock_ms()))
        req_path = f"{path}?{query_string}" if query_string else path
        prehash = f"{ts}GET{req_path}"
        digest = hmac.new(
            self.credentials.api_secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        sig = base64.b64encode(digest).decode("utf-8")
        return {
            "ACCESS-KEY": self.credentials.api_key,
            "ACCESS-SIGN": sig,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": self.credentials.api_passphrase,
            "Content-Type": "application/json",
            "locale": "zh-CN",
        }

    async def request(
        self,
        method: str,
        path: str,
        params: Optional[Sequence[tuple[str, Any]] | dict[str, Any]] = None,
        *,
        signed: bool = True,
    ) -> Any:
        verb = (method or "").upper()
        if verb != "GET":
            raise ReadOnlyGuardError(
                f"READ-ONLY VIOLATION: attempted non-GET HTTP method {verb!r} on Bitget {path!r}"
            )
        if path not in _ALLOWED_GET_PATHS:
            raise ReadOnlyGuardError(
                f"READ-ONLY VIOLATION: path {path!r} is not in Bitget read-only whitelist"
            )

        pairs: list[tuple[str, Any]] = []
        if isinstance(params, dict):
            for k in sorted(params.keys()):
                v = params[k]
                if v is not None and v != "":
                    pairs.append((k, v))
        elif params:
            pairs = [(k, v) for k, v in params if v is not None and v != ""]

        query_str = urlencode(pairs)
        url = f"{self.credentials.base_url}{path}" + (f"?{query_str}" if query_str else "")

        for attempt in range(4):
            headers = (
                self.build_signed_headers("GET", path, query_str)
                if signed
                else {"Accept": "application/json"}
            )
            resp = await self._client.request("GET", url, headers=headers)
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:240]}
            code = str(body.get("code") or "") if isinstance(body, dict) else ""
            if code == "429" and attempt < 3:
                await asyncio.sleep((0.65 * (attempt + 1)) if self._owns_client else 0.01)
                continue
            if resp.status_code >= 400:
                raise BitgetApiError(resp.status_code, path, code, body)
            if signed:
                if not isinstance(body, dict) or code != "00000" or "data" not in body:
                    raise BitgetApiError(
                        resp.status_code,
                        path,
                        code or "MALFORMED",
                        body,
                    )
                data = body["data"]
            else:
                if isinstance(body, dict) and code and code != "00000":
                    raise BitgetApiError(resp.status_code, path, code, body)
                data = body.get("data") if isinstance(body, dict) and "data" in body else body

            if path == "/api/v3/account/assets" and not _is_valid_bitget_uta_assets(data):
                raise BitgetApiError(resp.status_code, path, "MALFORMED", "Malformed Bitget UTA assets payload")
            if path == "/api/v2/spot/account/assets" and not _is_valid_bitget_spot_assets(data):
                raise BitgetApiError(resp.status_code, path, "MALFORMED", "Malformed Bitget Classic spot assets payload")
            return data

        raise BitgetApiError(429, path, "429", "Bitget rate limit exceeded")

    async def get(
        self,
        path: str,
        params: Optional[Sequence[tuple[str, Any]] | dict[str, Any]] = None,
        *,
        signed: bool = True,
    ) -> Any:
        return await self.request("GET", path, params=params, signed=signed)

    async def _safe_get(
        self,
        path: str,
        params: Optional[Sequence[tuple[str, Any]] | dict[str, Any]] = None,
        *,
        signed: bool = True,
        default: Any = None,
        field_name: str = "",
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> Any:
        try:
            return await self.get(path, params=params, signed=signed)
        except Exception as exc:
            if _is_fatal_bitget_error(exc):
                raise
            logger.debug("Bitget optional GET %s skipped: %s", path, exc)
            if warnings is not None:
                warnings.append(f"{field_name or path}: {exc}")
            if failed_fields is not None and field_name and field_name not in failed_fields:
                failed_fields.append(field_name)
            return default
