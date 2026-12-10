"""Strictly GET-only Bybit API v5 Unified Account signed client and actuarial per-leg trade normalizer.

Signature specification (Bybit v5 GET):
  payload = timestamp_ms + api_key + recv_window + sorted_query_string
  X-BAPI-SIGN = hex(HMAC-SHA256(payload, api_secret))
"""

from __future__ import annotations

from decimal import Decimal

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, project_live_reduction, usd_fee
from opentradeledger.core.position_rebate_receipts import RebateWindow, cash_receipt, match_receipts, rebate_state, unique_cash
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, norm_ms, normalize_internal_record_to_public_trade, sum_fees

from opentradeledger.adapters.balance_validation import InvalidWalletSnapshot, finite_amount, optional_amounts, wallet_rows
from opentradeledger.security.readonly_guard import ReadOnlyGuardError, assert_readonly_request

TZ_UTC8 = timezone(timedelta(hours=8))
SEVEN_DAYS_MS = 7 * 86_400 * 1000
TRADE_HISTORY_RETENTION_MS = 730 * 86_400_000
TRADE_HISTORY_CLOCK_MARGIN_MS = 15 * 60_000
THIRTY_DAYS_MS = 30 * 86_400 * 1000 - 1000
TRANSFER_HISTORY_WINDOWS = 13

BYBIT_ALLOWED_GET_PATHS: tuple[str, ...] = (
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


def valid_funding_balance(res: Any) -> bool:
    return isinstance(res, dict) and wallet_rows(
        res.get("balance"), names=("coin",), amounts=("walletBalance",), optional=("usdValue",),
    )


def validate_snapshot_funding(snapshot: dict[str, Any]) -> None:
    funding = snapshot.get("funding", {})
    if funding != {} and not valid_funding_balance(funding):
        raise InvalidWalletSnapshot("Invalid funding balance in saved Bybit snapshot")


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


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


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


def _is_bybit_rebate_log(tx: dict[str, Any]) -> bool:
    t = str(tx.get("type") or "").strip().upper()
    return t in {"REBATE", "COMMISSION", "CASHBACK", "FEE_REFUND", "AFFILIATE"} or "REBATE" in t


def bybit_rebate_receipts(tx_logs):
    rows = []
    for tx in tx_logs:
        if not _is_bybit_rebate_log(tx):
            continue
        symbol = str(tx.get("symbol") or "").upper()
        currency = tx.get("currency") or next((c for c in ("USDT", "USDC") if symbol.endswith(c)), "")
        # Affiliate commissions and other wallet-level credits can belong to
        # another trader. Only explicit fee refunds on linear products compete.
        fee_credit = str(tx.get("type") or "").upper() in {"FEE_REFUND", "FEE_REBATE", "REBATE"}
        if not fee_credit or str(tx.get("category") or "linear").lower() != "linear":
            symbol = ""
        value = tx.get("change") if tx.get("change") not in (None, "") else tx.get("cashFlow")
        rows.append(cash_receipt(tx.get("id"), symbol, tx.get("orderId"), currency, value, tx.get("transactionTime")))
    return unique_cash(rows)


def _normalize_bybit_symbol(raw: str) -> str:
    s = (raw or "").strip().upper()
    if "_" in s:
        return s
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}_{quote}"
    return s


def _exec_sizes(ex: dict[str, Any], is_close_order: bool) -> tuple[Decimal, Decimal]:
    qty = abs(Decimal(str(ex.get("execQty") or ex.get("qty") or 0)))
    value = ex.get("closedSize")
    if value in (None, ""):
        return qty, qty if is_close_order else Decimal(0)
    return qty, abs(Decimal(str(value)))


def _fee_share(fee: float | None, part: Decimal, whole: Decimal) -> float | None:
    if fee is None or whole <= 0 or part > whole:
        return None
    return float(Decimal(str(fee)) * part / whole)


def normalize_bybit_closed_trades(
    closed_pnl_rows: list[dict[str, Any]],
    executions: list[dict[str, Any]],
    *,
    tx_logs: Optional[list[dict[str, Any]]] = None,
    rebate_ratio: float = 0.0,
    positions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Builds normalized closed trades with per-leg fees, SETTLEMENT funding, REBATE logs, and MNT discounts."""
    exit_fills: dict[tuple[str, str], list[tuple[dict[str, Any], float | None]]] = {}
    closed_orders = {
        (str(r.get("symbol") or "").upper(), str(r["orderId"])): str(r.get("side") or "Sell").lower()
        for r in closed_pnl_rows if r.get("orderId")
    }
    open_pool_by_bucket: dict[tuple[str, str], list[dict[str, Any]]] = {}
    active: dict[tuple[str, str], dict[str, Any]] = {}
    cycle_by_exit: dict[tuple[str, str], dict[str, Any] | None] = {}
    reported_qty: dict[tuple[str, str], Decimal] = {}
    unique_execs = []
    seen_exec_ids = set()
    for ex in executions:
        exec_id = ex.get("execId")
        if exec_id not in (None, ""):
            key = (str(ex.get("symbol") or "").upper(), str(exec_id))
            if key in seen_exec_ids:
                continue
            seen_exec_ids.add(key)
        unique_execs.append(ex)
        key = (str(ex.get("symbol") or "").upper(), str(ex.get("orderId") or ""))
        if closed_orders.get(key) == str(ex.get("side") or "").lower() and ex.get("execType") not in {"Funding", "Settle"}:
            _, closed = _exec_sizes(ex, True)
            reported_qty[key] = reported_qty.get(key, Decimal(0)) + closed
    boundaries = []
    for row in closed_pnl_rows:
        key = (str(row.get("symbol") or "").upper(), str(row.get("orderId") or ""))
        gap = abs(Decimal(str(row.get("closedSize") or row.get("qty") or 0))) - reported_qty.get(key, 0)
        if gap > 0:
            boundaries.append({
                "symbol": key[0], "orderId": key[1], "side": row.get("side"),
                "execTime": row.get("updatedTime") or row.get("createdTime"),
                "closedSize": gap, "execQty": gap, "_missing_fill": True,
                "statement_exit_price": row.get("avgExitPrice"),
            })
    sorted_execs = sorted(
        [*unique_execs, *boundaries],
        key=lambda x: (int(x.get("execTime") or 0), bool(x.get("_missing_fill")), str(x.get("execId") or "")),
    )
    for idx, ex in enumerate(sorted_execs):
        oid = str(ex.get("orderId") or "")
        sym = str(ex.get("symbol") or "").upper()
        order_key = (sym, oid)
        side_token = str(ex.get("side") or "").lower()
        if not sym or side_token not in {"buy", "sell"} or ex.get("execType") in {"Funding", "Settle"}:
            continue
        entry_side = "LONG" if side_token == "buy" else "SHORT"
        close_side = "SHORT" if entry_side == "LONG" else "LONG"
        is_close_order = closed_orders.get(order_key) == side_token
        qty, closed = _exec_sizes(ex, is_close_order)
        ts = int(ex.get("execTime") or 0)
        px = ex.get("execPrice")
        fee = usd_fee(ex.get("execFee"), ex.get("feeCurrency") or "USDT")
        role = ("maker" if ex["isMaker"] else "taker") if "isMaker" in ex else ""
        close_fee = _fee_share(fee, closed, qty)
        if is_close_order and not ex.get("_missing_fill") and (closed > 0 or not qty):
            exit_fills.setdefault(order_key, []).append((ex, close_fee))
        if closed > 0:
            bucket = (sym, close_side)
            cycle = active.get(bucket)
            if cycle and qty > 0 and closed <= min(qty, cycle["remaining"]):
                fill = event_fill(ts, closed, px, False, close_fee, oid, role=role, gross=ex.get("execPnl"))
                if ex.get("_missing_fill"):
                    fill["statement_exit_price"] = ex["statement_exit_price"]
                cycle["fills"].append(fill)
                if order_key not in cycle_by_exit or cycle_by_exit[order_key] is cycle:
                    cycle_by_exit[order_key] = cycle
                else:
                    cycle_by_exit[order_key] = None
                cycle["remaining"] -= closed
            if cycle and (cycle["remaining"] <= 0 or closed > qty):
                active.pop(bucket, None)
            elif cycle and cycle_by_exit.get(order_key) is not cycle:
                active.pop(bucket, None)
        if qty > closed or (qty == 0 and closed == 0 and order_key not in closed_orders):
            bucket = (sym, entry_side)
            opened = qty - closed
            slot = {
                "ex": ex, "orig_qty": qty, "available": opened,
                "ts": ts, "anchor": oid or str(ex.get("execId") or f"open_{idx}"),
            }
            open_pool_by_bucket.setdefault(bucket, []).append(slot)
            if opened > 0:
                cycle = active.setdefault(bucket, {
                    "anchor": f"cycle_{idx}", "slots": [], "fills": [], "remaining": Decimal(0),
                })
                cycle["slots"].append(slot)
                cycle["fills"].append(event_fill(ts, opened, px, True,
                                                _fee_share(fee, opened, qty), oid, role=role))
                cycle["remaining"] += opened

    funding_by_sym: dict[str, list[dict[str, Any]]] = {}
    consumed_fund_ids: set[str] = set()

    for idx, tx in enumerate(tx_logs or []):
        tx_id = str(tx.get("id") or f"tx_{idx}")
        sym = str(tx.get("symbol") or "").upper()
        tx_type = str(tx.get("type") or "").strip().upper()
        if tx_type == "SETTLEMENT" and sym:
            f_val = float(tx.get("funding") if tx.get("funding") not in (None, "") else (tx.get("cashFlow") or 0.0))
            funding_by_sym.setdefault(sym, []).append({**tx, "_id": tx_id, "_val": f_val})

    sorted_rows = sorted(
        closed_pnl_rows,
        key=lambda r: (int(r.get("updatedTime") or 0), int(r.get("createdTime") or 0)),
    )

    row_drafts: list[dict[str, Any]] = []
    for row in sorted_rows:
        raw_sym = str(row.get("symbol") or "").upper()
        if not raw_sym:
            continue
        order_id = str(row.get("orderId") or "")
        close_side = str(row.get("side") or "Sell").lower()
        side = "LONG" if close_side == "sell" else "SHORT"
        expected_qty = abs(Decimal(str(row.get("closedSize") or row.get("qty") or 0)))
        qty = float(expected_qty)
        entry_px = float(row.get("avgEntryPrice") or 0.0)
        exit_px = float(row.get("avgExitPrice") or 0.0)
        entry_notional = float(row.get("cumEntryValue") or (entry_px * qty))
        exit_notional = float(row.get("cumExitValue") or (exit_px * qty))
        open_ms = int(row.get("createdTime") or 0)
        close_ms = int(row.get("updatedTime") or open_ms)

        order_key = (raw_sym, order_id)
        priced_exits = exit_fills.get(order_key, [])
        exit_execs = [ex for ex, _ in priced_exits]
        cycle = cycle_by_exit.get(order_key)
        entry_pool = cycle["slots"] if cycle else open_pool_by_bucket.get((raw_sym, side), [])
        entry_execs = []
        entry_fees = []
        rem_need = expected_qty
        cycle_anchor = cycle["anchor"] if cycle else ""
        for slot in entry_pool:
            if slot["ts"] > close_ms or slot["available"] is None:
                continue
            available = slot["available"]
            take = min(rem_need, available)
            ex = slot["ex"]
            fee = usd_fee(ex.get("execFee"), ex.get("feeCurrency") or "USDT")
            entry_fees.append(_fee_share(fee, take, slot["orig_qty"]))
            # Consume a size-less legacy row once for its maker and fee currency metadata.
            slot["available"] = available - take if available > take else None
            rem_need -= take
            entry_execs.append(ex)
            if not cycle_anchor:
                cycle_anchor = str(slot["anchor"])
            if not rem_need:
                break

        if entry_execs:
            earliest_en_ts = min(int(ex.get("execTime") or open_ms) for ex in entry_execs)
            if earliest_en_ts > 0 and (open_ms <= 0 or earliest_en_ts < open_ms):
                open_ms = earliest_en_ts

        exit_fees = [fee for _, fee in priced_exits]
        entry_known = expected_qty > 0 and rem_need == 0 and all(fee is not None for fee in entry_fees)
        exit_known = (expected_qty > 0 and reported_qty.get(order_key) == expected_qty
                      and all(fee is not None for fee in exit_fees))
        entry_gross_fee = sum_fees(fee for fee in entry_fees if fee is not None)
        exit_gross_fee = sum_fees(fee for fee in exit_fees if fee is not None)
        if row.get("openFee") not in (None, ""):
            entry_gross_fee = float(row["openFee"])
            entry_known = True
        if row.get("closeFee") not in (None, ""):
            exit_gross_fee = float(row["closeFee"])
            exit_known = True

        row_drafts.append(
            {
                "raw_sym": raw_sym,
                "order_id": order_id,
                "side": side,
                "qty": qty,
                "expected_qty": expected_qty,
                "row_qty": abs(float(row.get("qty") or 0.0)),
                "entry_px": entry_px,
                "exit_px": exit_px,
                "entry_notional": entry_notional,
                "exit_notional": exit_notional,
                "open_ms": open_ms,
                "close_ms": close_ms,
                "entry_execs": entry_execs,
                "exit_execs": exit_execs,
                "has_open_fee": row.get("openFee") not in (None, ""),
                "entry_known": entry_known,
                "exit_known": exit_known,
                "entry_gross_fee": entry_gross_fee,
                "exit_gross_fee": exit_gross_fee,
                "closed_pnl": float(row["closedPnl"]) if row.get("closedPnl") not in (None, "") else None,
                "cycle_anchor": cycle_anchor,
                "cycle": cycle,
            }
        )

    grouped_drafts: list[list[dict[str, Any]]] = []
    anchor_map: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for dr in row_drafts:
        anc = dr["cycle_anchor"]
        if anc:
            gk = (dr["raw_sym"], dr["side"], anc)
            if gk not in anchor_map:
                grp_list: list[dict[str, Any]] = []
                anchor_map[gk] = grp_list
                grouped_drafts.append(grp_list)
            anchor_map[gk].append(dr)
        else:
            grouped_drafts.append([dr])

    windows = []
    for grp in grouped_drafts:
        entries = {str(e["orderId"]) for d in grp for e in d["entry_execs"] if e.get("orderId")}
        exits = {d["order_id"] for d in grp if d["order_id"]}
        windows.append(RebateWindow(grp[0]["raw_sym"], min(d["open_ms"] for d in grp),
                                    max(d["close_ms"] for d in grp), entries, exits))
    receipts = match_receipts(windows, bybit_rebate_receipts(tx_logs or []))
    records: list[dict[str, Any]] = []
    for index, grp in enumerate(grouped_drafts):
        last_dr = grp[-1]
        raw_sym = last_dr["raw_sym"]
        side = last_dr["side"]
        qty = sum(d["qty"] for d in grp)
        entry_notional = sum(d["entry_notional"] for d in grp)
        exit_notional = sum(d["exit_notional"] for d in grp)
        entry_px = (entry_notional / qty) if qty > 0 else last_dr["entry_px"]
        exit_px = (exit_notional / qty) if qty > 0 else last_dr["exit_px"]
        open_ms = min(d["open_ms"] for d in grp)
        close_ms = max(d["close_ms"] for d in grp)
        entry_execs = [e for d in grp for e in d["entry_execs"]]
        exit_execs = [e for d in grp for e in d["exit_execs"]]
        cycle = last_dr["cycle"]
        cycle_fills = cycle["fills"] if cycle else []
        matched_exit_qty = sum(f["qty"] for f in cycle_fills if not f["is_entry"])
        events = []
        expected_qty = sum(d["expected_qty"] for d in grp)
        if matched_exit_qty > expected_qty:
            cycle_fills = [f for f in cycle_fills if f["time_ms"] <= close_ms]
            matched_exit_qty = sum(f["qty"] for f in cycle_fills if not f["is_entry"])
        allocation_events = []
        if cycle_fills and matched_exit_qty == expected_qty:
            # Native close quantities release pooled entry fees even before every exit fill arrives.
            # Keep statement-only boundaries out of the public execution chronology.
            if any("statement_exit_price" in f for f in cycle_fills):
                allocation_fills = [{**f, "price": f["statement_exit_price"]} if "statement_exit_price" in f else f
                                    for f in cycle_fills]
                allocation_events = build_position_events(allocation_fills, side=side, linear=True)
            else:
                events = build_position_events(cycle_fills, side=side, linear=True)
                allocation_events = events
        if allocation_events:
            exits_by_order: dict[str, list[dict[str, Any]]] = {}
            for event in allocation_events:
                if event["action"] in {"REDUCE", "CLOSE"}:
                    exits_by_order.setdefault(event["order_id"], []).append(event)
            for draft in grp:
                matched = exits_by_order.get(draft["order_id"], [])
                if matched and not draft["has_open_fee"]:
                    fees = [e["allocated_entry_fee_usd"] for e in matched]
                    if all(fee is not None for fee in fees):
                        draft["entry_gross_fee"] = sum_fees(fees)
                    else:
                        draft["entry_known"] = False
        entry_gross_fee = sum_fees(d["entry_gross_fee"] for d in grp)
        exit_gross_fee = sum_fees(d["exit_gross_fee"] for d in grp)

        entry_known = all(d["entry_known"] for d in grp)
        exit_known = all(d["exit_known"] for d in grp)

        # The execution currency proves how a fee was paid. It does not prove
        # the pre-discount rate or a dollar discount, even on a fully settled leg.
        entry_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in entry_execs)
        exit_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in exit_execs)

        en_makers = any(bool(e.get("isMaker")) for e in entry_execs)
        en_takers = any(not bool(e.get("isMaker")) for e in entry_execs)
        ex_makers = any(bool(e.get("isMaker")) for e in exit_execs)
        ex_takers = any(not bool(e.get("isMaker")) for e in exit_execs)
        entry_is_maker = en_makers and not en_takers
        exit_is_maker = ex_makers and not ex_takers
        entry_mode_code = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        exit_mode_code = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")
        entry_bps = (entry_gross_fee / entry_notional * 10_000) if entry_notional > 0 else 0.0
        exit_bps = (exit_gross_fee / exit_notional * 10_000) if exit_notional > 0 else 0.0

        # Match SETTLEMENT funding logs within [open_ms, close_ms]
        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_sym.get(raw_sym, []):
            if fl["_id"] in consumed_fund_ids:
                continue
            fts = int(fl.get("transactionTime") or 0)
            if open_ms - 5_000 <= fts <= close_ms + 5_000:
                consumed_fund_ids.add(fl["_id"])
                funding_pnl += float(fl["_val"])
                funding_receipts.append((fts, fl["_val"]))

        total_fee = sum_fees((entry_gross_fee, exit_gross_fee))

        matched = receipts[index]
        matched_reb_amt = sum_fees(c.amount for c, _ in matched)
        eff_ratio = max(0.0, min(1.0, rebate_ratio)) if entry_known and exit_known and not matched else 0.0
        entry_settled = sum_fees(c.amount for c, leg in matched if leg == "entry")
        exit_settled = sum_fees(c.amount for c, leg in matched if leg == "exit")
        entry_pending = max(0.0, entry_gross_fee) * eff_ratio
        exit_pending = max(0.0, exit_gross_fee) * eff_ratio
        entry_rebate = sum_fees((entry_settled, entry_pending))
        exit_rebate = sum_fees((exit_settled, exit_pending))
        pending_rebate = sum_fees((entry_pending, exit_pending))
        total_rebate = sum_fees((matched_reb_amt, pending_rebate))
        entry_net_fee = sum_fees((entry_gross_fee, -entry_rebate))
        exit_net_fee = sum_fees((exit_gross_fee, -exit_rebate))

        for draft in grp:
            if draft["closed_pnl"] is not None and draft["entry_known"] and draft["exit_known"]:
                draft["gross_pnl"] = draft["closed_pnl"] + draft["entry_gross_fee"] + draft["exit_gross_fee"]
            else:
                draft["gross_pnl"] = (draft["exit_notional"] - draft["entry_notional"]) * (1 if side == "LONG" else -1)
        gross_pnl = round(sum(d["gross_pnl"] for d in grp), 6)
        for draft in grp:
            if draft["closed_pnl"] is None and draft["entry_known"] and draft["exit_known"]:
                draft["closed_pnl"] = draft["gross_pnl"] - draft["entry_gross_fee"] - draft["exit_gross_fee"]
        net_known = all(d["closed_pnl"] is not None for d in grp)
        book_pnl = sum_fees((sum_fees(d["closed_pnl"] for d in grp), funding_pnl)) if net_known else 0.0
        net_pnl = sum_fees((book_pnl, total_rebate)) if net_known else 0.0
        remaining = cycle["remaining"] if cycle else 0
        is_partial_bb = remaining > 0 or len(grp) > 1 or any(d["qty"] < d["row_qty"] for d in grp)

        bb_exit_batches: list[dict[str, Any]] = []
        if len(grp) > 1:
            rem_bb_gpnl = gross_pnl
            for b_i, d_it in enumerate(grp):
                b_last = b_i == len(grp) - 1
                b_exs = d_it["exit_execs"]
                b_fee = float(d_it["exit_gross_fee"])
                b_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in b_exs)
                b_settled = sum_fees(c.amount for c, leg in matched if leg == "exit" and c.order == d_it["order_id"])
                b_pending = max(0.0, b_fee) * eff_ratio
                b_reb = sum_fees((b_settled, b_pending))
                b_net_f = sum_fees((b_fee, -b_reb))
                b_mk = any(bool(e.get("isMaker")) for e in b_exs)
                b_tk = any(not bool(e.get("isMaker")) for e in b_exs)
                b_role = "MAKER" if (b_mk and not b_tk) else "TAKER"
                b_mode = "MIXED" if (b_mk and b_tk) else ("LIMIT_MAKER" if b_mk else "MARKET_TAKER")
                b_not = float(d_it["exit_notional"])
                b_bps = round(b_fee / b_not * 10_000, 2) if b_not > 0 else 0.0
                b_gpnl = rem_bb_gpnl if b_last else d_it["gross_pnl"]
                rem_bb_gpnl -= b_gpnl
                b_ts = int(d_it["close_ms"])
                bb_exit_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": d_it["order_id"],
                        "qty": round(float(d_it["qty"]), 6),
                        "role": b_role,
                        "mode_code": b_mode,
                        "fee_known": d_it["exit_known"],
                        "fee_bps": b_bps if d_it["exit_known"] else None,
                        "time_ms": b_ts,
                        "time_str": _fmt_bj_ms(b_ts),
                        "avg_price": round(float(d_it["exit_px"]), 6),
                        "notional_usd": round(b_not, 2),
                        "gross_fee_usd": b_fee,
                        "discount_saved_usd": 0.0,
                        "discount_asset": "MNT" if b_mnt else "",
                        "settled_rebate_usd": b_settled, "pending_rebate_usd": b_pending,
                        "rebate_status": rebate_state(b_settled, b_pending), "rebate_usd": b_reb,
                        "net_fee_usd": b_net_f,
                        "gross_pnl_usd": round(b_gpnl, 4),
                        "net_pnl_usd": round(b_gpnl - b_net_f, 4) if d_it["exit_known"] else None,
                    }
                )

        sym = _normalize_bybit_symbol(raw_sym)
        records.append(
            {
                **cycle_journal_keys(
                    [f"bybit_{d['order_id'] or sym}_{d['close_ms']}" for d in grp], is_partial_bb,
                ),
                "position_events": events,
                "venue_id": "bybit",
                "venue_name": "Bybit",
                "venue_name_zh": "Bybit",
                "symbol": sym,
                "side": side,
                "qty": round(qty, 6),
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(gross_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "rebates_by_day": dated_cash([(c.time, c.amount) for c, _ in matched]),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": book_pnl,
                "total_fee_usd": total_fee,
                "net_pnl_known": net_known,
                **({"statement_net_by_day": dated_cash([(d["close_ms"], d["closed_pnl"]) for d in grp])}
                   if net_known and not (entry_known and exit_known) else {}),
                "total_fee_known": entry_known and exit_known,
                "total_rebate_usd": total_rebate,
                "settled_rebate_usd": matched_reb_amt,
                "pending_rebate_usd": pending_rebate,
                "realized_net_pnl_usd": sum_fees((book_pnl, matched_reb_amt)) if net_known else 0.0,
                "_settled_rebate_bills": {c.id: leg for c, leg in matched},
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": sum_fees((total_fee, -total_rebate)),
                "net_pnl_usd": net_pnl,
                "rebate_status": rebate_state(matched_reb_amt, pending_rebate),
                "is_partial_close": is_partial_bb,
                "entry_leg": {
                    "role": "MAKER" if entry_is_maker else "TAKER",
                    "mode_code": entry_mode_code,
                    "fee_known": entry_known,
                    "fee_bps": round(entry_bps, 2) if entry_known else None,
                    "time_ms": open_ms,
                    "avg_price": round(entry_px, 6),
                    "notional_usd": round(entry_notional, 2),
                    "gross_fee_usd": entry_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "MNT" if entry_mnt else "",
                    "rebate_usd": entry_rebate,
                    "rebate_pct": round((entry_rebate / entry_gross_fee) * 100.0, 2) if entry_gross_fee > 0 else round(eff_ratio * 100.0, 2),
                    "net_fee_usd": entry_net_fee,
                    "settled_rebate_usd": entry_settled, "pending_rebate_usd": entry_pending,
                    "rebate_status": rebate_state(entry_settled, entry_pending),
                    "settled_at": _fmt_bj_ms(max(c.time for c, leg in matched if leg == "entry")) if entry_settled else "",
                },
                "exit_leg": {
                    "role": "MAKER" if exit_is_maker else "TAKER",
                    "mode_code": exit_mode_code,
                    "fee_known": exit_known,
                    "fee_bps": round(exit_bps, 2) if exit_known else None,
                    "time_ms": close_ms,
                    "avg_price": round(exit_px, 6),
                    "notional_usd": round(exit_notional, 2),
                    "gross_fee_usd": exit_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "MNT" if exit_mnt else "",
                    "rebate_usd": exit_rebate,
                    "rebate_pct": round((exit_rebate / exit_gross_fee) * 100.0, 2) if exit_gross_fee > 0 else round(eff_ratio * 100.0, 2),
                    "net_fee_usd": exit_net_fee,
                    "settled_rebate_usd": exit_settled, "pending_rebate_usd": exit_pending,
                    "rebate_status": rebate_state(exit_settled, exit_pending),
                    "settled_at": _fmt_bj_ms(max(c.time for c, leg in matched if leg == "exit")) if exit_settled else "",
                },
                "exit_batches": bb_exit_batches,
            }
        )
    for pos in positions or ():
        symbol = str(pos.get("symbol") or "").upper()
        token = str(pos.get("side") or "").lower()
        if token not in {"buy", "sell"}:
            continue
        side = "LONG" if token == "buy" else "SHORT"
        cycle = active.get((symbol, side))
        if cycle:
            raw = project_live_reduction(
                venue="bybit", symbol=_normalize_bybit_symbol(symbol), side=side, fills=cycle["fills"],
                remaining_qty=pos.get("size"), avg_entry_price=pos.get("avgPrice"), journals={}, history=records,
            )
            if raw:
                records.append({**normalize_internal_record_to_public_trade(
                    raw, venue_id="bybit", venue_name="Bybit", venue_name_zh="Bybit", color_token="",
                ), "_journal_keys": raw.get("_journal_keys", [])})
    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
