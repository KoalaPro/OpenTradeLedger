"""Strictly GET-only BingX OpenAPI v2/v3 signed REST client and per-leg trade normalizer.

Signature specification (BingX OpenAPI):
  sorted_query = urlencode(sorted({**params, "timestamp": timestamp_ms}.items()))
  signature = hex(HMAC-SHA256(sorted_query, api_secret))
  Header: X-BX-APIKEY = api_key
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.bingx.earn import OVERVIEW, POSITIONS, read_wealth
from opentradeledger.adapters.bingx.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.bingx.executions import (
    normalize_bingx_closed_trades as normalize_bingx_closed_trades,
)
from opentradeledger.adapters.bingx.fill_history import (
    FillHistory,
    IncompleteFills,
    parse_bingx_ts_ms,
)
from opentradeledger.adapters.bingx.records import BingxApiError, bingx_number, bingx_spot_quantity
from opentradeledger.adapters.bingx.records import normalize_bingx_symbol as normalize_bingx_symbol
from opentradeledger.adapters.read_transport import optional_reader
from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.security.readonly_guard import assert_readonly_request

BINGX_ALLOWED_GET_PATHS: tuple[str, ...] = (
    "/openApi/spot/v1/trade/historyOrders",
    "/openApi/spot/v1/trade/openOrders",
    "/openApi/spot/v1/trade/myTrades",
    "/openApi/account/v1/uid",
    OVERVIEW,
    POSITIONS,
    "/openApi/subAccount/v1/list",
    "/openApi/subAccount/v1/assets",
    "/openApi/subAccount/v1/allAccountBalance",
    "/openApi/account/transfer/v1/subAccount/asset/transferHistory",
    "/openApi/swap/v3/user/balance",
    "/openApi/swap/v2/user/balance",
    "/openApi/swap/v2/user/positions",
    "/openApi/swap/v2/user/income",
    "/openApi/swap/v2/trade/fillHistory",
    "/openApi/swap/v2/trade/allFillOrders",
    "/openApi/swap/v2/trade/allOrders",
    "/openApi/swap/v2/user/commissionRate",
    "/openApi/spot/v1/account/balance",
    "/openApi/spot/v1/ticker/price",
    "/openApi/market/his/v1/kline",
    "/openApi/wallets/v1/capital/deposit/hisrec",
    "/openApi/wallets/v1/capital/withdraw/history",
    "/openApi/api/v3/capital/deposit/hisrec",
    "/openApi/api/v3/capital/withdraw/history",
)


def _validate_bingx_swap_item(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise BingxApiError("Malformed BingX swap balance payload")
    if "asset" in row and (not isinstance(row.get("asset"), str) or not row["asset"].strip()):
        raise BingxApiError("Malformed BingX swap balance payload")
    has_num = False
    for key in ("equity", "balance"):
        if key in row:
            if bingx_number(row.get(key)) is None:
                raise BingxApiError("Malformed BingX swap balance payload")
            has_num = True
    if not has_num:
        raise BingxApiError("Malformed BingX swap balance payload")
    return row


def _validate_bingx_spot_item(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise BingxApiError("Malformed BingX spot balance payload")
    asset = row.get("asset")
    if not isinstance(asset, str) or not asset.strip():
        raise BingxApiError("Malformed BingX spot balance payload")
    bingx_spot_quantity(row)
    return row


def sign_bingx_query(query_string: str, api_secret: str) -> str:
    return hmac.new(api_secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()


class BingxReadOnlyClient:
    """Strictly GET-only signed client for BingX Perpetual Swap & Spot OpenAPI."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        base_url: str = "https://open-api.bingx.com",
        recv_window: int = 5000,
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.recv_window = int(recv_window)
        self._history_read_warnings: dict[str, str] = {}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=6.0))
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request_readonly(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        *,
        signed: bool = True,
    ) -> Any:
        assert_readonly_request(method, path, BINGX_ALLOWED_GET_PATHS)
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
        if signed:
            clean_params.setdefault("timestamp", str(self._clock_ms()))
            clean_params.setdefault("recvWindow", str(self.recv_window))
            qs = urlencode(sorted(clean_params.items()))
            sig = sign_bingx_query(qs, self.api_secret)
            url = f"{self.base_url}{path}?{qs}&signature={sig}"
            headers = {"X-BX-APIKEY": self.api_key}
        else:
            qs = urlencode(sorted(clean_params.items()))
            url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
            headers = {}

        resp = await self._client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise BingxApiError(f"BingX GET {path} HTTP {resp.status_code}: {resp.text[:240]}")
        payload = resp.json()
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            raise BingxApiError(f"BingX GET {path} unexpected payload type: {type(payload).__name__}")
        if int(payload.get("code", -1)) != 0:
            raise BingxApiError(f"BingX GET {path} code={payload.get('code')}: {payload.get('msg', '')}")
        return payload.get("data")

    async def get_uid(self) -> str:
        res = await self.request_readonly("GET", "/openApi/account/v1/uid")
        if isinstance(res, dict) and res.get("uid") not in (None, "", 0):
            return str(res["uid"]).strip()
        return ""

    async def get_swap_balance(self) -> list[dict[str, Any]]:
        try:
            res = await self.request_readonly("GET", "/openApi/swap/v3/user/balance")
        except Exception as v3_exc:
            msg_low = str(v3_exc).lower()
            if isinstance(v3_exc, httpx.TransportError) or "http 5" in msg_low or "http 429" in msg_low:
                raise
            res = await self.request_readonly("GET", "/openApi/swap/v2/user/balance")
        if isinstance(res, list):
            return [_validate_bingx_swap_item(r) for r in res]
        if isinstance(res, dict) and "balance" in res:
            bal_node = res["balance"]
            if isinstance(bal_node, dict):
                return [_validate_bingx_swap_item(bal_node)]
            if isinstance(bal_node, list):
                return [_validate_bingx_swap_item(r) for r in bal_node]
        raise BingxApiError("Malformed BingX swap balance payload")

    async def get_positions(self) -> list[dict[str, Any]]:
        res = await self.request_readonly("GET", "/openApi/swap/v2/user/positions")
        return [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []

    async def get_income(
        self,
        *,
        since_ms: int = 0,
        limit: int = 500,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        page_limit = max(1, min(1000, int(limit)))
        merged: dict[str, dict[str, Any]] = {}
        cursor_start: Optional[int] = since_ms if since_ms > 0 else None
        cursor_end: Optional[int] = None

        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": page_limit}
            if cursor_start is not None and cursor_start > 0:
                params["startTime"] = cursor_start
            if cursor_end is not None and cursor_end > 0:
                params["endTime"] = cursor_end
            res = await self.request_readonly("GET", "/openApi/swap/v2/user/income", params)
            if not isinstance(res, list) or any(not isinstance(r, dict) for r in res):
                raise BingxApiError("Malformed BingX income history page")
            valid_rows = res
            if not valid_rows:
                break

            new_cnt = 0
            ts_list: list[int] = []
            for r in valid_rows:
                ik = str(r.get("tranId") or f"{r.get('time')}_{r.get('incomeType')}_{r.get('income')}_{r.get('symbol')}")
                if ik not in merged:
                    merged[ik] = r
                    new_cnt += 1
                rts = parse_bingx_ts_ms(r.get("time"))
                if rts > 0:
                    ts_list.append(rts)

            if len(valid_rows) < page_limit:
                break
            if not new_cnt or not ts_list:
                self._history_read_warnings["income"] = "income: incomplete history (page did not advance)"
                break

            first_ts = parse_bingx_ts_ms(valid_rows[0].get("time"))
            last_ts = parse_bingx_ts_ms(valid_rows[-1].get("time"))
            min_ts = min(ts_list)
            max_ts = max(ts_list)
            if first_ts >= last_ts:
                next_end = min_ts if (cursor_end is None or min_ts < cursor_end) and min_ts < max_ts else (min_ts - 1)
                if next_end <= 0 or (since_ms > 0 and next_end < since_ms):
                    break
                cursor_end = next_end
            else:
                next_start = max_ts if (cursor_start is None or max_ts > cursor_start) and min_ts < max_ts else (max_ts + 1)
                cursor_start = next_start
        else:
            self._history_read_warnings["income"] = "income: incomplete history (page limit reached)"

        return list(merged.values())

    async def get_fills(
        self,
        *,
        since_ms: int = 0,
        max_windows: int = 53,
        max_empty_windows: int = 8,
        earliest_hint_ms: int = 0,
    ) -> list[dict[str, Any]]:
        history = FillHistory(self.request_readonly, self._clock_ms())
        await history.scan(since_ms, max_windows, max_empty_windows, earliest_hint_ms)
        rows = history.result()
        if history.gaps:
            raise IncompleteFills(rows, history.gaps)
        return rows

    async def get_spot_balances(self) -> list[dict[str, Any]]:
        res = await self.request_readonly("GET", "/openApi/spot/v1/account/balance")
        if isinstance(res, dict) and "balances" in res and isinstance(res["balances"], list):
            return [_validate_bingx_spot_item(r) for r in res["balances"]]
        if isinstance(res, list):
            return [_validate_bingx_spot_item(r) for r in res]
        raise BingxApiError("Malformed BingX spot balance payload")

    async def _stock_order_history(self, since_ms: int):
        end = self._clock_ms()
        windows = [(since_ms, end)]
        saturated = []
        while windows:
            lo, hi = windows.pop()
            params = {"pageIndex": 1, "pageSize": 100}
            if lo or hi != end:
                params.update(startTime=lo, endTime=hi)
            page_ends = set()
            received = 0
            while True:
                res = await self.request_readonly("GET", "/openApi/spot/v1/trade/historyOrders", params)
                orders = checked_rows(res.get("orders") if isinstance(res, dict) else res)
                for order in orders:
                    stamps = [parse_bingx_ts_ms(order.get(key)) for key in ("time", "updateTime")]
                    stamps = [stamp for stamp in stamps if stamp > 0]
                    if "startTime" in params and stamps and not any(lo <= stamp <= hi for stamp in stamps):
                        raise BingxApiError("Spot order history returned rows outside its requested time window")
                    yield order
                received += len(orders)
                total = int(res["total"]) if isinstance(res, dict) and res.get("total") is not None else None
                if not orders:
                    if total is not None and received < total:
                        raise BingxApiError("Spot order history ended before its reported total")
                    break
                more_pages = received < total if total is not None else len(orders) == params["pageSize"]
                last_page = params["pageIndex"] == 100
                capped = (total is not None and total >= 10_000) or (last_page and more_pages)
                if capped and lo < hi:
                    # Inclusive milliseconds partition exactly, including orders at the midpoint.
                    mid = (lo + hi) // 2
                    windows.extend(((lo, mid), (mid + 1, hi)))
                    break
                if last_page and capped:
                    saturated.append(hi)
                if last_page or not more_pages:
                    break
                next_cursor(orders[-1].get("orderId"), page_ends)
                params["pageIndex"] += 1
        if saturated:
            raise BingxApiError(f"Spot order discovery reached 10,000 orders at a single millisecond: {saturated}")

    async def _stock_pairs_traded(self, since_ms):
        seen_pairs = set()
        open_error = None
        try:
            open_orders = await self.request_readonly("GET", "/openApi/spot/v1/trade/openOrders")
            for order in checked_rows(open_orders.get("orders") if isinstance(open_orders, dict) else open_orders):
                symbol = order.get("symbol")
                if stock_pair("BINGX", symbol) and symbol not in seen_pairs:
                    seen_pairs.add(symbol)
                    yield symbol
        except (BingxApiError, httpx.HTTPError, ValueError) as exc:
            open_error = exc
        async for order in self._stock_order_history(since_ms):
            symbol = order.get("symbol")
            if stock_pair("BINGX", symbol) and symbol not in seen_pairs:
                seen_pairs.add(symbol)
                yield symbol
        if open_error:
            raise open_error

    async def iter_stock_fills(self, since_ms: int):
        async for symbol in self._stock_pairs_traded(since_ms):
            base, quote = symbol.upper().split("-")
            params = {"symbol": symbol, "limit": 1000, "fromId": 1}
            if since_ms:
                params.update(startTime=since_ms, endTime=self._clock_ms())
            while True:
                res = await self.request_readonly("GET", "/openApi/spot/v1/trade/myTrades", params)
                batch = checked_rows(res.get("fills") if isinstance(res, dict) else None)
                for row in batch:
                    buyer = row.get("isBuyer")
                    if row.get("symbol") != symbol or not isinstance(buyer, bool):
                        continue
                    yield {
                        "symbol": base, "quote_asset": quote, "trade_id": row.get("id"),
                        "time_ms": row.get("time"), "side": "buy" if buyer else "sell",
                        "qty": row.get("qty"), "price": row.get("price"), "quote_amount": row.get("quoteQty"),
                        "fee": row.get("commission"), "fee_asset": row.get("commissionAsset"),
                    }
                if len(batch) < params["limit"]:
                    break
                next_id = max(int(row["id"]) for row in batch) + 1
                if next_id <= params["fromId"]:
                    raise BingxApiError("Spot fill cursor did not advance")
                params["fromId"] = next_id

    async def get_spot_tickers(self) -> dict[str, float]:
        res = await self.request_readonly("GET", "/openApi/spot/v1/ticker/price", signed=False)
        prices: dict[str, float] = {}
        rows = res if isinstance(res, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper().replace("_", "-")
            trades = row.get("trades")
            raw_px = (
                trades[0].get("price")
                if isinstance(trades, list) and trades and isinstance(trades[0], dict)
                else row.get("price")
            )
            for q in ("-USDT", "-USDC"):
                if sym.endswith(q) and len(sym) > len(q):
                    base = sym[: -len(q)]
                    try:
                        px = float(raw_px or 0.0)
                        if px > 0:
                            prices[base] = px
                    except (TypeError, ValueError):
                        pass
                    break
        return prices

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        try:
            rows = await self.request_readonly("GET", "/openApi/market/his/v1/kline", {
                "symbol": f"{asset}-USDT", "interval": "1m", "startTime": open_ms,
                "endTime": open_ms + 59_999, "limit": 1,
            }, signed=False)
        except ValueError:
            return None
        if isinstance(rows, list):
            for candle in rows:
                if (isinstance(candle, list) and len(candle) >= 7
                        and str(candle[0]) == str(open_ms) and str(candle[6]) == str(open_ms + 59_999)):
                    return str(candle[4])
        return None

    async def _fetch_capital_history(
        self,
        v1_path: str,
        v3_path: str,
        *,
        id_keys: tuple[str, ...],
        ts_keys: tuple[str, ...],
        since_ms: int = 0,
        max_windows: int = 4,
        page_limit: int = 200,
        max_pages_per_window: int = 20,
    ) -> list[dict[str, Any]]:
        now_ms = self._clock_ms()
        ninety_days_ms = 90 * 86_400_000 - 60_000
        merged: dict[str, dict[str, Any]] = {}
        active_path = v1_path
        stream = "deposits" if "deposit" in v1_path else "withdrawals"
        w_end = now_ms

        if since_ms > 0:
            span = max(0, now_ms - since_ms)
            win_cap = min(max(1, int(max_windows)), max(1, int(span // ninety_days_ms) + 1))
        else:
            win_cap = max(1, int(max_windows))

        abort_windows = False
        for _ in range(win_cap):
            if since_ms > 0 and w_end < since_ms:
                break
            w_start = max(since_ms, w_end - ninety_days_ms) if since_ms > 0 else max(0, w_end - ninety_days_ms)
            offset = 0
            for _page_idx in range(max(1, int(max_pages_per_window))):
                params: dict[str, Any] = {
                    "limit": page_limit,
                    "offset": offset,
                    "startTime": w_start,
                    "endTime": w_end,
                }
                try:
                    res = await self.request_readonly("GET", active_path, params)
                except BingxApiError as exc:
                    err_low = str(exc).lower()
                    if active_path == v1_path and ("http 404" in err_low or "not found" in err_low):
                        active_path = v3_path
                        res = await self.request_readonly("GET", active_path, params)
                    else:
                        raise

                valid_rows = res.get("list") if isinstance(res, dict) else res
                if not isinstance(valid_rows, list) or any(
                    not isinstance(row, dict) or not isinstance(row.get("coin"), str)
                    or not row["coin"].strip() or bingx_number(row.get("amount")) is None
                    or any(bingx_number(row[key]) is None for key in ("transactionFee", "fee") if row.get(key) not in (None, ""))
                    for row in valid_rows
                ):
                    raise BingxApiError("Malformed BingX capital history page")
                if not valid_rows:
                    break

                page_new = 0
                in_bounds = False
                for r in valid_rows:
                    rid = ""
                    for k in id_keys:
                        if r.get(k) not in (None, ""):
                            rid = str(r[k])
                            break
                    rts = 0
                    for tk in ts_keys:
                        rts = parse_bingx_ts_ms(r.get(tk))
                        if rts > 0:
                            break
                    if not rid:
                        rid = f"{rts}_{r.get('coin')}_{r.get('amount')}_{r.get('address') or ''}"
                    if rid not in merged:
                        merged[rid] = r
                        page_new += 1
                    if rts == 0 or (w_start - 86_400_000 <= rts <= w_end + 86_400_000):
                        in_bounds = True

                if page_new == 0:
                    if len(valid_rows) >= page_limit or not in_bounds:
                        self._history_read_warnings[stream] = f"{stream}: incomplete history (page did not advance)"
                    if not in_bounds:
                        abort_windows = True
                    break
                if len(valid_rows) < page_limit:
                    break
                offset += page_limit
            else:
                self._history_read_warnings[stream] = f"{stream}: incomplete history (page limit reached)"

            if abort_windows or w_start <= 0 or (since_ms > 0 and w_start <= since_ms):
                break
            w_end = w_start - 1

        return list(merged.values())

    async def get_deposits(self, *, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._fetch_capital_history(
            "/openApi/wallets/v1/capital/deposit/hisrec",
            "/openApi/api/v3/capital/deposit/hisrec",
            id_keys=("txId", "id"),
            ts_keys=("insertTime", "createTime", "time"),
            since_ms=since_ms,
        )

    async def get_withdrawals(self, *, since_ms: int = 0) -> list[dict[str, Any]]:
        return await self._fetch_capital_history(
            "/openApi/wallets/v1/capital/withdraw/history",
            "/openApi/api/v3/capital/withdraw/history",
            id_keys=("id", "txId"),
            ts_keys=("applyTime", "completeTime", "time"),
            since_ms=since_ms,
        )

    async def get_commission_rate(self) -> dict[str, Any]:
        res = await self.request_readonly("GET", "/openApi/swap/v2/user/commissionRate")
        if isinstance(res, dict) and isinstance(res.get("commission"), dict):
            return res["commission"]
        return res if isinstance(res, dict) else {}

    async def fetch_full_snapshot(self, *, since_ms: int = 0) -> dict[str, Any]:
        warnings: list[str] = []
        self._history_read_warnings.clear()
        failed_fields: list[str] = []
        swap_balances = await self.get_swap_balance()

        def _is_fatal(exc: Exception) -> bool:
            msg_low = str(exc).lower()
            return (
                isinstance(exc, httpx.TransportError)
                or "http 5" in msg_low
                or "http 429" in msg_low
                or "code=429" in msg_low
                or "code=100400" in msg_low
                or "code=100410" in msg_low
                or "code=100500" in msg_low
                or "100410" in msg_low
                or "100500" in msg_low
                or "rate limit" in msg_low
                or "too many" in msg_low
                or "busy" in msg_low
                or "timeout" in msg_low
                or "parameter" in msg_low
            )

        _opt = optional_reader(_is_fatal, warnings, failed_fields)

        positions = await _opt("positions", self.get_positions(), [])
        income = await _opt("income", self.get_income(since_ms=since_ms), [])
        spot_balances = await _opt("spot_balances", self.get_spot_balances(), [])
        wealth = {}
        if "spot_balances" not in failed_fields:
            wealth = await read_wealth(self, warnings)
            if wealth["earn_total_usd"] or wealth["earn_balances"]:
                # Do not mix a pre-subscription spot balance with a post-subscription position.
                confirmed = await self.get_spot_balances()
                if {r["asset"]: bingx_spot_quantity(r) for r in confirmed} != {
                    r["asset"]: bingx_spot_quantity(r) for r in spot_balances
                }:
                    raise BingxApiError("BingX spot balance changed while reading Wealth. Retry on next sync.")
        else:
            failed_fields.extend(["earn_balances", "earn_total_usd"])
        tickers = await _opt("tickers", self.get_spot_tickers(), {})
        deposits = await _opt("deposits", self.get_deposits(since_ms=since_ms), [])
        withdrawals = await _opt("withdrawals", self.get_withdrawals(since_ms=since_ms), [])

        hint_candidates: list[int] = []
        for inc_row in income:
            if isinstance(inc_row, dict):
                ts_i = parse_bingx_ts_ms(inc_row.get("time"))
                if ts_i > 0:
                    hint_candidates.append(ts_i)
        for dep_row in deposits:
            if isinstance(dep_row, dict):
                ts_d = parse_bingx_ts_ms(dep_row.get("insertTime") or dep_row.get("createTime") or dep_row.get("time"))
                if ts_d > 0:
                    hint_candidates.append(ts_d)
        for wd_row in withdrawals:
            if isinstance(wd_row, dict):
                ts_w = parse_bingx_ts_ms(wd_row.get("applyTime") or wd_row.get("completeTime") or wd_row.get("time"))
                if ts_w > 0:
                    hint_candidates.append(ts_w)
        earliest_hint_ms = min(hint_candidates) if hint_candidates else 0

        commission = await _opt("commission", self.get_commission_rate(), {})
        fill_gaps = []
        try:
            fills = await self.get_fills(since_ms=since_ms, earliest_hint_ms=earliest_hint_ms, max_empty_windows=14)
        except IncompleteFills as exc:
            fills, fill_gaps = exc.rows, exc.gaps
            warnings.extend(gap["warning"] for gap in fill_gaps)

        warnings.extend(self._history_read_warnings.values())
        out_snap: dict[str, Any] = {
            "venue_id": "bingx",
            "swap_balances": swap_balances,
            "positions": positions,
            "income": income,
            "fills": fills,
            "_fills_scan_version": 1,
            "_fills_gaps": fill_gaps,
            "spot_balances": spot_balances,
            **wealth,
            "tickers": tickers,
            "deposits": deposits,
            "withdrawals": withdrawals,
            "commission": commission,
            "warnings": warnings,
        }
        if failed_fields:
            out_snap["_failed_fields"] = failed_fields
        return out_snap
