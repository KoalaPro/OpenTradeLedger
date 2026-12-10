"""Strictly GET-only OKX API v5 signed client and actuarial per-leg trade normalizer.

Signature specification (OKX v5):
  message = timestamp_iso8601 + "GET" + request_path_with_query
  OK-ACCESS-SIGN = Base64(HMAC-SHA256(message, api_secret))
"""

from __future__ import annotations

from functools import partial

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
from math import ulp
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, read_stock_fills, stock_pair
from opentradeledger.adapters.balance_validation import InvalidWalletSnapshot, finite_amount, wallet_rows
from opentradeledger.adapters.okx.contracts import (
    amount_usd,
    build_fill_leg,
    contract_quantity,
    finite_number,
    instrument_at,
    positive_number,
)
from opentradeledger.core.open_reductions import open_reduction_key, open_reduction_record
from opentradeledger.core.position_batch_pnl import position_fill_accounting, reported_amount
from opentradeledger.core.position_rebate_receipts import RebateWindow, cash_receipt, match_receipts, rebate_state, unique_cash
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, sum_fees
from opentradeledger.security.readonly_guard import ReadOnlyGuardError, assert_readonly_request

TZ_UTC8 = timezone(timedelta(hours=8))

OKX_ALLOWED_GET_PATHS: tuple[str, ...] = (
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


def fill_key(row: dict) -> str:
    if row.get("billId"):
        return str(row["billId"])
    trade = row.get("tradeId") or (row.get("ordId"), row.get("ts"))
    return str((row.get("instId"), trade))


def bill_key(row: dict) -> str:
    return str(row.get("billId") or (row.get("instId"), row.get("ts"), row.get("subType"), row.get("balChg")))


def funding_bill_key(row: dict) -> str:
    return str(row.get("billId") or (row.get("ts"), row.get("type"), row.get("ccy"), row.get("balChg"), row.get("bal")))


valid_funding_balances = partial(wallet_rows, names=("ccy",), amounts=("bal",))

def validate_snapshot_funding(snapshot: dict[str, Any]) -> None:
    funding = snapshot.get("funding", [])
    if not valid_funding_balances(funding):
        raise InvalidWalletSnapshot("Invalid funding balance in saved OKX snapshot")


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


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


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

    async def get_bills(
        self, inst_type: str = "SWAP", limit: Optional[int] = None, since_ms: int = 0,
    ) -> list[dict[str, Any]]:
        recent = await self._get_bills(inst_type, limit=limit, since_ms=since_ms, archive=False)
        try:
            older = await self._get_bills(inst_type, limit=limit, since_ms=since_ms, archive=True)
        except Exception as exc:
            if _is_fatal_okx_error(exc):
                raise
            older = []
        return list({bill_key(b): b for b in [*older, *recent]}.values())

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
        tickers = await _opt("tickers", self.get_spot_tickers(), {})

        instruments = await contracts("instruments", self.get_instruments)
        instrument_fields = ("instType", "instId", "ctVal", "ctValCcy", "ctType", "settleCcy", "listTime")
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


def okx_fill_credit_ids(fills: list[dict[str, Any]]) -> set[str]:
    return {str(fill["billId"]) for fill in fills if fill.get("billId") and positive_number(fill.get("fee"))}


def is_okx_trading_rebate(b: dict[str, Any]) -> bool:
    b_type = str(b.get("type") or "").strip()
    sub_type = str(b.get("subType") or "").strip().lower()
    return (
        # Older plugin snapshots explicitly represented a commission with this
        # pair. In the trading account, subtypes 173/174 alone are funding.
        (b_type == "15" and sub_type == "173")
        or "rebate" in sub_type
        or "commission" in sub_type
    )


def okx_rebate_receipts(bills, fills):
    embedded = okx_fill_credit_ids(fills)
    rows = []
    for bill in bills:
        if not is_okx_trading_rebate(bill) or str(bill.get("billId") or "") in embedded:
            continue
        symbol = str(bill.get("instId") or "").upper()
        # Old linear swap archives omitted the bill currency.
        parts = symbol.split("-")
        currency = bill.get("ccy") or (parts[1] if len(parts) == 3 and parts[1] in {"USDT", "USDC"} else "")
        rows.append(cash_receipt(bill.get("billId"), symbol, bill.get("ordId"), currency,
                                 bill.get("balChg"), bill.get("ts")))
    return unique_cash(rows)


def okx_funding_rebate_receipts(bills, excluded):
    return unique_cash(
        cash_receipt(b.get("billId"), "", "", b.get("ccy"), b.get("balChg"), b.get("ts"))
        for b in bills if str(b.get("type")) in {"68", "173", "299", "300"}
        and str(b.get("billId")) not in excluded
    )


def _match_position_fills(positions: list[dict], fills: list[dict]) -> list[list[dict]]:
    windows: dict[str, list[tuple[int, dict, int, int, str]]] = {}
    matched: list[list[dict]] = [[] for _ in positions]
    for index, pos in enumerate(positions):
        start = int(pos.get("cTime") or 0)
        end = int(pos.get("uTime") or start)
        side = str(pos.get("direction") or pos.get("posSide") or "long").lower()
        windows.setdefault(str(pos.get("instId") or "").upper(), []).append((index, pos, start, end, side))

    for fill in fills:
        if str(fill.get("side") or "").lower() not in {"buy", "sell"}:
            continue
        timestamp = int(fill.get("fillTime") or fill.get("ts") or 0)
        matches = []
        for index, pos, start, end, side in windows.get(str(fill.get("instId") or "").upper(), []):
            if pos.get("_live_fills") is not None and id(fill) not in pos["_live_fills"]:
                continue
            if fill.get("posId") and str(fill["posId"]) != str(pos.get("posId")):
                continue
            if (fill.get("posSide") or "net").lower() not in {"net", side}:
                continue
            distance = max(start - timestamp, timestamp - end, 0)
            if distance <= 5000:
                matches.append((distance, index))
        # Prefer the actual position window. A clock-skewed fill belongs to its
        # unique nearest window; an ambiguous fill cannot support a leg split.
        matches.sort()
        if matches and (len(matches) == 1 or matches[0][0] < matches[1][0]):
            matched[matches[0][1]].append(fill)
    return matched


def _fill_contracts(fills: list[dict]) -> Decimal | None:
    total = Decimal(0)
    for fill in fills:
        size = reported_amount(fill.get("fillSz"))
        if size is None or size <= 0:
            return None
        total += size
    return total


def _covers_contracts(count: Decimal | None, raw_expected: Any) -> bool:
    expected = reported_amount(raw_expected)
    if count is None or expected is None or expected <= 0:
        return False
    # OKX wire quantities are decimal strings. Legacy snapshots may contain
    # a cumulative size calculated as a binary float (e.g. 3.0000000000000004).
    tolerance = Decimal(str(ulp(raw_expected))) if isinstance(raw_expected, float) else Decimal(0)
    return abs(count - expected) <= tolerance


def _fill_order(f: dict) -> tuple:
    return (
        int(f.get("fillTime") or f.get("ts") or 0),
        reported_amount(f.get("tradeId") or f.get("billId")) or 0,
        str(f.get("tradeId") or f.get("billId") or ""),
    )


def _okx_fill_inputs(inst_fills: list[dict], inst: str, side: str, spec: dict, settlement: str, okb_usd_price: float):
    # Inverse contracts' represented base quantity varies with fill price.
    # Keep inventory in contracts unless a constant base multiplier is documented.
    linear = (spec.get("ctType") in (None, "", "linear") and
              spec.get("ctValCcy") == inst.split("-")[0] and positive_number(spec.get("ctVal")) > 0)
    multiplier = Decimal(str(spec["ctVal"])) if linear else Decimal("1")
    entry_side = "buy" if side == "LONG" else "sell"
    fill_inputs = []
    for f in inst_fills:
        is_entry = str(f.get("side") or "").lower() == entry_side
        px = positive_number(f.get("fillPx"))
        raw_pnl = finite_number(f.get("fillPnl"))
        raw_fee = finite_number(f.get("fee"))
        fee_ccy = str(f.get("feeCcy") or settlement).upper()
        fee = amount_usd(raw_fee, fee_ccy, inst, px, okb_usd_price) if raw_fee is not None else None
        fill_inputs.append({
            "time_ms": int(f.get("fillTime") or f.get("ts") or 0),
            "order_id": str(f.get("ordId") or f.get("clOrdId") or ""),
            "fill_id": str(f.get("tradeId") or f.get("billId") or ""),
            "role": {"M": "MAKER", "T": "TAKER"}.get(f.get("execType"), "UNKNOWN"),
            "qty": (reported_amount(f.get("fillSz")) or Decimal("0")) * multiplier,
            "qty_unit": "base" if linear else "contracts",
            "price": px, "is_entry": is_entry, "fee_usd": -fee if fee is not None else None,
            "gross_pnl_usd": amount_usd(raw_pnl, settlement, inst, px, okb_usd_price)
            if raw_pnl is not None and not is_entry else None,
        })
    return fill_inputs, multiplier, linear and settlement in USD_CASH_ASSETS


def _live_reduction_positions(live_positions, history, fills, instruments, okb_price):
    """Admit only a cycle whose retained executions explain the exchange's live position."""
    candidates = []
    for live in live_positions:
        inst = str(live.get("instId") or "").upper()
        pid = str(live.get("posId") or "")
        start = int(live.get("cTime") or 0)
        end = int(live.get("uTime") or 0)
        balance = reported_amount(live.get("pos"))
        if not (inst and pid and start and end >= start and balance):
            continue
        side = "SHORT" if live.get("posSide") == "short" or balance < 0 else "LONG"
        symbol = inst.replace("-SWAP", "").replace("-", "_")
        own = [p for p in history if p.get("instId") == inst and str(p.get("posId")) == pid
               and int(p.get("cTime") or 0) == start]
        other = [p for p in history if p.get("instId") == inst and p not in own]
        for neighbor in live_positions:
            if neighbor is live or neighbor.get("instId") != inst or not neighbor.get("cTime"):
                continue
            neighbor_short = neighbor.get("posSide") == "short" or (reported_amount(neighbor.get("pos")) or 0) < 0
            other.append({**neighbor, "direction": "short" if neighbor_short else "long"})
        # Let the same fill matcher resolve neighboring or simultaneous hedge-mode windows.
        window = {**live, "direction": side.lower()}
        matched = _match_position_fills([*other, window], [f for f in fills if f.get("instId") == inst])[-1]
        matched = sorted((f for f in matched if start <= _fill_order(f)[0] <= end), key=_fill_order)
        spec = instrument_at(instruments, inst, start)
        settlement = str(live.get("ccy") or spec.get("settleCcy") or inst.split("-")[1]).upper()
        inputs, multiplier, linear = _okx_fill_inputs(matched, inst, side, spec, settlement, okb_price)
        raw = open_reduction_record(
            venue="okx", symbol=symbol, side=side, fills=inputs, remaining_qty=abs(balance) * multiplier,
            avg_entry_price=live.get("avgPx"), journals={}, history=[], linear=linear,
        )
        if not raw:
            continue
        events = raw["position_events"]
        if len(events) != len(inputs):
            # The native creation-time window contains an earlier flat. Its identity is ambiguous.
            continue
        exits = [f for f, e in zip(matched, events) if e["action"] == "REDUCE"]
        entries = [f for f, e in zip(matched, events) if e["action"] in ("OPEN", "ADD")]
        closed_contracts = sum((reported_amount(f["fillSz"]) for f in exits), Decimal(0))
        prior = max(own, key=lambda p: int(p.get("uTime") or 0), default={})
        if int(prior.get("uTime") or 0) > end or positive_number(prior.get("closeTotalPos")) > float(closed_contracts):
            continue
        # Reuse OKX's native fee/credit and settlement accounting for the verified live cycle.
        # Only cumulative charges can carry forward from a prior history report.
        position = {k: prior[k] for k in ("fundingFee", "liqPenalty", "settledPnl") if k in prior}
        position.update(live)
        if finite_number(position.get("pnl")) is None:
            if settlement in USD_CASH_ASSETS:
                position["pnl"] = raw["gross_pnl_usd"]
            elif all(reported_amount(f.get("fillPnl")) is not None for f in exits):
                position["pnl"] = sum(reported_amount(f["fillPnl"]) for f in exits)
            else:
                continue
        def average_price(group):
            count = sum(positive_number(f.get("fillSz")) for f in group)
            return sum(positive_number(f.get("fillSz")) * positive_number(f.get("fillPx")) for f in group) / count
        position.update(
            type="1", direction=side.lower(), closeTotalPos=closed_contracts,
            openAvgPx=average_price(entries), closeAvgPx=average_price(exits),
            _live_key=raw["record_key"], _last_exit_ms=raw["close_time_ms"],
            _live_fills={id(f) for f in matched},
        )
        candidates.append(position)
    return candidates


def normalize_okx_closed_trades(
    positions_history: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    *,
    bills: Optional[list[dict[str, Any]]] = None,
    rebate_ratio: float = 0.0,
    okb_usd_price: float = 0.0,
    instruments: Optional[list[dict[str, Any]]] = None,
    live_positions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Builds normalized closed trades with per-leg fees, matched rebates, OKB discounts, and partial-close flags."""
    # Older snapshot archives and direct callers can contain repeated pages.
    # Without a native execution ID, separate fills at one timestamp may be real.
    fills = list({
        fill_key(f) if f.get("tradeId") or f.get("billId") else index: f
        for index, f in enumerate(fills)
    }.values())
    records: list[dict[str, Any]] = []
    # Deduplicate intermediate partial snapshots superseded by a newer cumulative update of the same (instId, posId, cTime)
    dedup_pos_groups: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    passthrough_positions: list[dict[str, Any]] = []
    live_history = _live_reduction_positions(
        live_positions or [], positions_history, fills, instruments or [], okb_usd_price
    )
    for raw_p in [*positions_history, *live_history]:
        inst_k = str(raw_p.get("instId") or "").upper()
        pid_k = str(raw_p.get("posId") or "").strip()
        ctime_k = int(raw_p.get("cTime") or 0)
        if inst_k and pid_k and ctime_k > 0:
            dedup_pos_groups.setdefault((inst_k, pid_k, ctime_k), []).append(raw_p)
        else:
            passthrough_positions.append(dict(raw_p))

    effective_positions: list[dict[str, Any]] = list(passthrough_positions)
    for (inst_k, pid_k, _), p_grp in dedup_pos_groups.items():
        if len(p_grp) == 1:
            effective_positions.append(dict(p_grp[0]))
            continue
        p_grp_sorted = sorted(
            p_grp,
            key=lambda p: (
                int(p.get("uTime") or 0),
                positive_number(p.get("closeTotalPos") or p.get("openMaxPos")),
            ),
        )
        latest_p = dict(p_grp_sorted[-1])
        latest_p["_had_partial"] = True
        sym_k = inst_k.replace("-SWAP", "").replace("-", "_")
        latest_p["_legacy_trade_ids"] = [
            f"okx_{p.get('posId') or sym_k}_{int(p.get('uTime') or int(p.get('cTime') or 0))}"
            for p in p_grp_sorted[:-1]
        ]
        effective_positions.append(latest_p)

    # Process chronologically so per-instrument rebate bills bind cleanly to their corresponding trade
    sorted_positions = sorted(
        effective_positions,
        key=lambda p: (int(p.get("uTime") or 0), int(p.get("cTime") or 0)),
    )

    position_fills = _match_position_fills(sorted_positions, fills)
    windows = []
    for pos, rows in zip(sorted_positions, position_fills, strict=True):
        direction = str(pos.get("direction") or pos.get("posSide") or "long").upper()
        entry_side = "sell" if "SHORT" in direction else "buy"
        entries = {str(f["ordId"]) for f in rows if f.get("ordId") and str(f.get("side")).lower() == entry_side}
        exits = {str(f["ordId"]) for f in rows if f.get("ordId") and str(f.get("side")).lower() != entry_side}
        windows.append(RebateWindow(str(pos.get("instId") or "").upper(), int(pos.get("cTime") or 0),
                                    int(pos.get("_last_exit_ms") or pos.get("uTime") or 0), entries, exits))
    receipts = match_receipts(windows, okx_rebate_receipts(bills or [], fills))
    for index, (pos, inst_fills) in enumerate(zip(sorted_positions, position_fills, strict=True)):
        inst = str(pos.get("instId") or "").upper()
        if not inst:
            continue
        open_ms = int(pos.get("cTime") or 0)
        close_ms = int(pos.get("_last_exit_ms") or pos.get("uTime") or open_ms)
        open_px = positive_number(pos.get("openAvgPx"))
        close_px = positive_number(pos.get("closeAvgPx"))
        closed_count = reported_amount(pos.get("closeTotalPos"))
        contracts = positive_number(pos.get("closeTotalPos") or pos.get("openMaxPos"))
        spec = instrument_at(instruments or [], inst, open_ms)
        qty = contract_quantity(spec, contracts, close_px)
        direction = str(pos.get("direction") or pos.get("posSide") or "long").upper()
        side = "SHORT" if "SHORT" in direction else "LONG"

        entry_side = "buy" if side == "LONG" else "sell"
        inst_fills.sort(key=_fill_order)
        entry_fills = [f for f in inst_fills if str(f.get("side") or "").lower() == entry_side]
        exit_fills = [f for f in inst_fills if str(f.get("side") or "").lower() != entry_side]
        distinct_exit_oids = {
            str(f.get("ordId") or f.get("clOrdId") or "").strip()
            for f in exit_fills
            if str(f.get("ordId") or f.get("clOrdId") or "").strip()
        }
        entry_count = _fill_contracts(entry_fills)
        exit_count = _fill_contracts(exit_fills)
        peak_count = reported_amount(pos.get("openMaxPos"))
        live_cycle = bool(pos.get("_live_key"))
        partial_report = str(pos.get("type") or "") in {"1", "4", "5"}
        # A historical peak is a lower bound on cumulative entries; it cannot
        # replace cumulative closed volume when cycles contain reductions and adds.
        partial_inventory = live_cycle or partial_report or bool(closed_count and peak_count and peak_count > closed_count)
        is_partial = partial_inventory or bool(pos.get("_had_partial")) or len(distinct_exit_oids) > 1
        exit_covered = _covers_contracts(exit_count, pos.get("closeTotalPos"))
        # _live_reduction_positions verifies all entries against the live balance.
        entry_covered = live_cycle or (
            not partial_inventory and _covers_contracts(entry_count, pos.get("closeTotalPos"))
        )
        entry_scale = 1.0
        if partial_inventory and not live_cycle and closed_count and entry_count and 0 < closed_count < entry_count:
            entry_scale = float(closed_count / entry_count)

        entry = build_fill_leg(entry_fills, spec, inst, open_ms, open_px, okb_usd_price, scale=entry_scale)
        exit_leg = build_fill_leg(exit_fills, spec, inst, close_ms, close_px, okb_usd_price)
        # Keep observed fees and their matched rate denominators as evidence. A
        # leg total also needs every contract reported by the position statement.
        entry["fee_known"] &= entry_covered
        exit_leg["fee_known"] &= exit_covered
        legs = (entry, exit_leg)
        total_fee = sum_fees(leg["gross_fee_usd"] for leg in legs)
        embedded_rebate = sum_fees(leg["fill_rebate_usd"] for leg in legs)
        settlement = str(pos.get("ccy") or spec.get("settleCcy") or inst.split("-")[1]).upper()

        def pos_usd(key: str) -> float | None:
            value = finite_number(pos.get(key))
            return amount_usd(value, settlement, inst, close_px, okb_usd_price) if value is not None else None

        # A position fee is signed and already includes maker credits. Reconcile the
        # unobserved remainder when the history contains only part of the fills.
        position_fee = pos_usd("fee")
        if position_fee is not None:
            if settlement == inst.split("-")[0]:
                # Compare the same currency at the same price before valuing any
                # missing fees. Known base-currency fills use their execution prices.
                observed = sum(
                    (finite_number(f.get("fee")) or 0)
                    * close_px
                    * (entry_scale if str(f.get("side") or "").lower() == entry_side else 1.0)
                    for f in inst_fills
                    if str(f.get("feeCcy") or settlement).upper() == settlement
                )
            else:
                observed = embedded_rebate - total_fee
            remainder = sum_fees((position_fee, -observed))
            total_fee = sum_fees((total_fee, max(0.0, -remainder)))
            embedded_rebate = sum_fees((embedded_rebate, max(0.0, remainder)))

        matched = receipts[index]
        matched_reb_amt = sum_fees(c.amount for c, _ in matched)
        leg_fees_known = all(leg["fee_known"] for leg in legs)
        total_fee_known = position_fee is not None or leg_fees_known
        estimate_ratio = max(0.0, min(1.0, rebate_ratio)) if total_fee_known and not matched else 0.0
        estimated_rebate = total_fee * estimate_ratio
        external_rebate = sum_fees((matched_reb_amt, estimated_rebate))
        for leg, name in zip(legs, ("entry", "exit"), strict=True):
            paid = leg["gross_fee_usd"]
            cash = [c for c, leg_name in matched if leg_name == name]
            settled = sum_fees((leg["fill_rebate_usd"], *(c.amount for c in cash)))
            pending = paid * estimate_ratio
            rebate = sum_fees((settled, pending))
            leg.update(rebate_usd=rebate, settled_rebate_usd=settled, pending_rebate_usd=pending,
                       net_fee_usd=sum_fees((paid, -rebate)), rebate_pct=round(rebate / paid * 100, 2) if paid else 0.0,
                       rebate_status=rebate_state(settled, pending))
            credited_at = max((c.time for c in cash), default=leg["time_ms"])
            leg["settled_at"] = _fmt_bj_ms(credited_at) if settled else ""
            # Embedded credits are observed per role. An order-level cash bill
            # can be counted at a single-role leg without guessing a role split.
            for sample in leg["role_samples"].values():
                sample["net"] = sample["paid"] - sample["credit"]
            if len([v for v in leg["role_samples"].values() if v["notional"]]) == 1:
                for sample in leg["role_samples"].values():
                    if sample["notional"]:
                        sample["net"] -= sum_fees(c.amount for c in cash)

        gross_pnl = pos_usd("pnl")
        funding_pnl = pos_usd("fundingFee")
        realized = pos_usd("realizedPnl")
        other_pnl = [pos_usd(key) for key in ("fundingFee", "liqPenalty", "settledPnl") if pos.get(key) not in (None, "")]
        if realized is None and total_fee_known and gross_pnl is not None and None not in other_pnl:
            realized = gross_pnl - total_fee + embedded_rebate + sum(other_pnl)
        net_pnl_known = realized is not None
        total_rebate = sum_fees((embedded_rebate, external_rebate))
        # The UI's pre-rebate book amount plus all rebates must bridge to net.
        book_pnl = realized - embedded_rebate if net_pnl_known else 0.0
        net_pnl = realized + external_rebate if net_pnl_known else 0.0
        settled_rebate = sum_fees((embedded_rebate, matched_reb_amt))
        rebate_status = rebate_state(settled_rebate, estimated_rebate)

        fill_inputs, multiplier, linear = _okx_fill_inputs(inst_fills, inst, side, spec, settlement, okb_usd_price)
        partial_replay = bool(
            (partial_report or live_cycle) and entry_count and closed_count and entry_count > closed_count
            and (not peak_count or entry_count >= peak_count)
        )
        replay_covered = exit_covered and (partial_replay or entry_covered)
        events, order_pnl = position_fill_accounting(
            fill_inputs, side=side, closed_qty=(closed_count or Decimal(0)) * multiplier,
            gross_pnl=gross_pnl if settlement in USD_CASH_ASSETS else None,
            linear=linear and replay_covered, still_open=partial_replay,
        )
        if not replay_covered:
            events = []
        okx_exit_batches: list[dict[str, Any]] = []
        if len(distinct_exit_oids) > 1 and all(f.get("ordId") or f.get("clOrdId") for f in exit_fills):
            ex_by_oid: dict[str, list[dict[str, Any]]] = {}
            for f_idx, ef in enumerate(exit_fills):
                oid_k = str(ef.get("ordId") or ef.get("clOrdId") or f"fill_{f_idx}").strip()
                ex_by_oid.setdefault(oid_k, []).append(ef)
            ordered_ex_grps = sorted(
                ex_by_oid.values(),
                key=lambda g_f: max(int(x.get("fillTime") or x.get("ts") or close_ms) for x in g_f),
            )
            for b_i, g_fills in enumerate(ordered_ex_grps):
                b_ts = max(int(x.get("fillTime") or x.get("ts") or close_ms) for x in g_fills)
                b_c = sum(positive_number(x.get("fillSz")) for x in g_fills)
                b_px_w = sum(positive_number(x.get("fillSz")) * positive_number(x.get("fillPx")) for x in g_fills)
                b_px = (b_px_w / b_c) if b_c > 0 else close_px
                b_q = contract_quantity(spec, b_c, b_px)
                b_leg = build_fill_leg(g_fills, spec, inst, b_ts, b_px, okb_usd_price)
                b_leg["fee_known"] &= exit_covered
                b_paid = float(b_leg["gross_fee_usd"])
                order_id = str(g_fills[0].get("ordId") or g_fills[0].get("clOrdId") or "")
                b_settled = sum_fees((b_leg["fill_rebate_usd"], *(c.amount for c, leg in matched
                                                                  if leg == "exit" and c.order == order_id)))
                b_pending = b_paid * estimate_ratio
                b_reb = sum_fees((b_settled, b_pending))
                b_net_f = sum_fees((b_paid, -b_reb))
                b_gpnl = order_pnl.get(order_id) if exit_covered else None
                okx_exit_batches.append(
                    {
                        "order_id": order_id,
                        "batch_index": b_i + 1,
                        "qty": round(b_q, 8) if b_q is not None else None,
                        "contract_count": b_c if b_c > 0 else None,
                        "role": b_leg["role"],
                        "mode_code": b_leg["mode_code"],
                        "fee_known": b_leg["fee_known"],
                        "fee_bps": b_leg["fee_bps"],
                        "time_ms": b_ts,
                        "time_str": _fmt_bj_ms(b_ts),
                        "avg_price": round(b_px, 6),
                        "notional_usd": round(b_leg["notional_usd"], 2) if b_leg["notional_usd"] is not None else None,
                        "gross_fee_usd": b_paid,
                        "discount_saved_usd": float(b_leg["discount_saved_usd"]),
                        "discount_asset": b_leg["discount_asset"],
                        "settled_rebate_usd": b_settled, "pending_rebate_usd": b_pending,
                        "rebate_status": rebate_state(b_settled, b_pending), "rebate_usd": b_reb,
                        "net_fee_usd": b_net_f,
                        "gross_pnl_usd": round(float(b_gpnl), 4) if b_gpnl is not None else None,
                        "net_pnl_usd": round(float(b_gpnl) - b_net_f, 4) if b_gpnl is not None and b_leg["fee_known"] else None,
                    }
                )

        sym = inst.replace("-SWAP", "").replace("-", "_")
        old_key = f"okx_{pos.get('posId') or sym}_{close_ms}"
        stable_key = f"okx_{pos['posId']}_{sym}_{side}_{open_ms}" if pos.get("posId") and open_ms else old_key
        legacy_ids = [old_key, *(pos.get("_legacy_trade_ids") or ())]
        if pos.get("posId"):
            legacy_ids.extend(f"okx_{pos['posId']}_{_fill_order(f)[0]}" for f in exit_fills)
        live_alias = open_reduction_key("okx", sym, side, events)
        if live_alias:
            legacy_ids.append(live_alias)
        records.append(
            {
                "trade_id": stable_key,
                "venue_id": "okx",
                "venue_name": "OKX",
                "venue_name_zh": "OKX",
                "symbol": sym,
                "side": side,
                "qty": qty,
                "contract_count": contracts,
                "realized_pnl_usd": realized or 0.0,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(gross_pnl or 0.0, 4),
                "funding_pnl_usd": round(funding_pnl or 0.0, 4),
                "total_fee_known": total_fee_known,
                "net_pnl_known": net_pnl_known,
                # Only the position's settlement date is evidenced when retained
                # fills cannot allocate its native fee/net across days.
                **({"statement_net_by_day": {}} if net_pnl_known and not leg_fees_known else {}),
                "book_pnl_usd": book_pnl,
                "total_fee_usd": total_fee,
                "total_rebate_usd": total_rebate,
                "settled_rebate_usd": settled_rebate,
                "pending_rebate_usd": estimated_rebate,
                "realized_net_pnl_usd": sum_fees((realized, matched_reb_amt)) if net_pnl_known else 0.0,
                "rebates_by_day": dated_cash([(c.time, c.amount) for c, _ in matched]),
                "_settled_rebate_bills": {c.id: leg for c, leg in matched},
                "_embedded_rebate_legs": {
                    "entry": entry["fill_rebate_usd"], "exit": exit_leg["fill_rebate_usd"],
                    "": sum_fees((embedded_rebate, -entry["fill_rebate_usd"], -exit_leg["fill_rebate_usd"])),
                },
                "total_discount_saved_usd": sum_fees(leg["discount_saved_usd"] for leg in legs),
                "net_fee_usd": sum_fees((total_fee, -total_rebate)),
                "net_pnl_usd": net_pnl,
                "rebate_status": rebate_status,
                "is_partial_close": is_partial,
                "entry_leg": entry,
                "exit_leg": exit_leg,
                "exit_batches": okx_exit_batches,
                "position_events": events,
                **({"_legacy_trade_ids": legacy_ids} if legacy_ids else {}),
            }
        )
    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
