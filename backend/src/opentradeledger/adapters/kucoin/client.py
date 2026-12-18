"""Strictly GET-only KuCoin Spot & Futures v2 signed REST client and per-leg trade normalizer.

Signature specification (KuCoin API Key v2):
  str_to_sign = timestamp_ms + "GET" + endpoint_with_query
  KC-API-SIGN = Base64(HMAC-SHA256(str_to_sign, api_secret))
  KC-API-PASSPHRASE = Base64(HMAC-SHA256(passphrase, api_secret))
  KC-API-KEY-VERSION = "2"
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.earn import earn_totals
from opentradeledger.adapters.kucoin.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.kucoin.executions import (
    normalize_kucoin_closed_trades as normalize_kucoin_closed_trades,
)
from opentradeledger.adapters.kucoin.records import (
    KucoinApiError,
    _kucoin_ts_ms,
    kucoin_futures_equity,
    kucoin_position_unique_key,
    kucoin_spot_balance,
)
from opentradeledger.adapters.kucoin.records import normalize_kucoin_symbol as normalize_kucoin_symbol
from opentradeledger.adapters.read_transport import optional_reader
from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.security.readonly_guard import assert_readonly_request

KUCOIN_ALLOWED_GET_PATHS: tuple[str, ...] = (
    "/api/v1/earn/hold-assets",
    "/api/ua/v2/user/sub-account-list",
    "/api/ua/v2/sub-account/balance",
    "/api/v2/sub/user",
    "/api/v1/accounts/ledgers",
    "/api/v1/hf/accounts/ledgers",
    "/api/v1/hf/fills",
    "/api/v1/user/api-key",
    "/api/v1/user-info",
    "/api/v2/user-info",
    "/api/v1/sub/user",
    "/api/v1/accounts",
    "/api/v1/market/allTickers",
    "/api/v1/deposits",
    "/api/v1/withdrawals",
    "/api/v1/account-overview",
    "/api/v1/positions",
    "/api/v1/history-positions",
    "/api/v1/fills",
    "/api/v1/transaction-history",
    "/api/v1/base-fee",
    "/api/v1/contracts/active",
)


def sign_kucoin_get(timestamp_ms: str, path_with_query: str, api_secret: str) -> str:
    msg = f"{timestamp_ms}GET{path_with_query}".encode("utf-8")
    digest = hmac.new(api_secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def sign_kucoin_passphrase(passphrase: str, api_secret: str) -> str:
    digest = hmac.new(api_secret.encode("utf-8"), passphrase.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


class KucoinReadOnlyClient:
    """Strictly GET-only signed client for KuCoin Spot (`api.kucoin.com`) & Futures (`api-futures.kucoin.com`)."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        passphrase: str,
        spot_base_url: str = "https://api.kucoin.com",
        futures_base_url: str = "https://api-futures.kucoin.com",
        key_version: str = "2",
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.key_version = str(key_version or "2")
        self.spot_base_url = spot_base_url.rstrip("/")
        self.futures_base_url = futures_base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=6.0))
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def build_headers(
        self,
        path_with_query: str,
        timestamp_ms: Optional[str] = None,
        *,
        key_version: Optional[str] = None,
    ) -> dict[str, str]:
        ts = timestamp_ms or str(self._clock_ms())
        ver = str(key_version or self.key_version or "2")
        return {
            "KC-API-KEY": self.api_key,
            "KC-API-SIGN": sign_kucoin_get(ts, path_with_query, self.api_secret),
            "KC-API-TIMESTAMP": ts,
            "KC-API-PASSPHRASE": sign_kucoin_passphrase(self.passphrase, self.api_secret),
            "KC-API-KEY-VERSION": ver,
            "Content-Type": "application/json",
        }

    async def request_readonly(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        *,
        futures: bool = False,
        signed: bool = True,
    ) -> Any:
        assert_readonly_request(method, path, KUCOIN_ALLOWED_GET_PATHS)
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
        qs = urlencode(sorted(clean_params.items())) if clean_params else ""
        path_with_query = f"{path}?{qs}" if qs else path
        base = self.futures_base_url if futures else self.spot_base_url
        headers = self.build_headers(path_with_query) if signed else {"Accept": "application/json"}
        resp = await self._client.get(f"{base}{path_with_query}", headers=headers)
        payload: Any = None
        try:
            payload = resp.json()
        except Exception:
            payload = None

        code_str = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        if signed and code_str == "400009":
            alt_ver = "3" if self.key_version == "2" else "2"
            alt_headers = self.build_headers(path_with_query, key_version=alt_ver)
            resp2 = await self._client.get(f"{base}{path_with_query}", headers=alt_headers)
            payload2: Any = None
            try:
                payload2 = resp2.json()
            except Exception:
                payload2 = None
            if resp2.status_code < 400 and isinstance(payload2, dict) and str(payload2.get("code") or "") == "200000":
                self.key_version = alt_ver
                return payload2.get("data")
            if resp2.status_code >= 400:
                raise KucoinApiError(f"KuCoin GET {path} HTTP {resp2.status_code}: {resp2.text[:240]}")
            if isinstance(payload2, dict):
                raise KucoinApiError(f"KuCoin GET {path} code={payload2.get('code')}: {payload2.get('msg', '')}")
            raise KucoinApiError(f"KuCoin GET {path} unexpected response after key-version retry")

        if resp.status_code >= 400:
            raise KucoinApiError(f"KuCoin GET {path} HTTP {resp.status_code}: {resp.text[:240]}")
        if not isinstance(payload, dict):
            raise KucoinApiError(f"KuCoin GET {path} unexpected payload type: {type(payload).__name__}")
        if code_str != "200000":
            raise KucoinApiError(f"KuCoin GET {path} code={payload.get('code')}: {payload.get('msg', '')}")
        return payload.get("data")

    async def get_api_key_info(self) -> dict[str, Any]:
        res = await self.request_readonly("GET", "/api/v1/user/api-key", futures=False)
        if isinstance(res, dict):
            return res
        if isinstance(res, list) and res and isinstance(res[0], dict):
            return res[0]
        return {}

    async def get_user_info(self) -> dict[str, Any]:
        res = await self.request_readonly("GET", "/api/v2/user-info", futures=False)
        return res if isinstance(res, dict) else {}

    async def get_spot_accounts(self) -> list[dict[str, Any]]:
        res = await self.request_readonly("GET", "/api/v1/accounts", futures=False)
        if not isinstance(res, list):
            raise KucoinApiError("Malformed KuCoin spot accounts payload")
        out: list[dict[str, Any]] = []
        for r in res:
            if (
                not isinstance(r, dict)
                or not isinstance(r.get("currency"), str)
                or not r["currency"].strip()
            ):
                raise KucoinApiError("Malformed KuCoin spot accounts payload")
            kucoin_spot_balance(r)
            out.append(r)
        return out

    async def get_futures_overview(self, currency: str = "USDT") -> dict[str, Any]:
        res = await self.request_readonly("GET", "/api/v1/account-overview", {"currency": currency}, futures=True)
        if not isinstance(res, dict):
            raise KucoinApiError("Malformed KuCoin futures overview payload")
        kucoin_futures_equity(res)
        return res

    async def get_positions(self) -> list[dict[str, Any]]:
        res = await self.request_readonly("GET", "/api/v1/positions", futures=True)
        return res if isinstance(res, list) else []

    async def get_history_positions(
        self,
        *,
        since_ms: int = 0,
        page_limit: int = 25,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        dedup: dict[str, dict[str, Any]] = {}
        max_p = max(1, int(page_limit))
        truncated = False
        now_ms = self._clock_ms()
        window_ms = 7 * 86_400_000
        if since_ms > 0:
            eff_now = max(int(since_ms), int(now_ms))
            lower_bound = int(since_ms)
            max_windows = max(1, min(53, int((eff_now - lower_bound) // window_ms) + 2))
        else:
            eff_now = max(0, int(now_ms))
            lower_bound = max(0, eff_now - 91 * 86_400_000)
            max_windows = 13

        w_to = eff_now
        abort_windows = False
        for win_idx in range(max_windows):
            if abort_windows or w_to < lower_bound:
                break
            w_from = max(lower_bound, w_to - window_ms)
            saw_older_than_win0 = False

            for page in range(1, max_p + 1):
                res = await self.request_readonly(
                    "GET",
                    "/api/v1/history-positions",
                    {"from": w_from, "to": w_to, "limit": 250, "pageId": page},
                    futures=True,
                )
                items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
                if not isinstance(items, list) or not items:
                    break
                valid_rows = [r for r in items if isinstance(r, dict)]
                if not valid_rows:
                    break
                new_cnt = 0
                row_ts_list: list[int] = []
                for idx, r in enumerate(valid_rows):
                    pk = kucoin_position_unique_key(r, fallback_idx=idx)
                    if pk not in dedup:
                        dedup[pk] = r
                        new_cnt += 1
                    rts = _kucoin_ts_ms(r.get("closeTime") or r.get("closeTimestamp") or r.get("updatedAt"))
                    if rts > 0:
                        row_ts_list.append(rts)

                if win_idx == 0 and any(0 < rts < w_from - 60_000 for rts in row_ts_list):
                    saw_older_than_win0 = True
                if (
                    win_idx >= 1
                    and page == 1
                    and new_cnt == 0
                    and (not row_ts_list or all(rts < w_from - 60_000 or rts > w_to + 60_000 for rts in row_ts_list))
                ):
                    abort_windows = True
                    break
                if new_cnt == 0:
                    break
                if isinstance(res, dict):
                    if res.get("hasMore") is False:
                        break
                    if res.get("totalPage") is not None and page >= int(res.get("totalPage") or 1):
                        break
                    if res.get("totalPage") is None and res.get("hasMore") is None and len(valid_rows) < 250:
                        break
                elif len(valid_rows) < 250:
                    break

                if page == max_p:
                    truncated = True

            if saw_older_than_win0 or w_from <= lower_bound:
                break
            w_to = w_from

        if truncated and warnings_out is not None:
            warnings_out.append(
                f"KuCoin history-positions reached {max_p}-page pagination cap; older positions may be truncated."
            )
        return list(dedup.values())

    async def get_futures_fills(
        self,
        *,
        since_ms: int = 0,
        max_pages: int = 20,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        now = self._clock_ms()
        current = datetime.fromtimestamp(now / 1000, timezone.utc)
        month_index = current.year * 12 + current.month - 1 - 3
        year, month_zero = divmod(month_index, 12)
        month = month_zero + 1
        retained_from = current.replace(year=year, month=month, day=min(current.day, calendar.monthrange(year, month)[1]))
        earliest = max(int(retained_from.timestamp() * 1000), int(since_ms), 0)
        week = 7 * 86_400_000
        # Newest first. Both endpoints are inclusive, and a lone startAt selects only 24 hours.
        windows = [(max(earliest, end - week + 1), end) for end in range(now, earliest - 1, -week)]
        windows.reverse()
        dedup: dict[str, dict[str, Any]] = {}
        page_cap = max(1, int(max_pages))
        while windows:
            start, end = windows.pop()
            seen_on_window: set[str] = set()
            for page in range(1, page_cap + 1):
                params = {"startAt": start, "endAt": end, "pageSize": 100, "currentPage": page}
                res = await self.request_readonly("GET", "/api/v1/fills", params, futures=True)
                items = res.get("items") if isinstance(res, dict) else res
                if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
                    raise KucoinApiError("Malformed KuCoin futures fills payload")
                total_pages = res.get("totalPage") if isinstance(res, dict) else None
                if not items:
                    if total_pages is not None and page < int(total_pages) and warnings_out is not None:
                        warnings_out.append(f"KuCoin futures fills returned an empty page before the last page in [{start}, {end}].")
                    break
                indexed = {kucoin_fill_key(row): row for row in items}
                dedup.update(indexed)
                if not indexed.keys() - seen_on_window:
                    if warnings_out is not None:
                        warnings_out.append(f"KuCoin futures fills repeated a page in [{start}, {end}]; coverage is incomplete.")
                    break
                has_more = page < int(total_pages) if total_pages is not None else len(items) >= 100
                if not has_more:
                    break
                seen_on_window.update(indexed)
                if page == page_cap or (total_pages is not None and int(total_pages) > page_cap):
                    if start < end and all(start <= _kucoin_ts_ms(r.get("createdAt") or r.get("tradeTime")) <= end for r in items):
                        middle = (start + end) // 2
                        windows.extend(((start, middle), (middle + 1, end)))
                    elif page < page_cap:
                        continue
                    elif warnings_out is not None:
                        warnings_out.append(f"KuCoin futures fills reached {page_cap}-page limit in [{start}, {end}].")
                    break
        return list(dedup.values())

    async def get_futures_transactions(
        self,
        *,
        since_ms: int = 0,
        max_pages: int = 20,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        dedup: dict[str, dict[str, Any]] = {}
        max_p = max(1, int(max_pages))
        next_offset: Optional[int] = None
        truncated = False

        for page in range(1, max_p + 1):
            params: dict[str, Any] = {"currency": "USDT", "maxCount": 100}
            if since_ms > 0:
                params["startAt"] = since_ms
            if next_offset is not None:
                params["offset"] = next_offset
            res = await self.request_readonly("GET", "/api/v1/transaction-history", params, futures=True)
            items = res.get("dataList") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            valid_rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
            if not valid_rows:
                break

            new_cnt = 0
            offsets: list[int] = []
            for r in valid_rows:
                raw_off = r.get("offset")
                if raw_off not in (None, ""):
                    try:
                        offsets.append(int(raw_off))
                    except (TypeError, ValueError):
                        pass
                tk = str(raw_off if raw_off not in (None, "") else f"{r.get('time')}_{r.get('type')}_{r.get('amount')}")
                if tk not in dedup:
                    dedup[tk] = r
                    new_cnt += 1

            if new_cnt == 0:
                break
            has_more = res.get("hasMore") if isinstance(res, dict) else None
            if has_more is False:
                break
            if has_more is not True and len(valid_rows) < 100:
                break
            if not offsets:
                break
            if page == max_p:
                truncated = True
                break

            min_off = min(offsets)
            next_offset = min_off if (next_offset is None or min_off < next_offset) else (next_offset - 1)

        if truncated and warnings_out is not None:
            warnings_out.append(
                f"KuCoin transaction-history reached {max_p}-page pagination cap; older transactions may be truncated."
            )
        return list(dedup.values())

    async def _fetch_spot_cashflows(
        self,
        path: str,
        *,
        id_keys: tuple[str, ...],
        max_pages: int = 10,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        dedup: dict[str, dict[str, Any]] = {}
        max_p = max(1, int(max_pages))
        truncated = False
        for page in range(1, max_p + 1):
            res = await self.request_readonly(
                "GET",
                path,
                {"status": "SUCCESS", "pageSize": 100, "currentPage": page},
                futures=False,
            )
            items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            valid_rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
            if not valid_rows:
                break

            new_cnt = 0
            for r in valid_rows:
                rk = ""
                for k in id_keys:
                    if r.get(k) not in (None, ""):
                        rk = str(r[k])
                        break
                if not rk:
                    rk = f"{r.get('createdAt')}_{r.get('amount')}_{r.get('currency')}"
                if rk not in dedup:
                    dedup[rk] = r
                    new_cnt += 1

            if new_cnt == 0:
                break
            if isinstance(res, dict) and res.get("totalPage") is not None:
                if page >= int(res.get("totalPage") or 1):
                    break
            elif len(valid_rows) < 100:
                break

            if page == max_p:
                truncated = True

        if truncated and warnings_out is not None:
            warnings_out.append(f"KuCoin {path} reached {max_p}-page pagination cap.")
        return list(dedup.values())

    async def get_deposits(self, *, max_pages: int = 10, warnings_out: Optional[list[str]] = None) -> list[dict[str, Any]]:
        return await self._fetch_spot_cashflows(
            "/api/v1/deposits",
            id_keys=("walletTxId", "id"),
            max_pages=max_pages,
            warnings_out=warnings_out,
        )

    async def get_withdrawals(self, *, max_pages: int = 10, warnings_out: Optional[list[str]] = None) -> list[dict[str, Any]]:
        return await self._fetch_spot_cashflows(
            "/api/v1/withdrawals",
            id_keys=("id", "walletTxId"),
            max_pages=max_pages,
            warnings_out=warnings_out,
        )

    async def _stock_pairs_traded(self, since_ms):
        end = self._clock_ms()
        # The HF ledger identifies fully exited markets as well as current holdings.
        params = {"bizType": "TRADE_EXCHANGE", "startAt": max(since_ms, end - 7 * 86_400_000 + 60_000),
                  "endAt": end, "limit": 100}
        seen_ids, seen_pairs = set(), set()
        while True:
            batch = checked_rows(await self.request_readonly("GET", "/api/v1/hf/accounts/ledgers", params))
            for row in batch:
                context = row.get("context")
                if isinstance(context, str):
                    context = json.loads(context or "{}")
                symbol = context.get("symbol") if isinstance(context, dict) else None
                if stock_pair("KUCOIN", symbol) and symbol not in seen_pairs:
                    seen_pairs.add(symbol)
                    yield symbol
            if len(batch) < params["limit"]:
                return
            params["lastId"] = next_cursor(batch[-1].get("id"), seen_ids)

    async def iter_stock_fills(self, since_ms: int):
        async for symbol in self._stock_pairs_traded(since_ms):
            base, quote = symbol.upper().split("-")
            params = {"symbol": symbol, "limit": 100}
            if since_ms:
                params["startAt"] = max(since_ms, self._clock_ms() - 7 * 86_400_000 + 60_000)
                params["endAt"] = self._clock_ms()
            seen = set()
            while True:
                res = await self.request_readonly("GET", "/api/v1/hf/fills", params)
                batch = checked_rows(res.get("items") if isinstance(res, dict) else None)
                for row in batch:
                    if row.get("symbol") != symbol or row.get("tradeType", "TRADE") != "TRADE":
                        continue
                    yield {
                        "symbol": base, "quote_asset": quote, "trade_id": row.get("id") or row.get("tradeId"),
                        "time_ms": row.get("createdAt"), "side": row.get("side"), "qty": row.get("size"),
                        "price": row.get("price"), "quote_amount": row.get("funds"),
                        "fee": row.get("fee"), "fee_asset": row.get("feeCurrency"),
                    }
                if len(batch) < params["limit"]:
                    break
                params["lastId"] = next_cursor(res.get("lastId"), seen)

    async def get_spot_tickers(self) -> dict[str, float]:
        res = await self.request_readonly("GET", "/api/v1/market/allTickers", futures=False, signed=False)
        prices: dict[str, float] = {}
        ticker_list = res.get("ticker") if isinstance(res, dict) else []
        for row in ticker_list or []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            for quote in ("-USDT", "-USDC"):
                if sym.endswith(quote) and len(sym) > len(quote):
                    base = sym[: -len(quote)]
                    try:
                        px = float(row.get("last") or 0.0)
                        if px > 0:
                            prices[base] = px
                    except (TypeError, ValueError):
                        pass
                    break
        return prices

    async def get_base_fee(self) -> dict[str, Any]:
        res = await self.request_readonly("GET", "/api/v1/base-fee", futures=False)
        return res if isinstance(res, dict) else {}

    async def get_earn_balances(self) -> dict[str, str]:
        rows = []
        page = 1
        while True:
            data = await self.request_readonly(
                "GET", "/api/v1/earn/hold-assets", {"currentPage": page, "pageSize": 50}, futures=False,
            )
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ValueError("Invalid KuCoin Earn page")
            if int(data.get("currentPage", page)) != page:
                raise ValueError("Repeated KuCoin Earn page")
            rows.extend(data["items"])
            if page >= int(data.get("totalPage", 1)):
                return earn_totals(rows, "currency", "holdAmount", identity="orderId")
            if not data["items"]:
                raise ValueError("Incomplete KuCoin Earn page")
            page += 1

    async def fetch_full_snapshot(self, *, since_ms: int = 0) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []

        def _is_fatal(exc: Exception) -> bool:
            msg_low = str(exc).lower()
            return (
                isinstance(exc, httpx.TransportError)
                or "http 5" in msg_low
                or "http 429" in msg_low
                or "code=400009" in msg_low
                or "parameter" in msg_low
            )

        spot_accounts: list[dict[str, Any]] = []
        futures_overview: dict[str, Any] = {}
        try:
            spot_accounts = await self.get_spot_accounts()
        except Exception as spot_exc:
            if _is_fatal(spot_exc):
                raise
            warnings.append(f"spot_accounts: {spot_exc}")
            failed_fields.append("spot_accounts")
        try:
            futures_overview = await self.get_futures_overview("USDT")
        except Exception as fut_exc:
            if _is_fatal(fut_exc) or "spot_accounts" in failed_fields:
                raise fut_exc
            warnings.append(f"futures_overview: {fut_exc}")
            failed_fields.append("futures_overview")

        _opt = optional_reader(_is_fatal, warnings, failed_fields)

        positions = await _opt("positions", self.get_positions(), [])
        history_positions = await _opt(
            "history_positions",
            self.get_history_positions(since_ms=since_ms, warnings_out=warnings),
            [],
        )
        fills = await _opt("fills", self.get_futures_fills(since_ms=since_ms, warnings_out=warnings), [])
        tx_history = await _opt(
            "tx_history",
            self.get_futures_transactions(since_ms=since_ms, warnings_out=warnings),
            [],
        )
        deposits = await _opt("deposits", self.get_deposits(warnings_out=warnings), [])
        withdrawals = await _opt("withdrawals", self.get_withdrawals(warnings_out=warnings), [])
        earn = await _opt("earn_positions", self.get_earn_balances(), {})
        tickers = await _opt("tickers", self.get_spot_tickers(), {})
        base_fee = await _opt("base_fee", self.get_base_fee(), {})

        out_snap: dict[str, Any] = {
            "venue_id": "kucoin",
            "earn_balances": earn,
            "spot_accounts": spot_accounts,
            "futures_overview": futures_overview,
            "positions": positions,
            "history_positions": history_positions,
            "fills": fills,
            "tx_history": tx_history,
            "deposits": deposits,
            "withdrawals": withdrawals,
            "tickers": tickers,
            "base_fee": base_fee,
            "warnings": warnings,
        }
        if failed_fields:
            out_snap["_failed_fields"] = failed_fields
        return out_snap


def kucoin_fill_key(row: dict[str, Any]) -> str:
    trade_id = row.get("tradeId") or row.get("id")
    if trade_id:
        return str(trade_id)
    return str((row.get("orderId"), row.get("createdAt") or row.get("tradeTime"), row.get("price"), row.get("size")))
