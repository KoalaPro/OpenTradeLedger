"""Strictly read-only Gate.io API v4 signed client with 29-day sliding window backfill."""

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
from opentradeledger.adapters.read_transport import READ_RETRY_DELAYS, TRANSIENT_READ_ERRORS, retry_read_get
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.gate.stock_markets import MARKETS, deal_key, deal_metadata, order_id
from opentradeledger.core.venue_primitives import dec
from opentradeledger.adapters.gate.stock_flows import token_pair, transaction_key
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


class GateReadOnlyClient:
    """HMAC-SHA512 signed read-only REST client for Gate API v4."""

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

    # ── Live Account, Fee Tier & Active Positions ──────────────────────────────

    async def fetch_live_overview_bundle(self) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []
        wallet_total = await self._safe_get(
            "/wallet/total_balance",
            default=_MISSING,
            field_name="wallet_total",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if wallet_total is not _MISSING and not _is_valid_gate_wallet_total(wallet_total):
            if "wallet_total" not in failed_fields:
                failed_fields.append("wallet_total")
            warnings.append("wallet_total: malformed response structure")
            wallet_total = {}
        elif wallet_total is _MISSING:
            wallet_total = {}

        unified = await self._safe_get(
            "/unified/accounts",
            default=_MISSING,
            field_name="unified",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if unified is not _MISSING and not _is_valid_gate_unified(unified):
            if "unified" not in failed_fields:
                failed_fields.append("unified")
            warnings.append("unified: malformed response structure")
            unified = {}
        elif unified is _MISSING:
            unified = {}

        futures_acc = await self._safe_get(
            "/futures/usdt/accounts",
            default=_MISSING,
            field_name="futures_account",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if futures_acc is not _MISSING and not _is_valid_gate_futures_account(futures_acc):
            if "futures_account" not in failed_fields:
                failed_fields.append("futures_account")
            warnings.append("futures_account: malformed response structure")
            futures_acc = {}
        elif futures_acc is _MISSING:
            futures_acc = {}

        spot_accounts = await self._safe_get(
            "/spot/accounts",
            default=_MISSING,
            field_name="spot_accounts",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if spot_accounts is not _MISSING and not _is_valid_gate_spot_accounts(spot_accounts):
            if "spot_accounts" not in failed_fields:
                failed_fields.append("spot_accounts")
            warnings.append("spot_accounts: malformed response structure")
            spot_accounts = []
        elif spot_accounts is _MISSING:
            spot_accounts = []

        futures_pos = await self._safe_get(
            "/futures/usdt/positions",
            default=[],
            field_name="futures_positions",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        futures_open_orders = await self._safe_get(
            "/futures/usdt/orders",
            [("status", "open")],
            default=[],
            field_name="futures_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        futures_price_orders = await self._safe_get(
            "/futures/usdt/price_orders",
            [("status", "open")],
            default=[],
            field_name="futures_price_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        wallet_fee = await self._safe_get(
            "/wallet/fee",
            default={},
            field_name="wallet_fee",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        account_detail = await self._safe_get(
            "/account/detail",
            default={},
            field_name="account_detail",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        stock_assets = await self._safe_get(
            "/stock/users/assets",
            default=_MISSING,
            field_name="stock_assets",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if stock_assets is not _MISSING and not _is_valid_gate_stock_assets(stock_assets):
            if "stock_assets" not in failed_fields:
                failed_fields.append("stock_assets")
            warnings.append("stock_assets: malformed response structure")
            stock_assets = {}
        elif stock_assets is _MISSING:
            stock_assets = {}
        stock_positions = await self._stock_positions_by_market(failed_fields, warnings)
        stock_open_orders = await self._safe_get(
            "/stock/orders",
            default={},
            field_name="stock_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        stock_fee_rates = await self._safe_get(
            "/stock/fee-rate",
            default={},
            field_name="stock_fee_rates",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        copy_probe = await self.probe_copy_trading_positions(
            failed_fields=failed_fields,
            warnings=warnings,
        )

        active_f_pos = [
            p for p in (futures_pos if isinstance(futures_pos, list) else [])
            if float(p.get("size") or 0) != 0
        ]

        spot_stock_tickers: dict[str, str] = {}
        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        uni_balances = unified.get("balances") if isinstance(unified, dict) else None
        if isinstance(uni_balances, dict):
            for ccy_k, b_obj in uni_balances.items():
                if not isinstance(b_obj, dict):
                    continue
                qty_v = float(b_obj.get("available") or 0) + float(b_obj.get("freeze") or b_obj.get("locked") or 0)
                if qty_v <= 0:
                    continue
                t_info = classify_spot_stock_token(str(ccy_k), exchange="GATE")
                if not t_info:
                    continue
                tok_s = t_info["token_symbol"]
                pair_s = f"{tok_s}_USDT"
                tk_res = await self._safe_get(
                    "/spot/tickers",
                    [("currency_pair", pair_s)],
                    default=[],
                    signed=False,
                    field_name="spot_stock_bundle",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(tk_res, list) and tk_res and isinstance(tk_res[0], dict) and tk_res[0].get("last"):
                    spot_stock_tickers[tok_s] = str(tk_res[0]["last"])
                tr_res = await self._safe_get(
                    "/spot/my_trades",
                    [("currency_pair", pair_s), ("limit", 100)],
                    default=[],
                    field_name="spot_stock_bundle",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(tr_res, list):
                    spot_stock_trades[tok_s] = [dict(r) for r in tr_res if isinstance(r, dict)]

        unwrapped_stock_assets = (
            stock_assets["data"]
            if (isinstance(stock_assets, dict) and "data" in stock_assets)
            else stock_assets
        )
        out: dict[str, Any] = {
            "wallet_total": wallet_total if isinstance(wallet_total, dict) else {},
            "unified": unified if isinstance(unified, dict) else {},
            "futures_account": futures_acc if isinstance(futures_acc, dict) else {},
            "spot_accounts": [dict(r) for r in spot_accounts if isinstance(r, dict)] if isinstance(spot_accounts, list) else [],
            "futures_positions": active_f_pos,
            "futures_open_orders": futures_open_orders if isinstance(futures_open_orders, list) else [],
            "futures_price_orders": futures_price_orders if isinstance(futures_price_orders, list) else [],
            "wallet_fee": wallet_fee if isinstance(wallet_fee, dict) else {},
            "account_detail": account_detail if isinstance(account_detail, dict) else {},
            "stock_assets": dict(unwrapped_stock_assets) if isinstance(unwrapped_stock_assets, dict) else {},
            "stock_positions": stock_positions,
            "stock_open_orders": ((stock_open_orders.get("data") or {}).get("list") or [])
            if isinstance(stock_open_orders, dict)
            else [],
            "stock_fee_rates": ((stock_fee_rates.get("data") or {}).get("list") or [])
            if isinstance(stock_fee_rates, dict)
            else [],
            "spot_stock_bundle": {
                "tickers": spot_stock_tickers,
                "trades": spot_stock_trades,
            },
            "copy_trading_probe": copy_probe,
        }
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _stock_position_page(self, market):
        path = "/stock/positions"
        # Throttling and transport failures share the same per-page attempt budget.
        for attempt in range(len(READ_RETRY_DELAYS) + 1):
            delay = self._last_stock_page_request.get(path, 0.0) + 0.35 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_stock_page_request[path] = time.monotonic()
            try:
                response = await self._get_once(path, [("exchange", market.lower())], signed=True)
                if isinstance(response, dict) and response.get("label"):
                    raise GateApiHttpError(200, path, response)
                return response
            except GateApiHttpError as exc:
                label = exc.detail.get("label") if isinstance(exc.detail, dict) else ""
                if (exc.status_code != 429 and label != "TOO_MANY_REQUESTS") or attempt == len(READ_RETRY_DELAYS):
                    raise
                await asyncio.sleep(2 ** attempt)
            except TRANSIENT_READ_ERRORS:
                if attempt == len(READ_RETRY_DELAYS):
                    raise
                await asyncio.sleep(READ_RETRY_DELAYS[attempt])

    async def _stock_positions_by_market(self, failed_fields, warnings):
        positions = {}
        for market in MARKETS:
            field = f"stock_positions:{market}"
            try:
                response = await self._stock_position_page(market)
            except (GateApiHttpError, httpx.TransportError) as exc:
                failed_fields.append(field)
                warnings.append(f"{field}: {exc}")
                continue
            data = response.get("data") if isinstance(response, dict) else response
            rows = data.get("list") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("symbol") for r in rows):
                failed_fields.append(field)
                warnings.append(f"{field}: missing Gate position list")
                continue
            for row in rows:
                # Some servers may return multiple markets even with the filter.
                # Keep the row only for its own exchange, preserving leading zeroes.
                exchange = str(row.get("exchange") or market).strip().upper()
                if exchange == market:
                    positions[(market, row["symbol"])] = {**row, "exchange": market.lower()}
        return list(positions.values())

    async def fetch_contract_specs(self) -> dict[str, dict[str, Any]]:
        rows = await self._safe_get("/futures/usdt/contracts", default=[], signed=False)
        out: dict[str, dict[str, Any]] = {}
        if isinstance(rows, list):
            for item in rows:
                name = str(item.get("name") or "").strip()
                if name:
                    out[name] = item
        return out

    async def probe_copy_trading_positions(
        self,
        *,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        try:
            data = await self.raw_get("/copy_trading/positions")
            items = (data.get("data") or {}).get("list") if isinstance(data, dict) else data
            return {
                "accessible": True,
                "reason": "OK",
                "positions": items if isinstance(items, list) else [],
            }
        except Exception as exc:
            if _is_fatal_gate_error(exc):
                raise
            label = ""
            status_code = getattr(exc, "status_code", 0)
            detail = getattr(exc, "detail", None)
            if isinstance(detail, dict):
                label = str(detail.get("label") or detail.get("message") or "")
            warning = f"copy_trading_probe: {exc}"
            if is_unopened_gate_copy_probe(warning):
                return {"accessible": False, "reason": "permission not open yet", "positions": []}
            if warnings is not None:
                warnings.append(warning)
            if failed_fields is not None and "copy_trading_probe" not in failed_fields:
                failed_fields.append("copy_trading_probe")
            return {
                "accessible": False,
                "reason": label or (f"HTTP_{status_code}" if status_code else str(exc)),
                "positions": [],
            }

    async def _safe_get(
        self,
        subpath: str,
        query_params: Sequence[tuple[str, Optional[str | int]]] = (),
        *,
        default: Any = None,
        signed: bool = True,
        field_name: str = "",
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> Any:
        try:
            return await self.raw_get(subpath, query_params, signed=signed)
        except Exception as exc:
            if _is_fatal_gate_error(exc):
                raise
            # An unopened Unified account is an authoritative classic-mode response.
            # A generic permission denial must still retain the previous snapshot and warn.
            if (field_name == "unified" and subpath == "/unified/accounts" and not query_params
                    and isinstance(exc, GateApiHttpError) and exc.status_code == 403
                    and isinstance(exc.detail, dict) and exc.detail.get("label") == "REQUEST_FORBIDDEN"
                    and str(exc.detail.get("message", "")).strip().lower() == "please open the unified account"):
                return {"mode": "classic", "balances": {}}
            logger.debug("Optional Gate GET %s skipped: %s", subpath, exc)
            if warnings is not None:
                warnings.append(f"{field_name or subpath}: {exc}")
            if failed_fields is not None and field_name and field_name not in failed_fields:
                failed_fields.append(field_name)
            return default

    # ── Sliding-Window Historical Backfill & Incremental Pulls ─────────────────

    def _iter_windows(self, since_sec: int, until_sec: Optional[int] = None) -> list[tuple[int, int]]:
        end = int(until_sec if until_sec is not None else self._clock_sec())
        start_floor = max(0, int(since_sec))
        windows: list[tuple[int, int]] = []
        cursor = end
        while cursor > start_floor:
            w_from = max(start_floor, cursor - WINDOW_DAYS_SEC)
            windows.append((w_from, cursor))
            cursor = w_from
        return windows

    async def _paginate_futures_window_list(
        self,
        subpath: str,
        *,
        since_sec: int,
        extra_params: Sequence[tuple[str, str | int]] = (),
        max_empty_windows: int | None = 3,
        warnings: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_count = 0
            seen_ids: set[str] = set()
            while True:
                params: list[tuple[str, Optional[str | int]]] = [
                    *extra_params,
                    ("from", w_from),
                    ("to", w_to),
                    ("limit", 100),
                    ("offset", offset),
                ]
                rows = await self._safe_get(subpath, params, default=None, warnings=warnings)
                if not isinstance(rows, list):
                    if warnings is not None:
                        if not warnings:
                            warnings.append(f"{subpath}: missing order history list")
                        return results
                    break
                if not rows:
                    break
                if warnings is not None:
                    ids = {str(r.get("id") or "") for r in rows if isinstance(r, dict)}
                    if "" in ids or not ids - seen_ids:
                        warnings.append(f"{subpath}: missing order ID or repeated page")
                        return results
                    seen_ids.update(ids)
                results.extend(rows)
                window_count += len(rows)
                if len(rows) < 100:
                    break
                offset += 100
            if window_count == 0:
                empty_streak += 1
                if max_empty_windows is not None and empty_streak >= max_empty_windows:
                    break
            else:
                empty_streak = 0
        return results

    async def fetch_futures_closes(self, *, since_sec: int) -> list[dict[str, Any]]:
        rows = await self._paginate_futures_window_list(
            "/futures/usdt/position_close", since_sec=since_sec
        )
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = f"{r.get('contract')}_{r.get('first_open_time')}_{r.get('time')}_{r.get('side')}"
            dedup[key] = r
        return sorted(dedup.values(), key=lambda x: float(x.get("time") or 0), reverse=True)

    async def fetch_futures_trades(self, *, since_sec: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_count = 0
            while True:
                rows = await self._safe_get(
                    "/futures/usdt/my_trades_timerange",
                    [("from", w_from), ("to", w_to), ("limit", 500), ("offset", offset)],
                    default=[],
                )
                if not isinstance(rows, list) or not rows:
                    break
                results.extend(rows)
                window_count += len(rows)
                if len(rows) < 500:
                    break
                offset += 500
            if window_count == 0:
                empty_streak += 1
                if empty_streak >= 3:
                    break
            else:
                empty_streak = 0

        if not results:
            results = await self._paginate_futures_window_list(
                "/futures/usdt/my_trades", since_sec=since_sec
            )

        dedup: dict[str, dict[str, Any]] = {}
        for r in results:
            tid = str(r.get("id") or r.get("trade_id") or f"{r.get('order_id')}_{r.get('create_time')}_{r.get('size')}")
            dedup[tid] = {**r, "id": tid}
        return sorted(dedup.values(), key=lambda x: float(x.get("create_time") or 0), reverse=True)

    async def fetch_futures_finished_orders(self, *, since_sec: int) -> list[dict[str, Any]]:
        self.finished_order_warnings: list[str] = []
        since_sec = max(since_sec, int(self._clock_sec()) - 180 * 86400 + 60)
        rows = await self._paginate_futures_window_list(
            "/futures/usdt/orders_timerange", since_sec=since_sec,
            max_empty_windows=None, warnings=self.finished_order_warnings,
        )
        if self.finished_order_warnings:
            recent = await self._safe_get("/futures/usdt/orders", [("status", "finished"), ("limit", 100)], default=[])
            if isinstance(recent, list):
                rows.extend(recent)
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            oid = str(r.get("id") or "").strip()
            if oid and r.get("status") == "finished":
                dedup[oid] = r
        return sorted(dedup.values(), key=lambda x: float(x.get("create_time") or 0), reverse=True)

    async def fetch_futures_account_book(self, *, since_sec: int) -> list[dict[str, Any]]:
        rows = await self._paginate_futures_window_list(
            "/futures/usdt/account_book", since_sec=since_sec
        )
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = str(r.get("id") or f"{r.get('time')}_{r.get('type')}_{r.get('change')}_{r.get('text')}")
            dedup[key] = r
        return sorted(dedup.values(), key=lambda x: float(x.get("time") or 0), reverse=True)

    async def fetch_partner_rebates(self, *, since_sec: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        empty_streak = 0
        for w_from, w_to in self._iter_windows(since_sec):
            offset = 0
            window_rows: list[dict[str, Any]] = []
            while True:
                data = await self._safe_get(
                    "/rebate/partner/commission_history",
                    [("from", w_from), ("to", w_to), ("limit", 100), ("offset", offset)],
                    default={},
                )
                lst = data.get("list", []) if isinstance(data, dict) else []
                if not isinstance(lst, list) or not lst:
                    break
                window_rows.extend(lst)
                total = int(data.get("total") or 0) if isinstance(data, dict) else 0
                offset += len(lst)
                if len(lst) < 100 or (total > 0 and offset >= total):
                    break
            if not window_rows:
                empty_streak += 1
                if empty_streak >= 3:
                    break
            else:
                empty_streak = 0
                per_ts_occ: dict[str, int] = {}
                for r in sorted(window_rows, key=lambda x: (int(x.get("commission_time") or 0), str(x.get("commission_amount") or ""))):
                    base_k = f"{r.get('commission_time')}_{r.get('commission_amount')}_{r.get('commission_asset')}_{r.get('source')}"
                    occ = per_ts_occ.get(base_k, 0) + 1
                    per_ts_occ[base_k] = occ
                    results.append({**r, "_rebate_uid": f"{base_k}#{occ}"})

        dedup: dict[str, dict[str, Any]] = {}
        for r in results:
            dedup[str(r["_rebate_uid"])] = r
        return sorted(dedup.values(), key=lambda x: int(x.get("commission_time") or 0), reverse=True)

    async def fetch_spot_account_book(
        self,
        *,
        since_sec: Optional[int] = None,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        self.spot_book_warnings: list[str] = []
        dedup: dict[str, dict[str, Any]] = {}

        async def read_pages(bounds: list[tuple[str, int]], page_count: int) -> None:
            seen_in_window: set[str] = set()
            for page in range(1, page_count + 1):
                rows = await self._safe_get(
                    "/spot/account_book", [*bounds, ("limit", 100), ("page", page)],
                    default=[], field_name="spot_account_book", warnings=self.spot_book_warnings,
                )
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    self.spot_book_warnings.append("spot_account_book: invalid page")
                    return
                keys = set()
                for row in rows:
                    key = str(row.get("id") or f"{row.get('time')}_{row.get('type')}_{row.get('change')}")
                    keys.add(key)
                    dedup[key] = row
                if keys and keys <= seen_in_window:
                    self.spot_book_warnings.append("spot_account_book: repeated page")
                    return
                if len(rows) < 100:
                    return
                seen_in_window.update(keys)
            self.spot_book_warnings.append("spot_account_book: pagination limit reached")

        if since_sec is not None:
            for start, end in self._iter_windows(since_sec):
                # Gate accepts offsets up to 100,000 at 100 entries per page.
                await read_pages([("from", start), ("to", end)], 1001)
                if self.spot_book_warnings:
                    break
        if not dedup and not self.spot_book_warnings:
            await read_pages([], max_pages)
        return sorted(dedup.values(), key=lambda x: int(x.get("time") or 0), reverse=True)

    async def fetch_stock_token_history(
        self, *, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        # Unfiltered private fills also cover tokens sold before the first ledger sync.
        result = []
        for start, end in self._iter_windows(since_sec, until_sec):
            previous_first = None
            page = 1
            while True:
                try:
                    rows = await self.raw_get("/spot/my_trades", [
                        ("from", start), ("to", end), ("limit", 1000), ("page", page),
                    ])
                except (GateApiHttpError, httpx.TransportError) as exc:
                    warnings.append(f"stock_token_fills: {exc}")
                    return result
                if not isinstance(rows, list):
                    if not warnings:
                        warnings.append("stock_token_fills: missing Gate trade list")
                    return result
                if rows and not all(isinstance(r, dict) and r.get("id") and r.get("currency_pair") for r in rows):
                    warnings.append("stock_token_fills: invalid Gate trade")
                    return result
                if not rows:
                    break
                first = (rows[0]["currency_pair"], rows[0]["id"])
                if first == previous_first:
                    warnings.append("stock_token_fills: Gate pagination did not advance")
                    return result
                result.extend(r for r in rows if token_pair(r))
                if len(rows) < 1000:
                    break
                previous_first = first
                page += 1
        return result

    async def _stock_order_pages(self, path, params, *, page_size, max_pages, warnings, row_key):
        result = {}
        page = 1
        while max_pages is None or page <= max_pages:
            # Gate permits five requests/second on each stock endpoint.
            delay = self._last_stock_page_request.get(path, 0.0) + 0.2 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_stock_page_request[path] = time.monotonic()
            response = await self._safe_get(
                path, [*params, ("page", page), ("page_size", page_size)],
                default=_MISSING, field_name=path, warnings=warnings,
            )
            if response is _MISSING:
                break
            data = response.get("data") if isinstance(response, dict) else response
            rows = data.get("list") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not all(isinstance(r, dict) and row_key(r) for r in rows):
                warnings.append(f"{path}: invalid Gate stock records")
                break
            total_pages = int(dec(data.get("total_page"))) if isinstance(data, dict) else 0
            batch = {row_key(row): row for row in rows}
            if not batch:
                if page <= total_pages:
                    warnings.append(f"{path}: incomplete Gate stock page {page}")
                break
            if result.keys() >= batch.keys():
                warnings.append(f"{path}: Gate stock pagination did not advance")
                break
            result.update(batch)
            if page >= total_pages > 0 or (not total_pages and len(rows) < page_size):
                break
            page += 1
        return list(result.values())

    async def fetch_stock_orders_and_deals(
        self, *, max_pages: int = 10, known_quantities=None, warnings_out=None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        warnings = warnings_out if warnings_out is not None else []
        orders = await self._stock_order_pages(
            "/stock/orders/history", [], page_size=50, max_pages=max_pages,
            warnings=warnings, row_key=order_id,
        )
        deals = []
        for order in orders:
            oid = order_id(order)
            filled = dec(order.get("fill_volume") or order.get("filled_total") or order.get("filled_amount"))
            if filled <= 0 or (known_quantities or {}).get(oid) == filled:
                continue
            fills = await self._stock_order_pages(
                "/stock/orders/deals", [("order_id", oid)], page_size=100, max_pages=None,
                warnings=warnings, row_key=deal_key,
            )
            for fill in fills:
                if str(fill.get("order_id") or oid) != oid:
                    warnings.append(f"stock_deals: unexpected Gate order ID for {oid}")
                    continue
                deals.append({**deal_metadata(fill, order), "order_id": oid})
        return orders, deals

    async def fetch_stock_transactions(
        self, *, since_sec: int | None = None, until_sec: int | None = None,
        warnings_out: list[str] | None = None, max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        warnings = warnings_out if warnings_out is not None else []
        result: dict[str, dict[str, Any]] = {}
        # No time filter on first read: include all history the exchange exposes.
        # Subsequent reads have a fixed upper bound and overlap the previous
        # successful run. Gate restricts dated queries to three months per range.
        ranges = self._iter_windows(since_sec, until_sec) if since_sec is not None else [(None, None)]
        page_size = 500
        for start, end in ranges:
            page = 1
            seen = set()
            while True:
                params = [("page", page), ("page_size", page_size)]
                if start is not None:
                    params.extend([("begin_time", start), ("end_time", end)])
                try:
                    response = await self.raw_get("/stock/transactions", params)
                except (GateApiHttpError, httpx.TransportError, ValueError) as exc:
                    warnings.append(f"stock_transactions: {exc}")
                    return list(result.values())
                data = response.get("data") if isinstance(response, dict) else response
                rows = data.get("list") if isinstance(data, dict) else data
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    warnings.append("stock_transactions: missing Gate posting list")
                    return list(result.values())
                try:
                    total_pages = int(data.get("total_page") or 0) if isinstance(data, dict) else 0
                except (TypeError, ValueError):
                    warnings.append("stock_transactions: invalid Gate total pages")
                    return list(result.values())
                if not rows:
                    if page <= total_pages:
                        warnings.append("stock_transactions: incomplete Gate posting page")
                    break
                batch = {transaction_key(row): row for row in rows}
                if seen.issuperset(batch):
                    warnings.append("stock_transactions: Gate pagination did not advance")
                    return list(result.values())
                seen.update(batch)
                result.update(batch)
                if page >= total_pages > 0 or (not total_pages and len(rows) < page_size):
                    break
                if max_pages is not None and page >= max_pages:
                    warnings.append("stock_transactions: requested page limit reached")
                    return list(result.values())
                page += 1
        return list(result.values())
