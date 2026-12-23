"""Strictly GET-only OKX API v5 signed client and actuarial per-leg trade normalizer.

Signature specification (OKX v5):
  message = timestamp_iso8601 + "GET" + request_path_with_query
  OK-ACCESS-SIGN = Base64(HMAC-SHA256(message, api_secret))
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.earn import earn_totals
from opentradeledger.adapters.balance_validation import finite_amount, wallet_rows
from opentradeledger.adapters.okx.contracts import (
    finite_number,
    positive_number,
)
from opentradeledger.adapters.okx.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.okx.executions import (
    normalize_okx_closed_trades as normalize_okx_closed_trades,
)
from opentradeledger.adapters.okx.records import fill_key, okx_rebate_receipts, valid_funding_balances
from opentradeledger.adapters.okx.records import is_okx_trading_rebate as is_okx_trading_rebate
from opentradeledger.adapters.okx.records import okx_fill_credit_ids as okx_fill_credit_ids
from opentradeledger.adapters.okx.records import okx_funding_rebate_receipts as okx_funding_rebate_receipts
from opentradeledger.adapters.okx.records import validate_snapshot_funding as validate_snapshot_funding
from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, read_stock_fills, stock_pair
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS
from opentradeledger.security.readonly_guard import ReadOnlyGuardError, assert_readonly_request

OKX_ALLOWED_GET_PATHS: tuple[str, ...] = (
    "/api/v5/finance/savings/balance",
    "/api/v5/public/time",
    "/api/v5/public/instruments",
    "/api/v5/market/tickers",
    "/api/v5/market/history-candles",
    "/api/v5/account/config",
    "/api/v5/users/subaccount/list",
    "/api/v5/account/subaccount/balances",
    "/api/v5/asset/subaccount/balances",
    "/api/v5/asset/subaccount/bills",
    "/api/v5/account/balance",
    "/api/v5/account/positions",
    "/api/v5/account/positions-history",
    "/api/v5/account/trade-fee",
    "/api/v5/account/bills",
    "/api/v5/account/bills-archive",
    "/api/v5/trade/fills",
    "/api/v5/trade/fills-history",
    "/api/v5/trade/orders-pending",
    "/api/v5/trade/orders-history",
    "/api/v5/asset/balances",
    "/api/v5/asset/bills",
    "/api/v5/asset/bills-history",
    "/api/v5/asset/deposit-history",
    "/api/v5/asset/withdrawal-history",
    "/api/v5/copytrading/current-subpositions",
    "/api/v5/copytrading/subpositions-history",
)
CONTRACT_TYPES = ("SWAP", "FUTURES")


def contract_type(row: dict, default: str) -> str:
    if row.get("instType") in CONTRACT_TYPES:
        return row["instType"]
    suffix = str(row.get("instId") or "").rsplit("-", 1)[-1]
    if suffix == "SWAP":
        return "SWAP"
    if suffix.isdigit():
        return "FUTURES"
    return default


def bill_key(row: dict) -> str:
    return str(row.get("billId") or (row.get("instId"), row.get("ts"), row.get("subType"), row.get("balChg")))


def funding_bill_key(row: dict) -> str:
    return str(row.get("billId") or (row.get("ts"), row.get("type"), row.get("ccy"), row.get("balChg"), row.get("bal")))


class OkxApiError(RuntimeError):
    """Raised when OKX v5 returns a non-zero business error code or HTTP error."""

    def __init__(self, message: str, *, status_code: int = 0, code: str = "") -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


def _is_fatal_okx_error(exc: BaseException) -> bool:
    if isinstance(exc, ReadOnlyGuardError):
        return True
    if isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, OkxApiError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        if exc.code in {"50011", "50004", "50001", "50013", "50026"}:
            return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "http 5",
            "http 429",
            "code=50011",
            "code=50004",
            "code=50001",
            "code=50013",
            "code=50026",
            "rate limit",
            "too frequent",
            "too many",
            "busy",
            "service unavailable",
            "service temporarily unavailable",
            "endpoint request timeout",
            "bad gateway",
            "gateway timeout",
            "internal server error",
            "timed out",
            "timeout",
        )
    )


def _default_iso_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def sign_okx_get(timestamp: str, request_path: str, api_secret: str) -> str:
    message = f"{timestamp}GET{request_path}"
    digest = hmac.new(api_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class OkxReadOnlyClient:
    """Strictly GET-only signed REST client for OKX v5 Unified Account with multi-page cursor pagination."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        passphrase: str,
        base_url: str = "https://www.okx.com",
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_iso: Optional[Callable[[], str]] = None,
        page_limit: int = 100,
        max_pages: int = 10,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._timeout = timeout_sec
        self._clock_iso = clock_iso or _default_iso_timestamp
        self.page_limit = max(1, min(100, int(page_limit)))
        self.max_pages = max(1, int(max_pages))

    def build_headers(self, request_path: str, timestamp: Optional[str] = None) -> dict[str, str]:
        ts = timestamp or self._clock_iso()
        return {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": sign_okx_get(ts, request_path, self.api_secret),
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }

    async def request_readonly(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        assert_readonly_request(method, path, OKX_ALLOWED_GET_PATHS)
        if path not in OKX_ALLOWED_GET_PATHS:
            raise ReadOnlyGuardError("OKX request is outside the exact GET endpoint allowlist")
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
        request_path = f"{path}?{urlencode(sorted(clean_params.items()))}" if clean_params else path
        public = path.startswith("/api/v5/public/") or path == "/api/v5/market/history-candles"
        headers = {} if public else self.build_headers(request_path)
        url = f"{self.base_url}{request_path}"

        if self._client is not None:
            resp = await self._client.get(url, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as c:
                resp = await c.get(url, headers=headers)

        if resp.status_code >= 400:
            raise OkxApiError(
                f"OKX GET {path} HTTP {resp.status_code}: {resp.text[:240]}",
                status_code=resp.status_code,
            )
        payload = resp.json()
        if not isinstance(payload, dict):
            raise OkxApiError(
                f"Malformed OKX payload on {path}",
                status_code=resp.status_code,
            )
        code = str(payload.get("code", "0"))
        if code != "0":
            raise OkxApiError(
                f"OKX GET {path} error code={code}: {payload.get('msg', '')}",
                status_code=resp.status_code,
                code=code,
            )
        if "data" not in payload or not isinstance(payload["data"], list):
            raise OkxApiError(
                f"Malformed OKX payload on {path}",
                status_code=resp.status_code,
            )
        return payload["data"]

    async def _paginate_after(
        self,
        path: str,
        base_params: dict[str, Any],
        *,
        cursor_fields: tuple[str, ...],
        id_fn: Callable[[dict[str, Any]], str],
        ts_field: str = "",
        since_ms: int = 0,
        limit: Optional[int] = None,
        exhaust: bool = False,
    ) -> list[dict[str, Any]]:
        eff_limit = limit or self.page_limit
        collected: dict[str, dict[str, Any]] = {}
        after_cursor: Optional[str] = None
        seen_cursors: set[str] = set()

        while exhaust or len(seen_cursors) < self.max_pages:
            params = {**base_params, "limit": eff_limit}
            if after_cursor:
                params["after"] = after_cursor
            batch = await self.request_readonly("GET", path, params)
            if not batch:
                break

            new_in_batch = 0
            oldest_ts = 0
            for row in batch:
                if not isinstance(row, dict):
                    continue
                rid = id_fn(row)
                if rid not in collected:
                    collected[rid] = row
                    new_in_batch += 1
                if ts_field:
                    try:
                        rts = int(row.get(ts_field) or 0)
                        if rts > 0 and (oldest_ts == 0 or rts < oldest_ts):
                            oldest_ts = rts
                    except (TypeError, ValueError):
                        pass

            if len(batch) < eff_limit or new_in_batch == 0:
                break
            if since_ms > 0 and oldest_ts > 0 and oldest_ts <= since_ms:
                break

            last_row = batch[-1]
            next_cursor = ""
            for cf in cursor_fields:
                val = str(last_row.get(cf) or "").strip()
                if val:
                    next_cursor = val
                    break
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            after_cursor = next_cursor

        return list(collected.values())

    async def get_account_balance(self) -> list[dict[str, Any]]:
        try:
            res = await self.request_readonly("GET", "/api/v5/account/balance")
        except OkxApiError as exc:
            if "Malformed OKX payload" in str(exc):
                raise OkxApiError("Malformed OKX account balance payload", status_code=exc.status_code) from exc
            raise
        if not isinstance(res, list) or any(
            not isinstance(row, dict)
            or not finite_amount(row.get("totalEq"))
            or ("details" in row and not wallet_rows(
                row["details"], names=("ccy",), amounts=("eq", "cashBal"), optional=("eqUsd", "availBal"),
            ))
            for row in res
        ):
            raise OkxApiError("Malformed OKX account balance payload")
        return res

    async def get_funding_balances(self) -> list[dict[str, Any]]:
        try:
            res = await self.request_readonly("GET", "/api/v5/asset/balances")
        except OkxApiError as exc:
            if "Malformed OKX payload" in str(exc):
                raise OkxApiError("Malformed OKX funding balance payload", status_code=exc.status_code, code="INVALID_WALLET") from exc
            raise
        except ValueError as exc:
            raise OkxApiError("Malformed OKX funding balance payload", code="INVALID_WALLET") from exc
        if not valid_funding_balances(res):
            raise OkxApiError("Malformed OKX funding balance payload", code="INVALID_WALLET")
        return res

    async def get_positions(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self.request_readonly("GET", "/api/v5/account/positions", {"instType": inst_type})

    async def get_positions_history(
        self, inst_type: str = "SWAP", limit: Optional[int] = None, since_ms: int = 0
    ) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/account/positions-history",
            {"instType": inst_type},
            cursor_fields=("uTime", "posId"),
            id_fn=lambda r: f"{r.get('posId')}_{r.get('uTime')}_{r.get('instId')}",
            ts_field="uTime",
            since_ms=since_ms,
            limit=limit,
            exhaust=True,
        )

    async def get_fills_history(
        self, inst_type: str = "SWAP", limit: Optional[int] = None, since_ms: int = 0
    ) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/trade/fills-history",
            {"instType": inst_type},
            cursor_fields=("billId",),
            id_fn=fill_key,
            ts_field="ts",
            since_ms=since_ms,
            limit=limit,
            exhaust=True,
        )

    async def get_trade_fee(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self.request_readonly("GET", "/api/v5/account/trade-fee", {"instType": inst_type})

    async def _get_bills(
        self, inst_type: str, *, archive: bool, since_ms: int, limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/account/bills-archive" if archive else "/api/v5/account/bills",
            {"instType": inst_type},
            cursor_fields=("billId",),
            id_fn=bill_key,
            ts_field="ts",
            since_ms=since_ms,
            limit=limit,
            exhaust=True,
        )

    async def get_asset_bills(self, limit: Optional[int] = None, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/asset/bills",
            {},
            cursor_fields=("ts",),
            id_fn=funding_bill_key,
            ts_field="ts",
            since_ms=since_ms,
            limit=limit,
        )

    async def get_asset_bills_history(self, since_ms: int = 0) -> list[dict[str, Any]]:
        params = {"pagingType": "2", "limit": str(self.page_limit)}
        collected: dict[str, dict] = {}
        cursors: set[str] = set()
        while True:
            page = await self.request_readonly("GET", "/api/v5/asset/bills-history", params)
            for row in page:
                if not isinstance(row, dict) or not row.get("billId"):
                    raise OkxApiError("Missing bill ID in funding history")
                collected[str(row["billId"])] = row
            if len(page) < self.page_limit:
                break
            last = page[-1]
            if since_ms and 0 < int(last.get("ts") or 0) < since_ms:
                break
            cursor = str(last["billId"])
            if cursor in cursors:
                raise OkxApiError("Funding history cursor did not advance")
            cursors.add(cursor)
            params["after"] = cursor
            await asyncio.sleep(1)
        return list(collected.values())

    async def get_deposit_history(self, limit: Optional[int] = None, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/asset/deposit-history",
            {},
            cursor_fields=("ts",),
            id_fn=lambda r: str(r.get("depId") or r.get("txId") or f"{r.get('ts')}_{r.get('amt')}"),
            ts_field="ts",
            since_ms=since_ms,
            limit=limit,
        )

    async def get_withdrawal_history(self, limit: Optional[int] = None, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/asset/withdrawal-history",
            {},
            cursor_fields=("ts",),
            id_fn=lambda r: str(r.get("wdId") or r.get("txId") or f"{r.get('ts')}_{r.get('amt')}"),
            ts_field="ts",
            since_ms=since_ms,
            limit=limit,
        )

    async def get_copy_subpositions(self) -> list[dict[str, Any]]:
        return await self.request_readonly("GET", "/api/v5/copytrading/current-subpositions", {"instType": "SWAP"})

    async def get_copy_subpositions_history(self, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._paginate_after(
            "/api/v5/copytrading/subpositions-history",
            {"instType": "SWAP"},
            cursor_fields=("subPosId",),
            id_fn=lambda r: str(r.get("subPosId") or f"{r.get('instId')}_{r.get('uTime')}"),
            ts_field="uTime",
            since_ms=since_ms,
        )

    async def get_instruments(self, inst_type: str) -> list[dict[str, Any]]:
        return await self.request_readonly("GET", "/api/v5/public/instruments", {"instType": inst_type})

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        try:
            rows = await self.request_readonly("GET", "/api/v5/market/history-candles", {
                "instId": asset + "-USDT", "bar": "1m", "after": open_ms + 60_000, "limit": 1,
            })
        except ValueError:
            # A temporary non-JSON response cannot establish a historical price.
            return None
        except OkxApiError as exc:
            if exc.code in {"51001", "51000"}:
                return None
            raise
        for row in rows:
            if isinstance(row, list) and len(row) >= 9 and str(row[0]) == str(open_ms) and str(row[8]) == "1":
                return str(row[4])
        return None

    async def iter_stock_fills(self, since_ms: int):
        params = {"instType": "SPOT", "limit": self.page_limit}
        seen = set()
        while True:
            batch = checked_rows(await self.request_readonly("GET", "/api/v5/trade/fills-history", params))
            for row in batch:
                pair = stock_pair("OKX", row.get("instId"))
                if not pair or row.get("instType") != "SPOT":
                    continue
                fee = row.get("fee")
                yield {
                    "symbol": pair[0], "quote_asset": pair[1],
                    "trade_id": row.get("billId") or row.get("tradeId"),
                    "time_ms": row.get("fillTime") or row.get("ts"), "side": row.get("side"),
                    "qty": row.get("fillSz"), "price": row.get("fillPx"),
                    "fee": str(-Decimal(str(fee))) if finite_amount(fee) else None, "fee_asset": row.get("feeCcy"),
                }
            if len(batch) < self.page_limit or (since_ms and int(batch[-1].get("ts") or 0) <= since_ms):
                return
            params["after"] = next_cursor(batch[-1].get("billId"), seen)

    async def get_spot_tickers(self) -> dict[str, float]:
        rows = await self.request_readonly("GET", "/api/v5/market/tickers", {"instType": "SPOT"})
        prices: dict[str, float] = {}
        for row in rows:
            inst = str(row.get("instId") or "").upper()
            if inst.endswith("-USDT") or inst.endswith("-USDC"):
                base = inst.split("-")[0]
                try:
                    px = float(row.get("last") or 0.0)
                    if px > 0:
                        prices[base] = px
                except (TypeError, ValueError):
                    continue
        return prices

    async def get_earn_balances(self) -> dict[str, str]:
        data = await self.request_readonly("GET", "/api/v5/finance/savings/balance")
        return earn_totals(data, "ccy", "amt", identity="ccy")

    async def fetch_full_snapshot(self, *, since_ms: int = 0, stock_since_ms: int | None = None) -> dict[str, Any]:
        """Collects read-only unified account snapshot with multi-page history and graceful degradation."""
        balances = await self.get_account_balance()
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []

        async def _opt(name: str, coro: Any, default: Any = None) -> Any:
            try:
                return await coro
            except Exception as exc:
                if _is_fatal_okx_error(exc):
                    raise
                if isinstance(exc, OkxApiError) and exc.code == "INVALID_WALLET":
                    invalid_wallet_fields.append(name)
                warnings.append(f"{name}: {exc}")
                failed_fields.append(name)
                return [] if default is None else default

        async def contracts(name: str, fetch: Callable, **kwargs: Any) -> list[dict]:
            rows = []
            for product in CONTRACT_TYPES:
                field = f"{name}_{product.lower()}"
                group = await _opt(field, fetch(product, **kwargs))
                rows.extend({**row, "instType": product} for row in group if contract_type(row, product) == product)
            return rows

        funding = await _opt("funding", self.get_funding_balances())
        positions = await contracts("positions", self.get_positions)
        positions_history = await contracts("positions_history", self.get_positions_history, since_ms=since_ms)
        fills = await contracts("fills", self.get_fills_history, since_ms=since_ms)
        trade_fee = await contracts("trade_fee", self.get_trade_fee)
        recent = await contracts("bills", self._get_bills, since_ms=since_ms, archive=False)
        archive = await contracts("bills_archive", self._get_bills, since_ms=since_ms, archive=True)
        bills = list({bill_key(b): b for b in [*archive, *recent]}.values())
        recent_assets = await _opt("asset_bills_recent", self.get_asset_bills(since_ms=since_ms))
        archived_assets = await _opt("asset_bills_history", self.get_asset_bills_history(since_ms=since_ms))
        asset_bills = list({funding_bill_key(row): row for row in [*archived_assets, *recent_assets]}.values())
        deposits = await _opt("deposits", self.get_deposit_history(since_ms=since_ms))
        withdrawals = await _opt("withdrawals", self.get_withdrawal_history(since_ms=since_ms))
        copy_positions = await _opt("copy_positions", self.get_copy_subpositions())
        copy_history = await _opt("copy_history", self.get_copy_subpositions_history(since_ms=since_ms))
        earn = await _opt("earn_positions", self.get_earn_balances(), {})
        tickers = await _opt("tickers", self.get_spot_tickers(), {})

        instruments = await contracts("instruments", self.get_instruments)
        instrument_fields = ("instType", "instId", "instCategory", "ctVal", "ctValCcy", "ctType", "settleCcy", "listTime")
        instruments = [
            {k: row[k] for k in instrument_fields if k in row}
            for row in instruments if row.get("instId") and positive_number(row.get("ctVal")) and row.get("ctValCcy")
        ]
        gross_fee_sum = sum(max(0.0, -(finite_number(f.get("fee")) or 0.0)) for f in fills)
        if gross_fee_sum <= 0:
            gross_fee_sum = sum(max(0.0, -(finite_number(p.get("fee")) or 0.0)) for p in positions_history)
        rebate_sum = sum(float(c.amount) for c in okx_rebate_receipts(bills, fills)
                         if c.symbol and c.currency in USD_CASH_ASSETS)
        observed_rebate_ratio = (
            min(0.95, rebate_sum / gross_fee_sum) if gross_fee_sum > 0 and rebate_sum > 0 else 0.0
        )

        out_snap: dict[str, Any] = {
            "venue_id": "okx",
            "balances": balances,
            "earn_balances": earn,
            "funding": funding,
            "positions": positions,
            "instruments": instruments,
            "positions_history": positions_history,
            "fills": fills,
            "trade_fee": trade_fee,
            "bills": bills,
            "asset_bills": asset_bills,
            "deposits": deposits,
            "withdrawals": withdrawals,
            "copy_positions": copy_positions,
            "copy_history": copy_history,
            "tickers": tickers,
            "observed_rebate_ratio": round(observed_rebate_ratio, 6),
            "warnings": warnings,
        }
        if invalid_wallet_fields:
            out_snap["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out_snap["_failed_fields"] = failed_fields
        if stock_since_ms is not None:
            out_snap["_stock_fills_read"] = await read_stock_fills(self, out_snap, stock_since_ms)
        return out_snap
