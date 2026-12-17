from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from functools import partial
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.balance_validation import finite_amount, wallet_rows
from opentradeledger.adapters.compat_creds import GateManualCredentials
from opentradeledger.adapters.read_transport import retry_read_get
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

logger = logging.getLogger("gate_manual.client")
_EMPTY_BODY_SHA512 = hashlib.sha512(b"").hexdigest()
WINDOW_DAYS_SEC = 29 * 86400
_MISSING = object()


def _is_valid_gate_wallet_total(wt: Any) -> bool:
    if not isinstance(wt, dict) or not isinstance(wt.get("total"), dict):
        return False
    return finite_amount(wt["total"].get("amount"))


def _is_valid_gate_unified(u: Any) -> bool:
    return isinstance(u, dict) and (
        "unified_account_total_equity" in u
        or "total_equity_usd" in u
        or isinstance(u.get("balances"), dict)
    )


def _is_valid_gate_futures_account(f: Any) -> bool:
    return isinstance(f, dict) and ("total" in f or "available" in f)


def _is_valid_gate_spot_accounts(s: Any) -> bool:
    return wallet_rows(s, names=("currency",), amounts=("available",)) and all(
        "locked" not in row or finite_amount(row["locked"]) for row in s
    )


def _is_valid_gate_stock_assets(sa: Any) -> bool:
    if isinstance(sa, list):
        return True
    if not isinstance(sa, dict):
        return False
    if not sa:
        return True
    if "data" in sa:
        inner = sa["data"]
        if isinstance(inner, list):
            return True
        if not isinstance(inner, dict):
            return False
        if not inner:
            return True
        return any(k in inner for k in ("equity", "total_equity", "cash", "available", "assets"))
    return any(k in sa for k in ("equity", "total_equity", "cash", "available", "assets"))


class GateApiHttpError(RuntimeError):
    def __init__(self, status_code: int, subpath: str, detail: Any) -> None:
        self.status_code = status_code
        self.subpath = subpath
        self.detail = detail
        super().__init__(f"Gate GET {subpath} failed with HTTP {status_code}: {detail}")


def is_unopened_gate_copy_probe(warning: str) -> bool:
    """Recognize the optional feature response, including warnings saved by older releases."""
    msg = warning.lower().replace('"', "'")
    return (
        msg.startswith("copy_trading_probe: gate get /copy_trading/positions failed with http 403:")
        and "'label': 'forbidden'" in msg
        and "'message': 'permission not open yet'" in msg
    )


def _is_fatal_gate_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, GateApiHttpError):
        if exc.status_code == 0 or exc.status_code == 429 or exc.status_code >= 500:
            return True
        if isinstance(exc.detail, dict):
            lbl = str(exc.detail.get("label") or "").strip().upper()
            if lbl in {
                "TOO_MANY_REQUESTS",
                "REQUEST_FREQUENCY_TOO_HIGH",
                "SERVER_ERROR",
                "INTERNAL_ERROR",
                "SERVICE_UNAVAILABLE",
            }:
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


class GateTransport:
    """Authenticate requests and enforce the read-only endpoint allowlist."""

    def __init__(
        self,
        credentials: GateManualCredentials,
        *,
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_sec: Optional[Callable[[], int]] = None,
    ) -> None:
        self.credentials = credentials
        self._clock_sec = clock_sec or (lambda: int(time.time()))
        self._last_stock_page_request: dict[str, float] = {}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=credentials.base_url,
            timeout=httpx.Timeout(timeout_sec, connect=10.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        subpath: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        if method.upper() != "GET":
            raise ReadOnlyGuardError(
                f"GateReadOnlyClient strictly forbids non-GET method {method!r} on {subpath!r}"
            )
        return await retry_read_get(partial(self._get_once, subpath, query_params, signed=signed))

    async def _get_once(
        self, subpath: str, query_params: Sequence[tuple[str, Optional[str | int]]], *, signed: bool,
    ) -> Any:
        api_path = f"/api/v4{subpath}"
        filtered: list[tuple[str, str]] = [
            (k, str(v)) for k, v in query_params if v is not None and str(v) != ""
        ]
        query_str = urlencode(filtered)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Gate-Size-Decimal": "1",
        }
        if signed:
            ts_str = str(int(self._clock_sec()))
            sign_payload = f"GET\n{api_path}\n{query_str}\n{_EMPTY_BODY_SHA512}\n{ts_str}"
            signature = hmac.new(
                self.credentials.api_secret.encode("utf-8"),
                sign_payload.encode("utf-8"),
                hashlib.sha512,
            ).hexdigest()
            headers["KEY"] = self.credentials.api_key
            headers["Timestamp"] = ts_str
            headers["SIGN"] = signature

        rel_url = f"{api_path}?{query_str}" if query_str else api_path
        url = rel_url if self._owns_client else f"{self.credentials.base_url}{rel_url}"
        resp = await self._client.request("GET", url, headers=headers)
        is_json = resp.headers.get("content-type", "").lower().startswith("application/json")
        payload = resp.json() if is_json and resp.content else resp.text
        if resp.status_code >= 400:
            raise GateApiHttpError(resp.status_code, subpath, payload)
        return payload

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        start = open_ms // 1000
        try:
            rows = await self._request("GET", "/spot/candlesticks", [
                ("currency_pair", f"{asset}_USDT"), ("interval", "1m"), ("from", start), ("to", start + 59),
            ], signed=False)
        except GateApiHttpError as exc:
            if exc.status_code == 400:
                return None
            raise
        if isinstance(rows, list):
            for row in rows:
                if (isinstance(row, list) and len(row) >= 6 and str(row[0]) == str(start)
                        and (len(row) < 8 or str(row[7]).lower() == "true")):
                    return str(row[2])
        return None

    async def raw_get(
        self,
        subpath: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        signed: bool = True,
    ) -> Any:
        return await self._request("GET", subpath, query_params, signed=signed)
