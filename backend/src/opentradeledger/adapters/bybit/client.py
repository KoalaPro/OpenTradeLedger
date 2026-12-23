"""Strictly GET-only Bybit API v5 Unified Account signed client and actuarial per-leg trade normalizer.

Signature specification (Bybit v5 GET):
  payload = timestamp_ms + api_key + recv_window + sorted_query_string
  X-BAPI-SIGN = hex(HMAC-SHA256(payload, api_secret))
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from decimal import Decimal
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.earn import earn_totals
from opentradeledger.adapters.balance_validation import finite_amount, optional_amounts, wallet_rows
from opentradeledger.adapters.bybit.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.bybit.executions import (
    normalize_bybit_closed_trades as normalize_bybit_closed_trades,
)
from opentradeledger.adapters.bybit.records import bybit_rebate_receipts, valid_funding_balance
from opentradeledger.adapters.bybit.records import validate_snapshot_funding as validate_snapshot_funding
from opentradeledger.adapters.cycle_evidence import usd_fee
from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, norm_ms
from opentradeledger.security.readonly_guard import ReadOnlyGuardError, assert_readonly_request

SEVEN_DAYS_MS = 7 * 86_400 * 1000
TRADE_HISTORY_RETENTION_MS = 730 * 86_400_000
TRADE_HISTORY_CLOCK_MARGIN_MS = 15 * 60_000
THIRTY_DAYS_MS = 30 * 86_400 * 1000 - 1000
TRANSFER_HISTORY_WINDOWS = 13
BYBIT_ALLOWED_GET_PATHS: tuple[str, ...] = (
    "/v5/earn/position",
    "/v5/asset/total-members-assets",
    "/v5/asset/asset-overview",
    "/v5/asset/transfer/query-universal-transfer-list",
    "/v5/market/time",
    "/v5/market/kline",
    "/v5/market/tickers",
    "/v5/market/instruments-info",
    "/v5/user/query-api",
    "/v5/account/wallet-balance",
    "/v5/account/fee-rate",
    "/v5/account/transaction-log",
    "/v5/position/list",
    "/v5/position/closed-pnl",
    "/v5/execution/list",
    "/v5/order/history",
    "/v5/order/realtime",
    "/v5/asset/transfer/query-account-coins-balance",
    "/v5/asset/transfer/query-inter-transfer-list",
    "/v5/asset/deposit/query-record",
    "/v5/asset/deposit/query-internal-record",
    "/v5/asset/withdraw/query-record",
)


class BybitApiError(RuntimeError):
    """Raised when Bybit v5 returns retCode != 0 or an HTTP error."""

    def __init__(self, message: str, *, status_code: int = 0, ret_code: Any = None) -> None:
        self.status_code = status_code
        self.ret_code = ret_code
        super().__init__(message)


def _is_fatal_bybit_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, BybitApiError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        if str(exc.ret_code or "").strip() in {"10006", "10016", "10018", "-1003", "429"}:
            return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 5",
            "http 429",
            "retcode=10006",
            "retcode=10016",
            "retcode=10018",
            "rate limit",
            "too many visits",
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


def _is_bybit_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, BybitApiError):
        if exc.status_code in {401, 403}:
            return True
        if str(exc.ret_code or "").strip() in {"10003", "10004", "10005", "10010", "33004"}:
            return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 401",
            "http 403",
            "retcode=10003",
            "retcode=10004",
            "retcode=10005",
            "retcode=10010",
            "retcode=33004",
            "invalid api",
            "error sign",
            "permission denied",
            "unmatched ip",
            "api key expired",
        )
    )


def _is_bybit_account_type_unsupported(exc: BaseException) -> bool:
    if isinstance(exc, BybitApiError) and str(exc.ret_code or "").strip() in {"10001", "100028", "110066"}:
        return True
    low = str(exc).lower()
    return any(tok in low for tok in ("accounttype", "account type", "unified", "retcode=10001", "retcode=100028"))


def sign_bybit_get(
    timestamp_ms: str,
    api_key: str,
    recv_window: str,
    query_string: str,
    api_secret: str,
) -> str:
    payload = f"{timestamp_ms}{api_key}{recv_window}{query_string}"
    return hmac.new(api_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


class BybitReadOnlyClient:
    """Strictly GET-only signed REST client for Bybit v5 UTA with cursor + 7-day rolling window pagination."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        base_url: str = "https://api.bybit.com",
        recv_window: str = "5000",
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_ms: Optional[Callable[[], int]] = None,
        page_limit: int = 100,
        max_pages: int = 10,
        max_windows: Optional[int] = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.recv_window = str(recv_window)
        self._client = client
        self._owns_client = client is None
        self._timeout = timeout_sec
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.page_limit = max(1, min(100, int(page_limit)))
        self.max_pages = max(1, int(max_pages))
        self.max_windows = 52 if max_windows is None else max(1, int(max_windows))
        self.trade_history_windows = 105 if max_windows is None else self.max_windows

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def build_headers(self, query_string: str, timestamp_ms: Optional[str] = None) -> dict[str, str]:
        ts = timestamp_ms or str(self._clock_ms())
        return {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": ts,
            "X-BAPI-RECV-WINDOW": self.recv_window,
            "X-BAPI-SIGN": sign_bybit_get(ts, self.api_key, self.recv_window, query_string, self.api_secret),
        }

    async def request_readonly(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        assert_readonly_request(method, path, BYBIT_ALLOWED_GET_PATHS)
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
        query_string = urlencode(sorted(clean_params.items())) if clean_params else ""
        headers = {} if path == "/v5/market/kline" else self.build_headers(query_string)
        url = f"{self.base_url}{path}" + (f"?{query_string}" if query_string else "")

        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        resp = await self._client.get(url, headers=headers)

        if resp.status_code >= 400:
            raise BybitApiError(
                f"Bybit GET {path} HTTP {resp.status_code}: {resp.text[:240]}",
                status_code=resp.status_code,
            )
        payload = resp.json()
        if not isinstance(payload, dict):
            raise BybitApiError(
                f"Malformed Bybit payload on {path}",
                status_code=resp.status_code,
            )
        if int(payload.get("retCode", -1)) != 0:
            raise BybitApiError(
                f"Bybit GET {path} retCode={payload.get('retCode')}: {payload.get('retMsg', '')}",
                status_code=resp.status_code,
                ret_code=payload.get("retCode"),
            )
        if "result" not in payload or not isinstance(payload["result"], dict):
            raise BybitApiError(
                f"Malformed Bybit payload on {path}",
                status_code=resp.status_code,
            )
        return payload["result"]

    async def _paginate_cursor(
        self,
        path: str,
        base_params: dict[str, Any],
        *,
        list_key: str = "list",
        positions: bool = False,
        history_rows: dict[str, dict[str, Any]] | None = None,
        id_fn: Callable[[dict[str, Any]], str],
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        eff_limit = limit or self.page_limit
        collected: dict[str, dict[str, Any]] = {}
        cursor = ""
        seen_cursors: set[str] = set()

        exhaust_cursor = positions or history_rows is not None
        while exhaust_cursor or len(seen_cursors) < self.max_pages:
            params = {**base_params, "limit": eff_limit}
            if cursor:
                params["cursor"] = cursor
            res = await self.request_readonly("GET", path, params)
            batch = res.get(list_key)
            next_cursor = str(res.get("nextPageCursor") or "").strip()
            if exhaust_cursor and (not isinstance(batch, list) or (next_cursor and not batch)):
                raise BybitApiError(f"{path}: incomplete page for cursor")
            if not isinstance(batch, list) or not batch:
                break

            new_count = 0
            for row in batch:
                if positions and (not isinstance(row, dict) or not row.get("symbol")):
                    raise BybitApiError(f"{path}: invalid position row")
                if history_rows is not None and not isinstance(row, dict):
                    raise BybitApiError(f"{path}: invalid history row")
                if list_key == "rows" and (not row.get("coin") or not finite_amount(row.get("amount"))):
                    raise BybitApiError(f"{path}: invalid transfer row")
                if isinstance(row, dict):
                    rid = id_fn(row)
                    if rid not in collected:
                        collected[rid] = row
                        if history_rows is not None:
                            history_rows[rid] = row
                        new_count += 1

            if not next_cursor:
                break
            if next_cursor in seen_cursors or (new_count == 0 and not exhaust_cursor):
                if exhaust_cursor:
                    raise BybitApiError(f"{path}: cursor did not advance")
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return list(collected.values())

    async def _paginate_7d_windows(
        self,
        path: str,
        base_params: dict[str, Any],
        *,
        id_fn: Callable[[dict[str, Any]], str],
        received: dict[str, dict[str, Any]] | None = None,
        since_ms: int = 0,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Exhaust each week, including empty periods and the oldest partial week."""
        history = received if received is not None else {}
        end = self._clock_ms()
        # Keep a recent overlap if local and exchange clocks disagree.
        if since_ms > end:
            since_ms = end - SEVEN_DAYS_MS + 1
        for _ in range(self.trade_history_windows):
            # Retention is checked when each request arrives, including time spent paging.
            floor = max(since_ms, self._clock_ms() - TRADE_HISTORY_RETENTION_MS + TRADE_HISTORY_CLOCK_MARGIN_MS)
            if end < floor:
                break
            start = max(floor, end - SEVEN_DAYS_MS + 1)
            await self._paginate_cursor(
                path, {**base_params, "startTime": start, "endTime": end},
                id_fn=id_fn, limit=limit, history_rows=history,
            )
            end = start - 1
        return list(history.values())

    async def _paginate_30d_windows(
        self,
        path: str,
        base_params: dict[str, Any],
        *,
        id_fn: Callable[[dict[str, Any]], str],
        limit: int = 50,
        since_ms: int = 0,
        received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Archive each verified cashflow page, including pages before an upstream error."""
        history = received if received is not None else {}
        page_limit = min(50, max(1, limit))
        await self._paginate_cursor(path, base_params, list_key="rows", id_fn=id_fn,
                                    history_rows=history, limit=page_limit)
        now_ms = self._clock_ms()
        end = now_ms - THIRTY_DAYS_MS + 60_000
        floor = max(0, since_ms)
        for _ in range(1, min(TRANSFER_HISTORY_WINDOWS, self.max_windows)):
            if end < floor:
                break
            start = max(floor, end - THIRTY_DAYS_MS)
            before_count = len(history)
            rows = await self._paginate_cursor(
                path, {**base_params, "startTime": start, "endTime": end}, list_key="rows",
                id_fn=id_fn, history_rows=history, limit=page_limit,
            )
            # The API filters some dates at second precision. A boundary repeat is valid,
            # but repeated records outside the requested window cannot establish coverage.
            if rows and len(history) == before_count and all(
                not start - 999 <= norm_ms(row.get("successAt") or row.get("createdTime") or row.get("createTime")) <= end + 999
                for row in rows
            ):
                raise BybitApiError(f"{path}: repeated transfers outside requested window")
            end = start - 1
        return list(history.values())

    async def get_api_key_info(self) -> dict[str, Any]:
        return await self.request_readonly("GET", "/v5/user/query-api")

    async def get_wallet_balance(self, account_type: str = "UNIFIED") -> dict[str, Any]:
        try:
            res = await self.request_readonly("GET", "/v5/account/wallet-balance", {"accountType": account_type})
        except BybitApiError as exc:
            if "Malformed Bybit payload" in str(exc):
                raise BybitApiError("Malformed Bybit wallet-balance payload", status_code=exc.status_code) from exc
            raise
        if not isinstance(res, dict) or not isinstance(res.get("list"), list):
            raise BybitApiError("Malformed Bybit wallet-balance payload")
        for account in res["list"]:
            if not isinstance(account, dict) or not optional_amounts(account, "totalAvailableBalance"):
                raise BybitApiError("Malformed Bybit wallet-balance payload")
            coins = account.get("coin")
            if "coin" in account and not wallet_rows(
                coins, names=("coin",), amounts=("walletBalance",), optional=("usdValue",),
            ):
                raise BybitApiError("Malformed Bybit wallet-balance payload")
            # Isolated margin may omit the account-wide value with an explicit empty
            # string. An unfiltered response with complete coin USD values is sufficient.
            if account.get("totalEquity") == "" and isinstance(coins, list) and all(
                finite_amount(coin.get("usdValue")) for coin in coins
            ):
                account["totalEquity"] = str(sum((Decimal(str(coin["usdValue"])) for coin in coins), Decimal(0)))
            if not finite_amount(account.get("totalEquity")):
                raise BybitApiError("Malformed Bybit wallet-balance payload")
        return res

    async def get_funding_balance(self) -> dict[str, Any]:
        try:
            res = await self.request_readonly(
                "GET", "/v5/asset/transfer/query-account-coins-balance", {"accountType": "FUND"}
            )
        except BybitApiError as exc:
            if "Malformed Bybit payload" in str(exc):
                raise BybitApiError("Malformed Bybit funding balance payload", status_code=exc.status_code, ret_code="INVALID_WALLET") from exc
            raise
        except ValueError as exc:
            raise BybitApiError("Malformed Bybit funding balance payload", ret_code="INVALID_WALLET") from exc
        if not valid_funding_balance(res):
            raise BybitApiError("Malformed Bybit funding balance payload", ret_code="INVALID_WALLET")
        return res

    async def get_positions(self, category: str = "linear", settle_coin: str = "USDT") -> list[dict[str, Any]]:
        return await self._paginate_cursor(
            "/v5/position/list", {"category": category, "settleCoin": settle_coin},
            id_fn=lambda r: f"{r['symbol']}_{r.get('positionIdx', r.get('side'))}",
            positions=True,
        )

    async def get_closed_pnl(
        self, category: str = "linear", limit: Optional[int] = None, since_ms: int = 0,
        *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_7d_windows(
            "/v5/position/closed-pnl",
            {"category": category},
            id_fn=lambda r: f"{r.get('orderId')}_{r.get('updatedTime')}_{r.get('symbol')}",
            received=received,
            since_ms=since_ms,
            limit=limit,
        )

    async def get_executions(
        self, category: str = "linear", limit: Optional[int] = None, since_ms: int = 0,
        *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_7d_windows(
            "/v5/execution/list",
            {"category": category},
            id_fn=lambda r: str(r.get("execId") or f"{r.get('orderId')}_{r.get('execTime')}"),
            received=received,
            since_ms=since_ms,
            limit=limit,
        )

    async def get_fee_rate(self, category: str = "linear") -> list[dict[str, Any]]:
        res = await self.request_readonly("GET", "/v5/account/fee-rate", {"category": category})
        return res.get("list") or []

    async def get_transaction_log(
        self, account_type: str = "UNIFIED", limit: int = 50, since_ms: int = 0,
        *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_7d_windows(
            "/v5/account/transaction-log",
            {"accountType": account_type},
            id_fn=lambda r: str(r.get("id") or f"{r.get('transactionTime')}_{r.get('type')}_{r.get('symbol')}_{r.get('cashFlow')}"),
            received=received,
            since_ms=since_ms,
            limit=min(50, limit),
        )

    async def get_deposits(
        self, limit: int = 50, since_ms: int = 0, *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_30d_windows(
            "/v5/asset/deposit/query-record",
            {},
            id_fn=lambda r: str(r.get("id") or r.get("txID") or f"{r.get('successAt')}_{r.get('amount')}"),
            limit=min(50, limit),
            since_ms=since_ms, received=received,
        )

    async def get_internal_deposits(
        self, limit: int = 50, since_ms: int = 0, *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_30d_windows(
            "/v5/asset/deposit/query-internal-record",
            {},
            id_fn=lambda r: str(r.get("id") or f"{r.get('createdTime')}_{r.get('amount')}"),
            limit=min(50, limit),
            since_ms=since_ms, received=received,
        )

    async def get_withdrawals(
        self, limit: int = 50, since_ms: int = 0, *, received: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_30d_windows(
            "/v5/asset/withdraw/query-record",
            {"withdrawType": 2},
            id_fn=lambda r: str(r.get("withdrawId") or r.get("txID") or f"{r.get('createTime')}_{r.get('amount')}"),
            limit=min(50, limit),
            since_ms=since_ms, received=received,
        )

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        symbol = f"{asset}USDT"
        result = await self.request_readonly("GET", "/v5/market/kline", {
            "category": "spot", "symbol": symbol, "interval": "1", "start": open_ms,
            "end": open_ms + 59_999, "limit": 1,
        })
        if result.get("symbol") != symbol or result.get("category") != "spot":
            return None
        for row in result.get("list") or []:
            if isinstance(row, list) and len(row) >= 5 and str(row[0]) == str(open_ms):
                return str(row[4])
        return None

    async def iter_stock_fills(self, since_ms: int):
        end = self._clock_ms()
        for _ in range(self.trade_history_windows):
            floor = max(since_ms, self._clock_ms() - TRADE_HISTORY_RETENTION_MS + TRADE_HISTORY_CLOCK_MARGIN_MS)
            if end < floor:
                return
            start = max(floor, end - SEVEN_DAYS_MS + 1)
            params = {"category": "spot", "execType": "Trade", "startTime": start, "endTime": end,
                      "limit": self.page_limit}
            seen = set()
            while True:
                res = await self.request_readonly("GET", "/v5/execution/list", params)
                if res.get("category", "spot") != "spot":
                    raise BybitApiError("Unexpected execution category for spot history")
                for row in checked_rows(res.get("list")):
                    pair = stock_pair("BYBIT", row.get("symbol"), joined=True)
                    if not pair or row.get("execType") != "Trade" or str(row.get("isLeverage") or "0") == "1":
                        continue
                    yield {
                        "symbol": pair[0], "quote_asset": pair[1], "trade_id": row.get("execId"),
                        "time_ms": row.get("execTime"), "side": row.get("side"), "qty": row.get("execQty"),
                        "price": row.get("execPrice"), "quote_amount": row.get("execValue"),
                        "fee": row.get("execFee"), "fee_asset": row.get("feeCurrency"),
                    }
                if not res.get("nextPageCursor"):
                    break
                params["cursor"] = next_cursor(res["nextPageCursor"], seen)
            end = start - 1

    async def get_spot_tickers(self) -> dict[str, float]:
        res = await self.request_readonly("GET", "/v5/market/tickers", {"category": "spot"})
        prices: dict[str, float] = {}
        for row in res.get("list") or []:
            sym = str(row.get("symbol") or "").upper()
            for quote in ("USDT", "USDC"):
                if sym.endswith(quote) and len(sym) > len(quote):
                    base = sym[: -len(quote)]
                    try:
                        px = float(row.get("lastPrice") or 0.0)
                        if px > 0:
                            prices[base] = px
                    except (TypeError, ValueError):
                        pass
                    break
        return prices

    async def get_earn_balances(self) -> dict[str, str]:
        data = await self.request_readonly("GET", "/v5/earn/position", {"category": "FlexibleSaving"})
        return earn_totals(data.get("list", []), "coin", "amount", identity="productId")

    async def fetch_full_snapshot(
        self, *, since_ms: int = 0, backfill_fields: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Collects read-only Unified/Contract account snapshot with multi-page history and graceful degradation."""
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        try:
            wallet = await self.get_wallet_balance("UNIFIED")
        except Exception as unified_exc:
            if _is_fatal_bybit_error(unified_exc) or _is_bybit_auth_error(unified_exc):
                raise
            if not _is_bybit_account_type_unsupported(unified_exc):
                raise
            try:
                wallet = await self.get_wallet_balance("CONTRACT")
                warnings.append(f"wallet_unified_fallback: {unified_exc}")
            except Exception as contract_exc:
                if _is_fatal_bybit_error(contract_exc):
                    raise contract_exc
                raise unified_exc

        async def _opt(name: str, coro: Any, default: Any) -> Any:
            try:
                return await coro
            except Exception as exc:
                if _is_fatal_bybit_error(exc):
                    raise
                if isinstance(exc, BybitApiError) and exc.ret_code == "INVALID_WALLET":
                    invalid_wallet_fields.append(name)
                stale = " (cached positions, if available, are stale)" if name.startswith("positions_") else ""
                warnings.append(f"{name}: {exc}{stale}")
                failed_fields.append(name)
                return default

        funding = await _opt("funding", self.get_funding_balance(), {})
        positions = []
        for coin in ("USDT", "USDC"):
            rows = await _opt(f"positions_{coin.lower()}", self.get_positions("linear", coin), [])
            positions.extend({**row, "settleCoin": coin} for row in rows)

        async def history(name: str, fetch: Callable[..., Any]) -> list[dict[str, Any]]:
            received: dict[str, dict[str, Any]] = {}
            start = 0 if name in backfill_fields else since_ms
            rows = await _opt(name, fetch(since_ms=start, received=received), None)
            return list(received.values()) if rows is None else rows

        closed_pnl = await history("closed_pnl", self.get_closed_pnl)
        executions = await history("executions", self.get_executions)
        fee_rates = await _opt("fee_rates", self.get_fee_rate("linear"), [])
        tx_logs = await history("tx_logs", self.get_transaction_log)
        deposits = await history("deposits", self.get_deposits)
        internal_deposits = await history("internal_deposits", self.get_internal_deposits)
        withdrawals = await history("withdrawals", self.get_withdrawals)
        earn = await _opt("earn_positions", self.get_earn_balances(), {})
        tickers = await _opt("tickers", self.get_spot_tickers(), {})

        gross_fee_sum = sum(
            abs(float(r.get("openFee") or 0.0)) + abs(float(r.get("closeFee") or 0.0))
            for r in closed_pnl
        )
        if gross_fee_sum <= 0:
            gross_fee_sum = sum(max(0, usd_fee(e.get("execFee"), e.get("feeCurrency") or "USDT") or 0) for e in executions)
        rebate_sum = sum(float(c.amount) for c in bybit_rebate_receipts(tx_logs)
                         if c.symbol and c.currency in USD_CASH_ASSETS)
        observed_rebate_ratio = (
            min(0.95, rebate_sum / gross_fee_sum) if gross_fee_sum > 0 and rebate_sum > 0 else 0.0
        )

        out_snap: dict[str, Any] = {
            "venue_id": "bybit",
            "wallet": wallet,
            "earn_balances": earn,
            "funding": funding,
            "positions": positions,
            "closed_pnl": closed_pnl,
            "executions": executions,
            "fee_rates": fee_rates,
            "tx_logs": tx_logs,
            "deposits": deposits,
            "internal_deposits": internal_deposits,
            "withdrawals": withdrawals,
            "tickers": tickers,
            "observed_rebate_ratio": round(observed_rebate_ratio, 6),
            "warnings": warnings,
        }
        if self.max_windows < TRANSFER_HISTORY_WINDOWS:
            out_snap["_transfer_window_limited"] = True
        if invalid_wallet_fields:
            out_snap["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out_snap["_failed_fields"] = failed_fields
        return out_snap

    async def fetch_perp_catalog(self) -> dict[str, str]:
        """Fetch public linear instruments and extract `symbolType` (`stock`/`commodity`) tags."""
        from opentradeledger.core.perp_catalog import parse_bybit_perp_catalog

        rows: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(5):
            params: dict[str, Any] = {"category": "linear", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            try:
                data = await self.request_readonly("GET", "/v5/market/instruments-info", params, signed=False)
            except Exception:
                break
            batch = (data.get("list") or []) if isinstance(data, dict) else []
            rows.extend(r for r in batch if isinstance(r, dict))
            cursor = str((data.get("nextPageCursor") or "") if isinstance(data, dict) else "").strip()
            if not cursor or not batch:
                break
        return parse_bybit_perp_catalog(rows)
