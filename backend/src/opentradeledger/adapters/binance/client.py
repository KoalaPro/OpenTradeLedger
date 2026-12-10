"""Strictly read-only Binance (币安) REST client (`GET` only, explicit path whitelist).

Supports both Binance Unified / Portfolio Margin (`https://papi.binance.com`) and
Classic USD-M Futures (`https://fapi.binance.com`) accounts, plus Spot/SAPI read-only ledgers.
"""

from __future__ import annotations

from functools import partial

from datetime import datetime, timezone
import asyncio
import hmac
import logging
import re
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode, urlsplit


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

import httpx

from opentradeledger.adapters.binance.hk_stocks import HK, fetch_hk_equities, hk_token_catalog
from opentradeledger.adapters.balance_validation import has_amount, wallet_rows
from opentradeledger.adapters.spot_trade_activity import discovery_batch
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.adapters.read_transport import TRANSIENT_READ_ERRORS, retry_read_get
from opentradeledger.adapters.stock_channels import _KNOWN_CRYPTO_EXCLUSIONS, classify_spot_stock_token
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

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


def binance_stock_catalog(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Support Binance's native fields and stock records saved by older adapters."""
    catalog = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        asset = str(row.get("assetCode") or row.get("asset") or row.get("tokenSymbol") or row.get("symbol") or "").strip().upper()
        underlying = str(row.get("underlyingEquitySymbol") or row.get("underlying") or row.get("underlyingSymbol") or "").strip().upper()
        if asset:
            name = str(row.get("assetName") or row.get("name") or "")
            details = {"underlying": underlying, "name": name, "series": "币安 bStock"}
            # The shared directory includes names such as "Tencent (bStocks) - HK 00700".
            market_label = re.search(r"\bHK\s+(\d{5})\s*$", name, re.IGNORECASE)
            if row.get("stock_market") == "HK" or (market_label and market_label[1] == underlying):
                details["stock_market"] = "HK"
            catalog[asset] = details
    return catalog


class BinanceReadOnlyClient:
    """HMAC-SHA256 hex signed strictly read-only client for Binance Spot/SAPI + PAPI/FAPI."""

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

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        end_ms = open_ms + 59_999
        try:
            rows = await self.raw_get(
                "/api/v3/klines",
                [("symbol", asset + "USDT"), ("interval", "1m"), ("startTime", open_ms),
                 ("endTime", end_ms), ("limit", 1)],
                signed=False,
            )
        except BinanceApiError as exc:
            if exc.status_code == 400:
                return None
            raise
        if isinstance(rows, list):
            for row in rows:
                if (isinstance(row, list) and len(row) >= 7 and str(row[0]) == str(open_ms)
                        and str(row[6]) == str(end_ms)):
                    return str(row[4])
        return None

    async def fetch_bnb_daily_prices(self, *, full_history: bool = False) -> dict[str, str]:
        limit = 450 if full_history else 14
        rows = await self._safe_get(
            "/api/v3/klines",
            [("symbol", "BNBUSDT"), ("interval", "1d"), ("limit", limit)],
            signed=False,
            default=[],
        )
        out: dict[str, str] = {}
        if isinstance(rows, list):
            for kl in rows:
                if isinstance(kl, (list, tuple)) and len(kl) >= 5:
                    open_ms = int(kl[0])
                    close_px = str(kl[4])
                    # Store both UTC date and Beijing date keys for seamless lookup
                    utc_day = time.strftime("%Y-%m-%d", time.gmtime(open_ms / 1000.0))
                    bj_day = time.strftime("%Y-%m-%d", time.gmtime(open_ms / 1000.0 + 8 * 3600))
                    out[utc_day] = close_px
                    out[bj_day] = close_px
        tk = await self._safe_get(
            "/api/v3/ticker/price",
            [("symbol", "BNBUSDT")],
            signed=False,
            default={},
        )
        if isinstance(tk, dict) and tk.get("price"):
            out["LIVE"] = str(tk["price"])
        return out

    async def fetch_live_overview_bundle(self, *, previous_stock_bundle: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        self._pagination_warnings = []
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        spot_acc: Any = {}
        try:
            raw_spot = await self.raw_get("/api/v3/account", [("omitZeroBalances", "true")])
            if not _is_valid_binance_spot_account(raw_spot):
                failed_fields.append("spot_balances")
                warnings.append("spot_balances: malformed response structure")
                invalid_wallet_fields.append("spot_balances")
            else:
                spot_acc = raw_spot
        except Exception as sp_exc:
            if _is_fatal_binance_error(sp_exc):
                raise
            if isinstance(sp_exc, BinanceApiError) and isinstance(sp_exc.detail, dict):
                if sp_exc.detail.get("code") in (-1021, -1022, -2014):
                    raise
            failed_fields.append("spot_balances")
            warnings.append(f"spot_balances: {sp_exc}")

        raw_wallet_bal = await self._safe_get(
            "/sapi/v1/asset/wallet/balance",
            [("quoteAsset", "USDT")],
            default=_MISSING,
            field_name="wallet_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if raw_wallet_bal is _MISSING:
            wallet_bal: list[dict[str, Any]] = []
        elif not valid_wallet_balances(raw_wallet_bal):
            if "wallet_balances" not in failed_fields:
                failed_fields.append("wallet_balances")
            warnings.append("wallet_balances: malformed response structure")
            invalid_wallet_fields.append("wallet_balances")
            wallet_bal = []
        else:
            wallet_bal = raw_wallet_bal

        bnb_burn = await self._safe_get(
            "/sapi/v1/bnbBurn",
            default={},
            field_name="bnb_burn",
            failed_fields=failed_fields,
            warnings=warnings,
        )

        account_mode = "PAPI"
        futures_balances: list[dict[str, Any]] = []
        futures_positions: list[dict[str, Any]] = []
        futures_open_orders: list[dict[str, Any]] = []
        pm_account: dict[str, Any] = {}

        papi_acc: Any = None
        papi_err: Optional[Exception] = None
        try:
            papi_acc = await self.raw_get("/papi/v1/account")
            if not _is_valid_binance_papi_account(papi_acc):
                papi_err = BinanceApiError(200, "/papi/v1/account", "Malformed PAPI account payload")
                papi_acc = None
        except Exception as exc:
            if _is_fatal_binance_error(exc):
                raise
            if isinstance(exc, BinanceApiError) and isinstance(exc.detail, dict):
                if exc.detail.get("code") in (-1021, -1022, -2014):
                    raise
            papi_err = exc

        if _is_valid_binance_papi_account(papi_acc):
            pm_account = dict(papi_acc)
            if "accountEquity" not in pm_account and "actualEquity" in pm_account:
                pm_account["accountEquity"] = str(pm_account.get("actualEquity") or "0")
            bal_res = await self._safe_get(
                "/papi/v1/balance",
                default=[],
                field_name="futures_balances",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(bal_res, list):
                futures_balances = [dict(b) for b in bal_res if isinstance(b, dict)]
            um_acc = await self._safe_get(
                "/papi/v1/um/account",
                default={},
                field_name="futures_positions",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(um_acc, dict):
                for p in um_acc.get("positions") or []:
                    if abs(float(p.get("positionAmt") or 0)) > 0:
                        futures_positions.append(dict(p))
            oo_res = await self._safe_get(
                "/papi/v1/um/openOrders",
                default=[],
                field_name="futures_open_orders",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(oo_res, list):
                futures_open_orders = [dict(o) for o in oo_res if isinstance(o, dict)]
        else:
            fapi_acc: Any = None
            fapi_err: Optional[Exception] = None
            try:
                fapi_acc = await self.raw_get("/fapi/v2/account")
                if not _is_valid_binance_fapi_account(fapi_acc):
                    fapi_err = BinanceApiError(200, "/fapi/v2/account", "Malformed FAPI account payload")
                    fapi_acc = None
            except Exception as f_exc:
                if _is_fatal_binance_error(f_exc):
                    raise
                if isinstance(f_exc, BinanceApiError) and isinstance(f_exc.detail, dict):
                    if f_exc.detail.get("code") in (-1021, -1022, -2014):
                        raise
                fapi_err = f_exc
            if fapi_acc is None:
                warnings.append(f"futures_account: papi={papi_err}; fapi={fapi_err}")
                for fk in ("pm_account", "futures_balances", "futures_positions", "futures_open_orders"):
                    if fk not in failed_fields:
                        failed_fields.append(fk)
            else:
                account_mode = "FAPI"
                pm_account = {
                    "accountEquity": str(
                        fapi_acc.get("totalMarginBalance")
                        if fapi_acc.get("totalMarginBalance") is not None
                        else (fapi_acc.get("totalWalletBalance") or "0")
                    ),
                    "totalAvailableBalance": str(fapi_acc.get("availableBalance") or "0"),
                }
                for a in fapi_acc.get("assets") or []:
                    if isinstance(a, dict) and abs(float(a.get("walletBalance") or 0)) > 0:
                        futures_balances.append(dict(a))
                pos_risk = await self._safe_get(
                    "/fapi/v2/positionRisk",
                    default=[],
                    field_name="futures_positions",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(pos_risk, list):
                    for p in pos_risk:
                        if abs(float(p.get("positionAmt") or 0)) > 0:
                            futures_positions.append(dict(p))
                oo_res = await self._safe_get(
                    "/fapi/v1/openOrders",
                    default=[],
                    field_name="futures_open_orders",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(oo_res, list):
                    futures_open_orders = [dict(o) for o in oo_res if isinstance(o, dict)]

        # Enrich any open positions missing markPrice via public futures ticker
        for pos in futures_positions:
            if not float(pos.get("markPrice") or 0) and pos.get("symbol"):
                tk_p = await self._safe_get(
                    "/fapi/v1/ticker/price",
                    [("symbol", str(pos["symbol"]))],
                    signed=False,
                    default={},
                )
                if isinstance(tk_p, dict) and tk_p.get("price"):
                    pos["markPrice"] = str(tk_p["price"])

        spot_balances = [
            dict(b)
            for b in ((spot_acc or {}).get("balances") or [])
            if (float(b.get("free") or 0) + float(b.get("locked") or 0)) > 0
        ]
        spot_tickers: dict[str, str] = {"USDT": "1", "USDC": "1", "FDUSD": "1", "USD1": "1"}
        for sb in spot_balances[:15]:
            asset = str(sb.get("asset") or "").upper()
            if asset and asset not in spot_tickers:
                sp_tk = await self._safe_get(
                    "/api/v3/ticker/price",
                    [("symbol", f"{asset}USDT")],
                    signed=False,
                    default={},
                )
                if isinstance(sp_tk, dict) and sp_tk.get("price"):
                    spot_tickers[asset] = str(sp_tk["price"])

        spot_comm_rates: dict[str, str] = {}
        if isinstance(spot_acc, dict):
            cr_obj = spot_acc.get("commissionRates")
            if isinstance(cr_obj, dict) and (cr_obj.get("maker") is not None or cr_obj.get("taker") is not None):
                spot_comm_rates = {
                    "maker": str(cr_obj.get("maker") or "0"),
                    "taker": str(cr_obj.get("taker") or "0"),
                }
            elif spot_acc.get("makerCommission") is not None or spot_acc.get("takerCommission") is not None:
                spot_comm_rates = {
                    "maker": str(float(spot_acc.get("makerCommission") or 0) / 10000.0),
                    "taker": str(float(spot_acc.get("takerCommission") or 0) / 10000.0),
                }

        stock_bundle = await self._fetch_stock_bundle(
            spot_balances, previous=previous_stock_bundle,
            account_uid=str((spot_acc or {}).get("uid") or ""),
            spot_comm_rates=spot_comm_rates,
            failed_fields=failed_fields,
            warnings=warnings,
        )

        catalog = binance_stock_catalog(stock_bundle.get("tokenized_assets", []))
        for balance in spot_balances:
            asset = balance["asset"]
            info = classify_spot_stock_token(asset, exchange="BINANCE", dynamic_catalog=catalog)
            if asset in spot_tickers or not info or info.get("stock_market") != "HK":
                continue
            for quote in ("USDT", "USDC"):
                ticker = await self._safe_get("/api/v3/ticker/price", [("symbol", asset + quote)], signed=False)
                if isinstance(ticker, dict) and ticker.get("price"):
                    spot_tickers[asset] = str(ticker["price"])
                    break

        out: dict[str, Any] = {
            "uid": int((spot_acc or {}).get("uid") or 0),
            "account_mode": account_mode,
            "bnb_burn": dict(bnb_burn) if isinstance(bnb_burn, dict) else {},
            "wallet_balances": [dict(w) for w in (wallet_bal or []) if isinstance(w, dict)],
            "spot_balances": spot_balances,
            "spot_tickers": spot_tickers,
            "pm_account": pm_account,
            "futures_balances": futures_balances,
            "futures_positions": futures_positions,
            "futures_open_orders": futures_open_orders,
            "stock_bundle": stock_bundle,
        }
        if invalid_wallet_fields:
            out["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _fetch_equity_receipts(self, *, now_ms: int, warnings: list[str]) -> dict[str, list]:
        # Both signed endpoints report this account's balance changes. The
        # bStocks corporate-action path is an alias of the equity endpoint.
        streams = {
            "tokenized_conversions": ("/sapi/v1/equity/tokenized/history", "rows"),
            "corporate_actions": ("/sapi/v1/equity/corp-action/history", "items"),
        }
        result = {}
        for key, (path, field) in streams.items():
            conversion = field == "rows"
            params = ([("size", 100), ("startTime", max(0, now_ms - 365 * 86400_000)), ("endTime", now_ms)]
                      if conversion else [("limit", 100)])
            cursor = []
            seen = set()
            result[key] = []
            while True:
                try:
                    payload = await self.raw_get(path, [*params, *cursor])
                except BinanceApiError as exc:
                    warnings.append(f"{key}: {exc}")
                    if _is_fatal_binance_error(exc):
                        return result
                    break
                if payload == []:
                    break
                batch = payload.get(field) if isinstance(payload, dict) else None
                if not isinstance(batch, list):
                    warnings.append(f"{key}: malformed history page")
                    break
                result[key].extend(r for r in batch if isinstance(r, dict))
                if conversion:
                    if payload.get("hasMore") is False or (not payload.get("hasMore") and not batch):
                        break
                    next_cursor = [("lastId", payload.get("nextLastId"))]
                else:
                    if payload.get("nextTime") is None and payload.get("nextId") is None:
                        break
                    next_cursor = [("lastTime", payload.get("nextTime")), ("lastId", payload.get("nextId"))]
                cursor_key = tuple(str(value) for _, value in next_cursor)
                if not all(v.isdecimal() and int(v) > 0 for v in cursor_key) or cursor_key in seen or not batch:
                    warnings.append(f"{key}: incomplete history, cursor did not advance")
                    break
                cursor = next_cursor
                seen.add(cursor_key)
        return result

    async def _fetch_stock_bundle(
        self,
        spot_balances: Sequence[dict[str, Any]],
        *,
        previous: Optional[dict[str, Any]] = None,
        account_uid: str = "",
        spot_comm_rates: Optional[dict[str, str]] = None,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Fetch personal equity activity and verified bStock markets."""
        now_ms = self._now_ms()
        equity_trades_res = await self._safe_get(
            "/sapi/v1/equity/trade/history",
            [("startTime", max(0, now_ms - SAPI_30D_WINDOW_MS)), ("endTime", now_ms), ("size", 100)],
            default=[],
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        equity_trades: list[dict[str, Any]] = []
        if isinstance(equity_trades_res, list):
            equity_trades = [dict(r) for r in equity_trades_res if isinstance(r, dict)]
        elif isinstance(equity_trades_res, dict):
            rows_eq = equity_trades_res.get("rows") or equity_trades_res.get("list") or equity_trades_res.get("data") or []
            if isinstance(rows_eq, list):
                equity_trades = [dict(r) for r in rows_eq if isinstance(r, dict)]

        equity_open_orders_res = await self._safe_get("/sapi/v1/equity/order/open-orders", default=[])
        equity_open_orders = (
            [dict(o) for o in equity_open_orders_res if isinstance(o, dict)]
            if isinstance(equity_open_orders_res, list)
            else []
        )

        # Fetch live quotes for any equity symbol with trade history
        eq_syms = sorted({str(t.get("symbol") or "").strip().upper() for t in equity_trades if t.get("symbol")})
        equity_quotes: dict[str, dict[str, Any]] = {}
        for esym in eq_syms[:20]:
            q_res = await self._safe_get("/sapi/v1/equity/market/quote", [("symbol", esym)], default={})
            if isinstance(q_res, dict) and q_res:
                equity_quotes[esym] = dict(q_res)

        previous = previous or {}
        if previous.get("account_uid") and previous["account_uid"] != account_uid:
            previous = {}
        candidate_spot_assets = [
            str(sb.get("asset") or "").strip().upper()
            for sb in spot_balances
            if str(sb.get("asset") or "").strip().upper() not in _KNOWN_CRYPTO_EXCLUSIONS
        ]
        tokenized_assets: list[dict[str, Any]] = []
        dyn_cat: dict[str, dict[str, Any]] = {}
        tracked = set(previous.get("spot_stock_trades") or {}) | set(previous.get("tracked_stock_assets") or ())
        ta_res = await self._safe_get("/sapi/v1/equity/market/tokenized-assets", signed=False, default=[])
        rows_ta = (
            ta_res
            if isinstance(ta_res, list)
            else ((ta_res.get("data") or ta_res.get("list") or []) if isinstance(ta_res, dict) else [])
        )
        tokenized_assets = [dict(row) for row in rows_ta if isinstance(row, dict)]
        hk_snapshot = await fetch_hk_equities(
            self._safe_get, now_ms, (previous.get("hk_equity") or {}) if account_uid and previous.get("account_uid") == account_uid else {},
            warnings if warnings is not None else [],
        )
        hk_assets = await self._safe_get(HK + "/market/tokenized-assets", signed=False, default=[])
        hk_rows = hk_token_catalog(hk_assets if isinstance(hk_assets, list) else [], hk_snapshot["conversions"])
        known_assets = {r.get("assetCode"): r for r in tokenized_assets if r.get("assetCode")}
        for hk_row in hk_rows:
            if hk_row["assetCode"] in known_assets:
                known_assets[hk_row["assetCode"]].update(hk_row)
            else:
                tokenized_assets.append(hk_row)
        dyn_cat = binance_stock_catalog(tokenized_assets)
        for row in [*(previous.get("tokenized_assets") or []), *(previous.get("flow_tokenized_assets") or [])]:
            for asset, details in binance_stock_catalog([row]).items():
                if asset in tracked and asset not in dyn_cat:
                    tokenized_assets.append(row)
                    dyn_cat[asset] = details

        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        for index, cand in enumerate(candidate_spot_assets):
            info = classify_spot_stock_token(cand, exchange="BINANCE", dynamic_catalog=dyn_cat)
            if info and (index < 15 or info.get("stock_market") == "HK"):
                tr_rows = await self._safe_get("/api/v3/myTrades", [("symbol", f"{cand}USDT"), ("limit", 500)], default=[])
                if not tr_rows:
                    tr_rows = await self._safe_get("/api/v3/myTrades", [("symbol", f"{cand}USDC"), ("limit", 500)], default=[])
                if isinstance(tr_rows, list):
                    spot_stock_trades[cand] = [dict(r) for r in tr_rows if isinstance(r, dict)]

        # The extra history is used only for cash activity. Keep the existing
        # cost-basis snapshot independent of pagination and the second market.
        monitored = {asset for asset in tracked.union(candidate_spot_assets)
                     if classify_spot_stock_token(asset, exchange="BINANCE", dynamic_catalog=dyn_cat)}
        universe = set(VENUE_STOCK_LISTINGS["BINANCE"]) | set(dyn_cat)
        discover = discovery_batch(universe, monitored, previous.get("stock_scan_after") or "")
        next_ids = dict(previous.get("stock_trade_cursors") or {}) if account_uid else {}
        flow_trades: dict[str, list[dict[str, Any]]] = {}
        for asset in [*sorted(monitored), *discover]:
            for quote in ("USDT", "USDC"):
                pair = asset + quote
                cursor = int(next_ids.get(pair) or 0)
                while True:
                    try:
                        page = await self.raw_get("/api/v3/myTrades", [("symbol", pair), ("fromId", cursor), ("limit", 1000)])
                    except BinanceApiError as exc:
                        if _is_fatal_binance_error(exc):
                            raise
                        if not (isinstance(exc.detail, dict) and exc.detail.get("code") == -1121) and warnings is not None:
                            warnings.append(f"stock trades {pair}: {exc}")
                        break
                    if not isinstance(page, list):
                        if warnings is not None:
                            warnings.append(f"stock trades {pair}: malformed page")
                        break
                    batch = [r for r in page if isinstance(r, dict) and r.get("symbol") == pair
                             and str(r.get("id", "")).isdecimal() and int(r["id"]) >= cursor]
                    flow_trades.setdefault(asset, []).extend(batch)
                    if batch:
                        monitored.add(asset)
                        cursor = max(int(r["id"]) for r in batch) + 1
                        next_ids[pair] = cursor
                    if len(page) < 1000:
                        break
                    if not batch:
                        if warnings is not None:
                            warnings.append(f"stock trades {pair}: full page with no advancing trade ID")
                        break

        # The official equity endpoint is paged per execution. Its normal
        # portfolio snapshot covers 29 days. On upgrade, also read older
        # history within the same one-year horizon as the rest of the adapter.
        flow_eq = []
        last_check = int(previous.get("equity_flow_checked_ms") or 0) if account_uid else 0
        eq_complete = False
        if isinstance(equity_trades_res, (dict, list)) and not (failed_fields and "stock_bundle" in failed_fields):
            eq_start = max(0, now_ms - 365 * 86400_000, min(last_check, now_ms - 86400_000))
            eq_end = now_ms
            eq_seen = set()
            while eq_end >= eq_start:
                start = max(eq_start, eq_end - SAPI_30D_WINDOW_MS)
                page_no = 1
                while True:
                    if page_no == 1 and eq_end == now_ms and start == max(0, now_ms - SAPI_30D_WINDOW_MS):
                        payload = equity_trades_res
                    else:
                        payload = await self._safe_get(
                            "/sapi/v1/equity/trade/history",
                            [("startTime", start), ("endTime", eq_end), ("current", page_no), ("size", 100)],
                            default=None, warnings=warnings,
                        )
                    rows = payload.get("rows", payload.get("list", payload.get("data"))) if isinstance(payload, dict) else payload
                    if not isinstance(rows, list):
                        break
                    before = len(eq_seen)
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        key = (r.get("symbol"), r.get("executionId") or r.get("tradeId") or r.get("id"))
                        if key[1] is not None and key not in eq_seen:
                            flow_eq.append(r)
                            eq_seen.add(key)
                    if len(rows) < 100:
                        eq_end = start - 1
                        break
                    if len(eq_seen) == before:
                        if warnings is not None:
                            warnings.append("equity trade history: full page with no advancing execution ID")
                        break
                    page_no += 1
                if eq_end != start - 1:
                    break
            eq_complete = eq_end < eq_start

        receipts = await self._fetch_equity_receipts(now_ms=now_ms, warnings=warnings if warnings is not None else [])
        return {
            **receipts,
            "hk_equity": hk_snapshot,
            "tokenized_assets": tokenized_assets,
            "equity_trades": equity_trades,
            "equity_flow_trades": flow_eq,
            "equity_flow_checked_ms": now_ms if eq_complete else last_check,
            "spot_flow_trades": flow_trades,
            "tracked_stock_assets": sorted(monitored),
            "stock_scan_after": discover[-1] if discover else "",
            "stock_trade_cursors": next_ids,
            "account_uid": account_uid,
            "equity_open_orders": equity_open_orders,
            "equity_quotes": equity_quotes,
            "spot_stock_trades": spot_stock_trades,
            "spot_commission_rates": dict(spot_comm_rates or {}),
        }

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
