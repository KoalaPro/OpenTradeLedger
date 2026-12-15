"""Strictly read-only Bitget REST client (`GET` only, explicit path whitelist).

Supports both Bitget Unified Account (`UTA /api/v3/*`) and Classic Account (`/api/v2/*`),
including live Funding Account assets (`funding-assets`), real-time fee-rate discovery
(`/api/v3/account/fee-rate`), BGB fee deduction savings, order history (`delegateType`
stop-loss/take-profit), and full real-time partner rebate bills (`funding-financial-records`
+ `tax/spot-record`).
"""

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
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.bitget.stock_flows import token_pair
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
        # Public market quotes
        "/api/v2/spot/market/tickers",
        "/api/v3/market/history-candles",
        "/api/v2/mix/market/tickers",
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


class BitgetReadOnlyClient:
    """Async read-only Bitget client enforcing `GET`-only requests and path whitelisting."""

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

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        rows = await self._safe_get("/api/v3/market/history-candles", [
            ("category", "SPOT"), ("symbol", asset + "USDT"), ("interval", "1m"),
            ("startTime", open_ms - 1), ("endTime", open_ms + 60_000), ("limit", 2),
        ], signed=False)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, list) and len(row) >= 5 and str(row[0]) == str(open_ms):
                    return str(row[4])
        return None

    async def fetch_live_overview_bundle(self) -> dict[str, Any]:
        """Auto-detect UTA v3 vs Classic v2 and fetch live account assets (UTA + Funding), positions, and quotes."""
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        spot_tickers_raw = await self._safe_get(
            "/api/v2/spot/market/tickers",
            signed=False,
            default=[],
            field_name="spot_tickers",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        spot_tickers: dict[str, str] = {"USDT": "1", "USDC": "1", "FDUSD": "1", "USD1": "1"}
        if isinstance(spot_tickers_raw, list):
            for tk in spot_tickers_raw:
                if not isinstance(tk, dict):
                    continue
                sym = str(tk.get("symbol") or "").upper()
                lp = str(tk.get("lastPr") or tk.get("close") or "")
                if sym.endswith("USDT") and lp:
                    spot_tickers[sym[:-4]] = lp

        try:
            uta_assets = await self.get("/api/v3/account/assets")
            if not _is_valid_bitget_uta_assets(uta_assets):
                raise BitgetApiError(200, "/api/v3/account/assets", "MALFORMED", "Malformed Bitget UTA assets payload")
            account_mode = "UTA"
        except Exception as exc:
            if _is_fatal_bitget_error(exc):
                raise
            if isinstance(exc, BitgetApiError) and (
                exc.status_code == 401
                or exc.code
                in (
                    "MALFORMED",
                    "40012",
                    "40009",
                    "400172",
                    "40014",
                    "40001",
                    "40002",
                    "40003",
                    "40004",
                    "40005",
                    "40006",
                    "40007",
                    "40008",
                    "40013",
                    "40037",
                )
            ):
                raise
            uta_assets = None
            account_mode = "CLASSIC"

        if account_mode == "UTA":
            settings = await self._safe_get(
                "/api/v3/account/settings",
                default={},
                field_name="settings",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            funding_assets = await self._safe_get(
                "/api/v3/account/funding-assets",
                default=_MISSING,
                field_name="funding_assets",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            cur_pos = await self._safe_get(
                "/api/v3/position/current-position",
                [("category", "USDT-FUTURES")],
                default={},
                field_name="futures_positions",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            open_ords_res = await self._safe_get(
                "/api/v3/trade/unfilled-orders",
                [("category", "USDT-FUTURES")],
                default={},
                field_name="futures_open_orders",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            open_ords = (
                (open_ords_res.get("list") or [])
                if isinstance(open_ords_res, dict)
                else (open_ords_res if isinstance(open_ords_res, list) else [])
            )
            pos_list = (
                (cur_pos.get("list") or [])
                if isinstance(cur_pos, dict)
                else (cur_pos if isinstance(cur_pos, list) else [])
            )
            uid_val = ""
            if isinstance(settings, dict):
                uid_val = str(settings.get("uid") or settings.get("userId") or "")
            if not uid_val and isinstance(uta_assets, dict):
                uid_val = str(uta_assets.get("uid") or uta_assets.get("userId") or "")
            if funding_assets is _MISSING:
                funding_list: list[dict[str, Any]] = []
            elif not valid_funding_assets(funding_assets):
                if "funding_assets" not in failed_fields:
                    failed_fields.append("funding_assets")
                warnings.append("funding_assets: malformed response structure")
                invalid_wallet_fields.append("funding_assets")
                funding_list = []
            else:
                funding_list = [dict(a) for a in funding_assets]
            stock_bundle = await self._fetch_stock_bundle(
                account_mode="UTA",
                uta_assets=uta_assets,
                funding_assets=funding_list,
                classic_balances=[],
                failed_fields=failed_fields,
                warnings=warnings,
            )
            out_uta: dict[str, Any] = {
                "uid": uid_val,
                "account_mode": "UTA",
                "settings": dict(settings) if isinstance(settings, dict) else {},
                "uta_assets": uta_assets if isinstance(uta_assets, (dict, list)) else {},
                "funding_assets": funding_list,
                "classic_balances": [],
                "futures_accounts": [],
                "futures_positions": [dict(p) for p in (pos_list or []) if isinstance(p, dict)],
                "futures_open_orders": [dict(o) for o in (open_ords or []) if isinstance(o, dict)],
                "spot_tickers": spot_tickers,
                "stock_bundle": stock_bundle,
            }
            if invalid_wallet_fields:
                out_uta["_invalid_wallet_fields"] = invalid_wallet_fields
            if failed_fields:
                out_uta["_failed_fields"] = failed_fields
            if warnings:
                out_uta["_warnings"] = warnings
            return out_uta

        info = await self._safe_get(
            "/api/v2/spot/account/info",
            default={},
            field_name="settings",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        all_bal = await self._safe_get(
            "/api/v2/account/all-account-balance",
            default=_MISSING,
            field_name="classic_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if all_bal is not _MISSING and not isinstance(all_bal, list):
            if "classic_balances" not in failed_fields:
                failed_fields.append("classic_balances")
            warnings.append("classic_balances: malformed response structure")
            all_bal = []
        elif all_bal is _MISSING:
            all_bal = []

        spot_v2_assets = await self._safe_get(
            "/api/v2/spot/account/assets",
            default=_MISSING,
            field_name="spot_assets",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if spot_v2_assets is not _MISSING and not _is_valid_bitget_spot_assets(spot_v2_assets):
            if "spot_assets" not in failed_fields:
                failed_fields.append("spot_assets")
            warnings.append("spot_assets: malformed response structure")
            spot_v2_assets = []
        elif spot_v2_assets is _MISSING:
            spot_v2_assets = []

        mix_acc = await self._safe_get(
            "/api/v2/mix/account/accounts",
            [("productType", "USDT-FUTURES")],
            default=_MISSING,
            field_name="futures_accounts",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if mix_acc is not _MISSING and not isinstance(mix_acc, list):
            if "futures_accounts" not in failed_fields:
                failed_fields.append("futures_accounts")
            warnings.append("futures_accounts: malformed response structure")
            mix_acc = []
        elif mix_acc is _MISSING:
            mix_acc = []

        if {"classic_balances", "spot_assets", "futures_accounts"}.issubset(set(failed_fields)):
            raise BitgetApiError(
                200,
                "/api/v2/spot/account/assets",
                "MALFORMED",
                "; ".join(warnings) or "Malformed Bitget Classic balance payload",
            )
        mix_pos = await self._safe_get(
            "/api/v2/mix/position/all-position",
            [("productType", "USDT-FUTURES"), ("marginCoin", "USDT")],
            default=[],
            field_name="futures_positions",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        mix_open_res = await self._safe_get(
            "/api/v2/mix/order/orders-pending",
            [("productType", "USDT-FUTURES")],
            default={},
            field_name="futures_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        mix_open = (
            (mix_open_res.get("entrustedList") or [])
            if isinstance(mix_open_res, dict)
            else (mix_open_res if isinstance(mix_open_res, list) else [])
        )
        classic_list = [dict(b) for b in (all_bal or []) if isinstance(b, dict)]
        stock_bundle_classic = await self._fetch_stock_bundle(
            account_mode="CLASSIC",
            uta_assets={},
            funding_assets=[],
            classic_balances=classic_list,
            failed_fields=failed_fields,
            warnings=warnings,
        )
        out_classic: dict[str, Any] = {
            "uid": str((info or {}).get("userId") or (info or {}).get("uid") or ""),
            "account_mode": "CLASSIC",
            "settings": dict(info) if isinstance(info, dict) else {},
            "uta_assets": {},
            "funding_assets": [],
            "classic_balances": classic_list,
            "spot_assets": spot_v2_assets,
            "futures_accounts": [dict(a) for a in (mix_acc or []) if isinstance(a, dict)],
            "futures_positions": [dict(p) for p in (mix_pos or []) if isinstance(p, dict)],
            "futures_open_orders": [dict(o) for o in (mix_open or []) if isinstance(o, dict)],
            "spot_tickers": spot_tickers,
            "stock_bundle": stock_bundle_classic,
        }
        if failed_fields:
            out_classic["_failed_fields"] = failed_fields
        if warnings:
            out_classic["_warnings"] = warnings
        return out_classic

    async def _fetch_stock_bundle(
        self,
        *,
        account_mode: str,
        uta_assets: Any,
        funding_assets: Sequence[dict[str, Any]],
        classic_balances: Sequence[dict[str, Any]],
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Fetch Bitget Stock+ real US stock sub-account & Spot rToken fills (graceful degradation if unopened)."""
        sp_acc = await self._safe_get(
            "/api/v3/stockplus/asset/account",
            default=None,
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        sp_pos_raw = await self._safe_get(
            "/api/v3/stockplus/asset/stock-position",
            default=None,
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        sp_positions = (
            (sp_pos_raw.get("list") or [])
            if isinstance(sp_pos_raw, dict)
            else (sp_pos_raw if isinstance(sp_pos_raw, list) else [])
        )
        sp_executions: list[dict[str, Any]] = []
        sp_transfers: list[dict[str, Any]] = []

        has_sp_equity = False
        if isinstance(sp_acc, dict):
            has_sp_equity = any(
                float(sp_acc.get(k) or 0.0) > 0
                for k in ("totalEquity", "netLiquidationValue", "usdtEquity", "equity", "cashBalance", "available")
            )
        elif isinstance(sp_acc, list) and sp_acc:
            has_sp_equity = True

        if has_sp_equity or sp_positions:
            td_ex = await self._safe_get("/api/v3/stockplus/trade/today-executions", [("limit", 100)], default={})
            hs_ex = await self._safe_get("/api/v3/stockplus/trade/history-executions", [("limit", 100)], default={})
            tr_res = await self._safe_get("/api/v3/stockplus/asset/transfer-records", [("limit", 100)], default={})

            for src_ex in (td_ex, hs_ex):
                rows_ex = (src_ex.get("list") or []) if isinstance(src_ex, dict) else (src_ex if isinstance(src_ex, list) else [])
                for rx in rows_ex or []:
                    if isinstance(rx, dict):
                        sp_executions.append(dict(rx))
            rows_tr = (tr_res.get("list") or []) if isinstance(tr_res, dict) else (tr_res if isinstance(tr_res, list) else [])
            for rtr in rows_tr or []:
                if isinstance(rtr, dict):
                    sp_transfers.append(dict(rtr))

        held_rtokens: set[str] = set()
        uta_arr = (
            (uta_assets.get("assets") or uta_assets.get("list") or [])
            if isinstance(uta_assets, dict)
            else (uta_assets if isinstance(uta_assets, list) else [])
        )
        for ca in uta_arr:
            if isinstance(ca, dict) and float(ca.get("equity") or ca.get("available") or 0.0) > 0:
                c_nm = str(ca.get("coin") or "").strip()
                if classify_spot_stock_token(c_nm, exchange="BITGET"):
                    held_rtokens.add(c_nm.upper())
        for fa in funding_assets:
            if float(fa.get("balance") or fa.get("available") or 0.0) > 0:
                c_nm = str(fa.get("coin") or "").strip()
                if classify_spot_stock_token(c_nm, exchange="BITGET"):
                    held_rtokens.add(c_nm.upper())
        for cb in classic_balances:
            c_nm = str(cb.get("coin") or "").strip()
            if float(cb.get("available") or cb.get("usdtBalance") or 0.0) > 0 and classify_spot_stock_token(c_nm, exchange="BITGET"):
                held_rtokens.add(c_nm.upper())

        spot_stock_fills: dict[str, list[dict[str, Any]]] = {}
        for tok in sorted(held_rtokens)[:10]:
            if account_mode == "UTA":
                f_res = await self._safe_get(
                    "/api/v3/trade/fills",
                    [("category", "SPOT"), ("symbol", f"{tok}USDT"), ("limit", 100)],
                    default={},
                )
            else:
                f_res = await self._safe_get(
                    "/api/v2/spot/trade/fills",
                    [("symbol", f"{tok}USDT"), ("limit", 100)],
                    default=[],
                )
            f_rows = (f_res.get("list") or []) if isinstance(f_res, dict) else (f_res if isinstance(f_res, list) else [])
            spot_stock_fills[tok] = [dict(r) for r in (f_rows or []) if isinstance(r, dict)]

        if account_mode == "UTA":
            spot_fr = await self._safe_get(
                "/api/v3/account/fee-rate",
                [("category", "SPOT"), ("symbol", "RNVDAUSDT")],
                default={},
            )
            if not isinstance(spot_fr, dict) or (
                spot_fr.get("makerFeeRate") is None and spot_fr.get("takerFeeRate") is None
            ):
                spot_fr = await self._safe_get(
                    "/api/v3/user/fee-rate",
                    [("category", "SPOT"), ("symbol", "RNVDAUSDT")],
                    default={},
                )
        else:
            spot_fr = await self._safe_get(
                "/api/v2/common/trade-rate",
                [("symbol", "RNVDAUSDT"), ("businessType", "spot")],
                default={},
            )

        return {
            "stockplus_account": dict(sp_acc) if isinstance(sp_acc, dict) else (list(sp_acc) if isinstance(sp_acc, list) else {}),
            "stockplus_positions": [dict(p) for p in (sp_positions or []) if isinstance(p, dict)],
            "stockplus_executions": sp_executions,
            "stockplus_transfers": sp_transfers,
            "spot_stock_fills": spot_stock_fills,
            "spot_stock_fee_rate": dict(spot_fr) if isinstance(spot_fr, dict) else {},
        }

    async def fetch_stock_token_history(
        self, *, account_mode: str, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        uta = account_mode == "UTA"
        path = "/api/v3/trade/fills" if uta else "/api/v2/spot/trade/fills"
        # The exchange exposes at most 90 days of private spot fills.
        now_ms = until_sec * 1000
        start = max(since_sec * 1000, now_ms - 90 * 86400 * 1000 + 1000)
        result = []
        while start <= now_ms:
            end = min(start + BG_WINDOW_MS, now_ms)
            params = {"startTime": start, "endTime": end, "limit": 100}
            if uta:
                params["category"] = "SPOT"
            seen = set()
            while True:
                try:
                    res = await self.get(path, params)
                except (BitgetApiError, httpx.TransportError) as exc:
                    warnings.append(f"stock_token_fills: {exc}")
                    return result
                rows = res.get("list") if isinstance(res, dict) else res
                # UTA explicitly returns a null list on empty pages. Missing fields
                # are a different response and must leave the scan retryable.
                if uta and isinstance(res, dict) and "list" in res and "cursor" in res and rows is None:
                    rows = []
                if not isinstance(rows, list):
                    if not warnings:
                        warnings.append("stock_token_fills: missing Bitget trade list")
                    return result
                if not all(isinstance(r, dict) and r.get("symbol") and (r.get("execId") or r.get("tradeId")) for r in rows):
                    warnings.append("stock_token_fills: invalid Bitget trade")
                    return result
                result.extend(r for r in rows if token_pair(r))
                cursor = res.get("cursor") if uta and isinstance(res, dict) else (rows[-1].get("tradeId") if len(rows) == 100 else None)
                if not cursor and len(rows) < 100:
                    break
                if not isinstance(cursor, (str, int)) or not cursor or cursor in seen:
                    warnings.append("stock_token_fills: Bitget pagination did not advance")
                    return result
                params["cursor" if uta else "idLessThan"] = cursor
                seen.add(cursor)
            start = end + 1
        return result

    async def fetch_stock_cash_history(
        self, *, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        # Stock+ cash-flow accepts *seconds* and page/size. It is the posted receipt
        # for purchases, sales, transfers, dividends and charges in the stock account.
        result = []
        page = 1
        previous = None
        while True:
            try:
                res = await self.get("/api/v3/stockplus/asset/cash-flow", [
                    ("startTime", since_sec), ("endTime", until_sec), ("page", page), ("size", 500),
                ])
            except (BitgetApiError, httpx.TransportError) as exc:
                warnings.append(f"stockplus_cashflows: {exc}")
                return result
            rows = res.get("list") if isinstance(res, dict) else res
            if not isinstance(rows, list):
                if not warnings:
                    warnings.append("stockplus_cashflows: missing Bitget posting list")
                return result
            if rows and rows == previous:
                warnings.append("stockplus_cashflows: Bitget pagination did not advance")
                return result
            result.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < 500:
                break
            previous = rows
            page += 1
        return result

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
