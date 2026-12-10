"""Strictly GET-only MEXC Spot v3 & Futures v1 HTTP client (`api.mexc.com` + `contract.mexc.com`)."""

from __future__ import annotations

from functools import partial

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.balance_validation import finite_amount, wallet_rows
from opentradeledger.adapters.spot_trade_activity import discovery_batch
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS
from opentradeledger.adapters.compat_creds import MexcCredentials
from opentradeledger.adapters.stock_channels import (
    _KNOWN_CRYPTO_EXCLUSIONS,
    classify_spot_stock_token,
)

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


class MexcReadOnlyClient:
    """Strictly GET-only async client for MEXC Spot v3 and Futures v1 accounts."""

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

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        try:
            rows = await self.spot_request("GET", "/api/v3/klines", [
                ("symbol", asset + "USDT"), ("interval", "1m"),
                ("startTime", open_ms), ("endTime", open_ms + 59_999), ("limit", 1),
            ], signed=False)
        except MexcApiError as exc:
            if exc.status_code == 400:
                return None
            raise
        if isinstance(rows, list):
            for row in rows:
                if (isinstance(row, list) and len(row) >= 7 and str(row[0]) == str(open_ms)
                        and str(row[6]) in (str(open_ms + 59_999), str(open_ms + 60_000))):
                    return str(row[4])
        return None

    async def fetch_live_overview_bundle(self, *, previous_stock_bundle: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Fetch live Spot + Futures balances, open positions, open orders, referCode, MX deduct status, and tickers."""
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        refer_code = ""
        try:
            ref_res = await self.spot_request("GET", "/api/v3/rebate/referCode", signed=True)
            if isinstance(ref_res, Mapping):
                refer_code = str(ref_res.get("referCode") or "").strip()
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            logger.debug("MEXC referCode probe skipped: %s", exc)

        mx_deduct: dict[str, Any] = {}
        try:
            mxd_res = await self.spot_request("GET", "/api/v3/mxDeduct/enable", signed=True)
            if isinstance(mxd_res, Mapping):
                data_obj = mxd_res.get("data")
                mx_deduct = dict(data_obj) if isinstance(data_obj, Mapping) else dict(mxd_res)
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            logger.debug("MEXC mxDeduct probe skipped: %s", exc)

        spot_balances: list[dict[str, Any]] = []
        non_stable_coins: set[str] = {"MX"}
        spot_err: Optional[Exception] = None
        try:
            sp_acc = await self.spot_request("GET", "/api/v3/account", signed=True)
            rows = sp_acc.get("balances") if isinstance(sp_acc, Mapping) else None
            if not valid_spot_balances(rows):
                invalid_wallet_fields.append("spot_balances")
                raise MexcApiError("Malformed MEXC spot account payload", status_code=200)
            for b in sp_acc["balances"]:
                free_v = float(b.get("free") if b.get("free") is not None else (b.get("balance") or 0.0))
                lock_v = float(b.get("locked") or 0.0)
                if free_v + lock_v > 0:
                    asset_u = str(b.get("asset") or "").strip().upper()
                    spot_balances.append({**b, "free": b["free"] if "free" in b else b["balance"]})
                    if asset_u and asset_u not in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
                        non_stable_coins.add(asset_u)
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            spot_err = exc
            logger.warning("MEXC Spot /api/v3/account error: %s", exc)
            failed_fields.append("spot_balances")
            warnings.append(f"spot_balances: {exc}")

        fut_assets_res, open_pos_res, open_ord_res, tiered_res = await asyncio.gather(
            self.futures_request("GET", "/api/v1/private/account/assets", signed=True),
            self.futures_request("GET", "/api/v1/private/position/open_positions", signed=True),
            self.futures_request(
                "GET",
                "/api/v1/private/order/list/open_orders",
                [("page_num", 1), ("page_size", 100)],
                signed=True,
            ),
            self.futures_request("GET", "/api/v1/private/account/tiered_fee_rate", signed=True),
            return_exceptions=True,
        )

        raw_fut_list: Optional[list[Any]] = None
        if not isinstance(fut_assets_res, BaseException):
            if isinstance(fut_assets_res, Mapping) and "data" in fut_assets_res and isinstance(fut_assets_res["data"], list):
                raw_fut_list = fut_assets_res["data"]
            elif isinstance(fut_assets_res, list):
                raw_fut_list = fut_assets_res
            if not valid_futures_assets(raw_fut_list):
                invalid_wallet_fields.append("futures_assets")
                fut_assets_res = MexcApiError("Malformed MEXC futures assets payload", status_code=200)
                raw_fut_list = None

        for f_name, f_res in (
            ("futures_assets", fut_assets_res),
            ("futures_positions", open_pos_res),
            ("futures_open_orders", open_ord_res),
            ("tiered_fee_rate", tiered_res),
        ):
            if isinstance(f_res, BaseException):
                if isinstance(f_res, asyncio.CancelledError) or _is_fatal_mexc_error(f_res):
                    raise f_res
                failed_fields.append(f_name)
                warnings.append(f"{f_name}: {f_res}")

        if spot_err is not None and isinstance(fut_assets_res, BaseException):
            raise spot_err

        futures_assets: list[dict[str, Any]] = []
        if raw_fut_list is not None:
            for a in raw_fut_list:
                if any(
                    abs(float(a.get(k) or 0.0)) > 0
                    for k in ("equity", "cashBalance", "availableBalance", "bonus", "unrealized", "positionMargin")
                ):
                    cur_u = str(a.get("currency") or "").strip().upper()
                    futures_assets.append(dict(a))
                    if cur_u and cur_u not in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
                        non_stable_coins.add(cur_u)

        futures_positions: list[dict[str, Any]] = []
        if isinstance(open_pos_res, Mapping) and isinstance(open_pos_res.get("data"), list):
            futures_positions = [dict(p) for p in open_pos_res["data"] if float(p.get("holdVol") or 0.0) > 0]

        futures_open_orders: list[dict[str, Any]] = []
        if isinstance(open_ord_res, Mapping):
            d_ord = open_ord_res.get("data")
            if isinstance(d_ord, list):
                futures_open_orders = [dict(o) for o in d_ord]
            elif isinstance(d_ord, Mapping) and isinstance(d_ord.get("resultList"), list):
                futures_open_orders = [dict(o) for o in d_ord["resultList"]]

        tiered_fee_rate: Any = (
            tiered_res.get("data") if isinstance(tiered_res, Mapping) else {}
        )

        spot_tickers: dict[str, str] = {}
        for coin_u in sorted(non_stable_coins):
            try:
                tk = await self.spot_request(
                    "GET",
                    "/api/v3/ticker/price",
                    [("symbol", f"{coin_u}USDT")],
                    signed=False,
                )
                if isinstance(tk, Mapping) and tk.get("price"):
                    spot_tickers[coin_u] = str(tk["price"])
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                continue

        stock_bundle = await self._fetch_stock_bundle(
            spot_balances, previous=previous_stock_bundle, refresh_markets=True,
            failed_fields=failed_fields,
            warnings=warnings,
        )

        out: dict[str, Any] = {
            "refer_code": refer_code,
            "mx_deduct": mx_deduct,
            "spot_balances": spot_balances,
            "spot_tickers": spot_tickers,
            "futures_assets": futures_assets,
            "futures_positions": futures_positions,
            "futures_open_orders": futures_open_orders,
            "tiered_fee_rate": tiered_fee_rate,
            "stock_bundle": stock_bundle,
        }
        if invalid_wallet_fields:
            out["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _fetch_stock_bundle(
        self,
        spot_balances: Sequence[dict[str, Any]],
        *,
        previous: Optional[dict[str, Any]] = None,
        refresh_markets: bool = False,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Probe MEXC `Tokenized Stocks` conceptPlate, live fee rates & `/api/v3/myTrades` for non-crypto spot balances."""
        tokenized_catalog: dict[str, dict[str, Any]] = {}
        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        spot_stock_fee_rate: dict[str, str] = {}

        candidates = [
            str(b.get("asset") or "").strip().upper()
            for b in spot_balances
            if str(b.get("asset") or "").strip().upper() not in _KNOWN_CRYPTO_EXCLUSIONS
        ]
        previous = previous or {}
        tracked = set(previous.get("tracked_stock_assets") or ()) | set(previous.get("spot_stock_trades") or {})
        previous_catalog = {**(previous.get("tokenized_catalog") or {}), **(previous.get("flow_tokenized_catalog") or {})}
        tokenized_catalog.update({
            asset: row for asset, row in previous_catalog.items()
            if asset in tracked and isinstance(row, dict) and row.get("spot_pair") == asset + "USDT"
        })
        market_catalog = dict(previous.get("stock_market_catalog") or {})
        market_checked = int(previous.get("stock_market_checked_ms") or 0)
        now_ms = int(self._clock_ms())
        if refresh_markets and (not market_checked or now_ms - market_checked >= _DAY_MS):
            try:
                info = await self.spot_request("GET", "/api/v3/exchangeInfo", signed=False)
                all_symbols = info.get("symbols") if isinstance(info, dict) else None
                if isinstance(all_symbols, list):
                    for item in all_symbols:
                        listing = _stock_market(item) if isinstance(item, dict) else None
                        if listing:
                            asset, metadata = listing
                            market_catalog[asset] = metadata
                    market_checked = now_ms
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                if warnings is not None:
                    warnings.append(f"stock exchangeInfo: {exc}")
                market_checked = now_ms - _DAY_MS + 3600_000
        for asset in tracked.union(candidates):
            if asset in market_catalog:
                tokenized_catalog[asset] = market_catalog[asset]
        probe_coins = sorted(set(candidates))[:15]
        if "NVDAX" not in probe_coins:
            probe_coins = ["NVDAX", *probe_coins]

        for coin_u in probe_coins:
            try:
                ex_info = await self.spot_request(
                    "GET",
                    "/api/v3/exchangeInfo",
                    [("symbol", f"{coin_u}USDT")],
                    signed=False,
                )
                if isinstance(ex_info, Mapping):
                    for sym_item in ex_info.get("symbols") or []:
                        if not isinstance(sym_item, Mapping):
                            continue
                        listing = _stock_market(sym_item)
                        if listing and listing[0] == coin_u:
                            if not spot_stock_fee_rate and (
                                sym_item.get("makerCommission") is not None
                                or sym_item.get("takerCommission") is not None
                            ):
                                spot_stock_fee_rate = {
                                    "makerCommission": str(sym_item.get("makerCommission") or "0"),
                                    "takerCommission": str(sym_item.get("takerCommission") or "0"),
                                }
                            if coin_u in candidates or coin_u in tracked:
                                tokenized_catalog[coin_u] = listing[1]
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                logger.debug("MEXC exchangeInfo check skipped for %s: %s", coin_u, exc)

            if coin_u in candidates and classify_spot_stock_token(coin_u, exchange="MEXC", dynamic_catalog=tokenized_catalog):
                try:
                    my_tr = await self.spot_request(
                        "GET",
                        "/api/v3/myTrades",
                        [("symbol", f"{coin_u}USDT"), ("limit", 500)],
                        signed=True,
                    )
                    if isinstance(my_tr, list):
                        spot_stock_trades[coin_u] = [dict(r) for r in my_tr if isinstance(r, Mapping)]
                except Exception as exc:
                    if _is_fatal_mexc_error(exc):
                        raise
                    logger.debug("MEXC myTrades check skipped for %s: %s", coin_u, exc)
                    if warnings is not None:
                        warnings.append(f"stock_bundle.myTrades({coin_u}): {exc}")
                    if failed_fields is not None and "stock_bundle" not in failed_fields:
                        failed_fields.append("stock_bundle")

        monitored = {a for a in tracked.union(candidates)
                     if classify_spot_stock_token(a, exchange="MEXC", dynamic_catalog=tokenized_catalog)}
        discover = discovery_batch(set(VENUE_STOCK_LISTINGS["MEXC"]) | set(market_catalog) | set(tokenized_catalog), monitored,
                                   previous.get("stock_scan_after") or "")
        flow_trades = {}
        completed = dict(previous.get("stock_trade_checked_ms") or {})
        for asset in [*sorted(monitored), *discover]:
            pair = asset + "USDT"
            # MEXC supports one month of history and has no fill-ID cursor.
            # Bisect saturated time windows without dropping equal timestamps.
            start = max(0, now_ms - 30 * _DAY_MS + 1,
                        min(int(completed.get(pair) or 0), now_ms - _DAY_MS))
            pending = [(start, now_ms)]
            records = {}
            success = True
            while pending:
                left, right = pending.pop()
                try:
                    page = await self.spot_request(
                        "GET", "/api/v3/myTrades",
                        [("symbol", pair), ("startTime", left), ("endTime", right), ("limit", 1000)],
                    )
                except Exception as exc:
                    if _is_fatal_mexc_error(exc):
                        raise
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: {exc}")
                    success = False
                    break
                if not isinstance(page, list):
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: malformed page")
                    success = False
                    break
                rows = [r for r in page if isinstance(r, dict) and r.get("symbol") == pair and r.get("id") is not None]
                records.update((r["id"], r) for r in rows)
                if len(page) < 1000:
                    continue
                if left >= right or not all(str(r.get("time")).isdecimal() and left <= int(r["time"]) <= right for r in rows) or not rows:
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: cannot paginate saturated time range {left}..{right}")
                    success = False
                    break
                middle = (left + right) // 2
                pending.extend([(middle + 1, right), (left, middle)])
            flow_trades[asset] = list(records.values())
            if records:
                monitored.add(asset)
                if asset in market_catalog:
                    tokenized_catalog[asset] = market_catalog[asset]
            if success:
                completed[pair] = now_ms

        return {
            "tokenized_catalog": tokenized_catalog,
            "spot_stock_trades": spot_stock_trades,
            "spot_stock_fee_rate": spot_stock_fee_rate,
            "tracked_stock_assets": sorted(monitored),
            "stock_scan_after": discover[-1] if discover else "",
            "stock_trade_checked_ms": completed,
            "stock_market_catalog": market_catalog,
            "stock_market_checked_ms": market_checked,
            "spot_flow_trades": flow_trades,
        }

    async def fetch_contract_specs(self, symbols: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Fetch `/api/v1/contract/detail` specs (`contractSize`, `makerFeeRate`, `takerFeeRate`) for traded symbols."""
        out: dict[str, dict[str, Any]] = {}
        clean_syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        for sym in clean_syms:
            try:
                res = await self.futures_request(
                    "GET",
                    "/api/v1/contract/detail",
                    [("symbol", sym)],
                    signed=False,
                )
                if isinstance(res, Mapping) and isinstance(res.get("data"), Mapping):
                    out[sym] = dict(res["data"])
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                logger.warning("MEXC contract detail failed for %s: %s", sym, exc)
        return out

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
