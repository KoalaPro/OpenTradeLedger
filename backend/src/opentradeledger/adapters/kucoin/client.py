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
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import math
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, project_live_reduction, usd_fee
from opentradeledger.core.rebate_evidence import snapshot_rebate_receipts
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
from opentradeledger.core.venue_primitives import dec, normalize_internal_record_to_public_trade, sum_fees

from opentradeledger.security.readonly_guard import assert_readonly_request

TZ_UTC8 = timezone(timedelta(hours=8))

KUCOIN_ALLOWED_GET_PATHS: tuple[str, ...] = (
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


class KucoinApiError(RuntimeError):
    """Raised when KuCoin returns code != '200000' or an HTTP error."""


def _is_valid_kucoin_num(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return math.isfinite(float(val))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return False
        try:
            return math.isfinite(float(s))
        except ValueError:
            return False
    return False


def kucoin_spot_balance(row: dict[str, Any]) -> float:
    for key in ("balance", "available", "holds"):
        if key in row and not _is_valid_kucoin_num(row[key]):
            raise KucoinApiError("Malformed KuCoin spot accounts payload")
    if "balance" in row:
        return float(row["balance"])
    if "available" in row and "holds" in row:
        return float(row["available"]) + float(row["holds"])
    raise KucoinApiError("Malformed KuCoin spot accounts payload: missing total or its components")


def kucoin_futures_equity(row: dict[str, Any]) -> float:
    for key in ("accountEquity", "marginBalance", "availableBalance"):
        if key in row and not _is_valid_kucoin_num(row[key]):
            raise KucoinApiError("Malformed KuCoin futures overview payload")
    if "accountEquity" in row:
        return float(row["accountEquity"])
    if "marginBalance" in row:
        return float(row["marginBalance"])
    raise KucoinApiError("Malformed KuCoin futures overview payload: missing total equity")


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


def sign_kucoin_get(timestamp_ms: str, path_with_query: str, api_secret: str) -> str:
    msg = f"{timestamp_ms}GET{path_with_query}".encode("utf-8")
    digest = hmac.new(api_secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def sign_kucoin_passphrase(passphrase: str, api_secret: str) -> str:
    digest = hmac.new(api_secret.encode("utf-8"), passphrase.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def normalize_kucoin_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace("-", "_")
    if s.startswith("XBT"):
        s = "BTC" + s[3:]
    if s.endswith("USDTM") and len(s) > 5:
        return f"{s[:-5]}_USDT"
    if s.endswith("USDCM") and len(s) > 5:
        return f"{s[:-5]}_USDC"
    if s.endswith("USDM") and len(s) > 4:
        return f"{s[:-4]}_USD"
    if "_" in s:
        return s
    for q in ("USDT", "USDC", "USD"):
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}_{q}"
    return s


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

        async def _opt(name: str, coro: Any, default: Any) -> Any:
            try:
                return await coro
            except Exception as exc:
                if _is_fatal(exc):
                    raise
                warnings.append(f"{name}: {exc}")
                failed_fields.append(name)
                return default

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
        tickers = await _opt("tickers", self.get_spot_tickers(), {})
        base_fee = await _opt("base_fee", self.get_base_fee(), {})

        out_snap: dict[str, Any] = {
            "venue_id": "kucoin",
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


def _kucoin_ts_ms(raw: Any) -> int:
    if raw in (None, ""):
        return 0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    if val > 1e15:
        return int(val // 1_000_000)
    if val > 1e10:
        return int(val)
    return int(round(val * 1000.0))


def kucoin_position_unique_key(r: dict[str, Any], *, fallback_idx: int = 0) -> str:
    cid = r.get("closeId") or r.get("id")
    if cid not in (None, ""):
        return str(cid)
    ct = r.get("closeTime") or r.get("closeTimestamp") or r.get("updatedAt")
    ot = r.get("openTime") or r.get("openTimestamp") or r.get("createdAt")
    pid = r.get("positionId") or ""
    sym = r.get("symbol") or ""
    if pid or ct or ot:
        return f"{pid}_{ct}_{ot}_{sym}"
    return f"pos_{sym}_{fallback_idx}"


def _kucoin_fill_contracts(fill: dict[str, Any]) -> Decimal:
    return abs(dec(fill.get("size") or fill.get("qty")))


def _kucoin_fee(fill: dict[str, Any]) -> float | None:
    linear = str(fill.get("symbol") or "").upper().endswith(("USDTM", "USDCM"))
    return usd_fee(fill.get("fee"), fill.get("feeCurrency") or ("USDT" if linear else ""))


def _kucoin_event(
    fill: dict[str, Any], open_side: str, linear_symbol: bool, multiplier: float, gross: float | None = None,
) -> dict[str, Any]:
    count = abs(float(fill.get("size") or fill.get("qty") or 0))
    fee = _kucoin_fee(fill)
    return event_fill(
        _kucoin_ts_ms(fill.get("createdAt") or fill.get("tradeTime")), count * multiplier if multiplier else count,
        fill.get("price"), str(fill.get("side") or "").lower() == open_side, fee, str(fill.get("orderId") or ""),
        gross=gross, qty_unit="base" if multiplier else "contracts", role=str(fill.get("liquidity") or ""),
        linear_cost_basis=linear_symbol,
    )


def _allocate_kucoin_wallet_rebates(records: list[dict[str, Any]], wallet_rebates: Decimal) -> None:
    weights = []
    for trade in records:
        legs = (trade["entry_leg"], trade["exit_leg"])
        paid = sum((max(Decimal(0), dec(leg["gross_fee_usd"])) for leg in legs), Decimal(0))
        if not all(leg["fee_known"] for leg in legs):
            paid = max(Decimal(0), dec(trade["total_fee_usd"])) if trade["total_fee_known"] else Decimal(0)
        weights.append(paid)
    total = sum(weights, Decimal(0))
    if total <= 0:
        return
    rate = min(Decimal("0.95"), wallet_rebates / total)
    for trade, paid in zip(records, weights):
        if paid <= 0:
            continue
        allocated = paid * rate
        trade.update(rebate_basis="account_allocation", account_allocated_rebate_usd=float(allocated),
                     total_rebate_usd=float(allocated), rebate_status="SETTLED",
                     net_fee_usd=float(dec(trade["total_fee_usd"]) - allocated))
        if trade["net_pnl_known"]:
            trade["net_pnl_usd"] = round(float(dec(trade["book_pnl_usd"]) + allocated), 4)
        # A parent-only fee cannot substantiate amounts on its two legs.
        legs = [trade["entry_leg"], trade["exit_leg"]]
        if not all(leg["fee_known"] for leg in legs):
            continue
        exits = trade["exit_batches"]
        for leg in legs:
            charge = dec(leg["gross_fee_usd"])
            share = max(Decimal(0), charge) * rate
            leg.update(rebate_usd=float(share), net_fee_usd=float(charge - share),
                       rebate_pct=round(float(rate * 100), 2) if share else 0,
                       rebate_status="SETTLED" if share else "NONE")
        # Net negative maker charges on one batch can reduce the exit leg's eligible cost.
        batch_paid = sum((max(Decimal(0), dec(b["gross_fee_usd"])) for b in exits), Decimal(0))
        exit_share = dec(trade["exit_leg"]["rebate_usd"])
        for batch in exits:
            if not batch["fee_known"] or batch_paid <= 0:
                continue
            charge = dec(batch["gross_fee_usd"])
            share = exit_share * max(Decimal(0), charge) / batch_paid
            net = charge - share
            batch.update(rebate_usd=float(share), net_fee_usd=float(net))
            if batch.get("gross_pnl_usd") is not None:
                batch["net_pnl_usd"] = round(float(dec(batch["gross_pnl_usd"]) - net), 4)


def normalize_kucoin_closed_trades(
    history_positions: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    tx_history: Optional[list[dict[str, Any]]] = None,
    *, positions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Normalizes KuCoin Futures closed positions with per-leg Maker/Taker fees, funding, and rebates."""
    fills_by_sym: dict[str, list[dict[str, Any]]] = {}
    fills_by_order: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seen_trade_ids: set[tuple[str, str]] = set()
    for f in fills:
        if not isinstance(f, dict):
            continue
        symbol = str(f.get("symbol") or "").upper()
        if not symbol:
            continue
        trade_id = f.get("tradeId") or f.get("id")
        if trade_id not in (None, ""):
            key = (symbol, str(trade_id))
            if key in seen_trade_ids:
                continue
            seen_trade_ids.add(key)
        fills_by_sym.setdefault(symbol, []).append(f)
        if f.get("orderId"):
            fills_by_order.setdefault((symbol, str(f["orderId"])), []).append(f)

    dedup_pos_map: dict[str, dict[str, Any]] = {}
    for idx_p, p in enumerate(history_positions):
        if isinstance(p, dict):
            pk = kucoin_position_unique_key(p, fallback_idx=idx_p)
            dedup_pos_map[pk] = p
    unique_positions = list(dedup_pos_map.values())

    records: list[dict[str, Any]] = []
    sorted_pos = sorted(
        unique_positions,
        key=lambda r: _kucoin_ts_ms(r.get("closeTime") or r.get("closeTimestamp") or r.get("updatedAt")),
    )

    parsed_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(sorted_pos):
        raw_sym = str(row.get("symbol") or "").upper()
        if not raw_sym:
            continue
        open_ms = _kucoin_ts_ms(row.get("openTime") or row.get("openTimestamp") or row.get("createdAt"))
        close_ms = _kucoin_ts_ms(row.get("closeTime") or row.get("closeTimestamp") or row.get("updatedAt")) or open_ms
        entry_px = float(row.get("openPrice") or row.get("avgEntryPrice") or 0.0)
        exit_px = float(row.get("closePrice") or row.get("avgClosePrice") or 0.0)

        pos_total_fee = abs(float(row.get("tradeFee") or row.get("fee") or 0.0))
        funding_pnl = float(row.get("fundingFee") or 0.0)

        has_explicit_net = row.get("pnl") is not None or row.get("realisedPnl") is not None
        has_explicit_gross = row.get("realisedGrossPnl") is not None or row.get("grossPnl") is not None
        if has_explicit_net:
            realized_net_book = float(row.get("pnl") if row.get("pnl") is not None else row.get("realisedPnl") or 0.0)
            book_pnl = round(realized_net_book, 6)
            if has_explicit_gross:
                gross_pnl = round(
                    float(row.get("realisedGrossPnl") if row.get("realisedGrossPnl") is not None else row.get("grossPnl") or 0.0),
                    6,
                )
            else:
                gross_pnl = round(book_pnl + pos_total_fee - funding_pnl, 6)
        elif has_explicit_gross:
            gross_pnl = round(
                float(row.get("realisedGrossPnl") if row.get("realisedGrossPnl") is not None else row.get("grossPnl") or 0.0),
                6,
            )
            book_pnl = round(gross_pnl - pos_total_fee + funding_pnl, 6)
        else:
            gross_pnl = 0.0
            book_pnl = round(-pos_total_fee + funding_pnl, 6)

        side_raw = str(row.get("side") or row.get("type") or "").lower()
        if "short" in side_raw or side_raw == "sell":
            side = "SHORT"
        elif "long" in side_raw or side_raw == "buy":
            side = "LONG"
        elif entry_px > 0 and exit_px > 0 and abs(exit_px - entry_px) > 1e-12 and abs(gross_pnl) > 1e-12:
            side = "LONG" if ((exit_px - entry_px) * gross_pnl > 0) else "SHORT"
        else:
            side = "LONG"

        contracts = abs(dec(row.get("closeSize") or row.get("size") or row.get("qty")))
        qty = float(contracts)
        linear = raw_sym.endswith(("USDTM", "USDCM"))
        mult = abs(float(row.get("multiplier") or 0)) if linear else 0.0
        entry_notional = abs(float(row.get("openValue") or 0)) if linear else 0.0
        exit_notional = abs(float(row.get("closeValue") or 0)) if linear else 0.0
        if linear and not exit_notional and not mult:
            close_id = str(row.get("closeOrderId") or row.get("closeId") or "")
            order_fills = fills_by_order.get((raw_sym, close_id), [])
            close_side = "sell" if side == "LONG" else "buy"
            if order_fills and all(str(f.get("side") or "").lower() == close_side and float(f.get("value") or 0) > 0 for f in order_fills):
                filled = sum(abs(float(f.get("size") or f.get("qty") or 0)) for f in order_fills)
                if qty > 0 and math.isclose(filled, qty):
                    exit_notional = sum(float(f["value"]) for f in order_fills)
        eff_coin_qty = qty * mult
        if not eff_coin_qty and entry_notional and entry_px:
            eff_coin_qty = entry_notional / entry_px
        elif not eff_coin_qty and exit_notional and exit_px:
            eff_coin_qty = exit_notional / exit_px
        elif not eff_coin_qty and linear and has_explicit_gross and entry_px > 0 and exit_px > 0:
            signed_delta = (exit_px - entry_px) * (1 if side == "LONG" else -1)
            if signed_delta and gross_pnl / signed_delta > 0:
                eff_coin_qty = gross_pnl / signed_delta
        entry_notional = entry_notional or entry_px * eff_coin_qty
        exit_notional = exit_notional or exit_px * eff_coin_qty
        if not has_explicit_gross and not has_explicit_net and entry_notional and exit_notional:
            gross_pnl = (exit_notional - entry_notional) * (1 if side == "LONG" else -1)
            book_pnl = gross_pnl - pos_total_fee + funding_pnl
        pos_id_raw = str(row.get("positionId") or "").strip()
        close_id_raw = str(row.get("closeId") or pos_id_raw or idx)
        parsed_rows.append(
            {
                "raw_sym": raw_sym,
                "side": side,
                "open_ms": open_ms,
                "close_ms": close_ms,
                "entry_px": entry_px,
                "exit_px": exit_px,
                "qty": contracts,
                "mult": mult,
                "known_multiplier": float(row.get("multiplier") or 0) > 0,
                "eff_coin_qty": eff_coin_qty,
                "entry_notional": entry_notional,
                "exit_notional": exit_notional,
                "pos_total_fee": pos_total_fee,
                "has_total_fee": row.get("tradeFee") not in (None, "") or row.get("fee") not in (None, ""),
                "funding_pnl": funding_pnl,
                "gross_pnl": gross_pnl,
                "book_pnl": book_pnl,
                "has_explicit_net": has_explicit_net,
                "has_explicit_gross": has_explicit_gross,
                "position_id": pos_id_raw,
                "close_id": close_id_raw,
            }
        )

    kc_groups: list[list[dict[str, Any]]] = []
    kc_grp_map: dict[tuple[str, str, str, int], list[dict[str, Any]]] = {}
    for pr in parsed_rows:
        if pr["position_id"] or pr["open_ms"] > 0:
            gk = (pr["raw_sym"], pr["side"], pr["position_id"], pr["open_ms"])
            if gk not in kc_grp_map:
                g_lst: list[dict[str, Any]] = []
                kc_grp_map[gk] = g_lst
                kc_groups.append(g_lst)
            kc_grp_map[gk].append(pr)
        else:
            kc_groups.append([pr])

    matched_fills_by_grp: list[list[dict[str, Any]]] = [[] for _ in kc_groups]
    groups_by_sym: dict[str, list[tuple[int, str, int, int]]] = {}
    for g_idx, grp in enumerate(kc_groups):
        g_open = min(p["open_ms"] for p in grp)
        g_close = max(p["close_ms"] for p in grp)
        groups_by_sym.setdefault(grp[-1]["raw_sym"], []).append((g_idx, grp[-1]["side"], g_open, g_close))

    for sym_k, sym_fills in fills_by_sym.items():
        cand_groups = groups_by_sym.get(sym_k) or []
        if not cand_groups:
            continue
        for f in sym_fills:
            f_ts = _kucoin_ts_ms(f.get("createdAt") or f.get("tradeTime"))
            f_side = str(f.get("side") or "").lower()
            best_choice: tuple[int, int, int] | None = None
            for g_idx, g_side, g_open, g_close in cand_groups:
                if g_open <= 0 or not (g_open - 5_000 <= f_ts <= g_close + 5_000):
                    continue
                if f.get("positionId") and kc_groups[g_idx][0]["position_id"] not in {"", str(f["positionId"])}:
                    continue
                if str(f.get("positionSide") or "").upper() in {"LONG", "SHORT"} and f["positionSide"].upper() != g_side:
                    continue
                open_tok = "buy" if g_side == "LONG" else "sell"
                is_en = f_side == open_tok
                win_dist = max(g_open - f_ts, f_ts - g_close, 0)
                anchor_dist = abs(f_ts - (g_open if is_en else g_close))
                score = (win_dist, anchor_dist, g_idx)
                if best_choice is None or score < best_choice:
                    best_choice = score
            if best_choice is not None:
                matched_fills_by_grp[best_choice[2]].append(f)

    for g_idx, grp in enumerate(kc_groups):
        last_pr = grp[-1]
        raw_sym = last_pr["raw_sym"]
        side = last_pr["side"]
        open_ms = min(p["open_ms"] for p in grp)
        close_ms = max(p["close_ms"] for p in grp)
        contracts = sum(p["qty"] for p in grp)
        target_known = all(p["qty"] > 0 for p in grp)
        qty = float(contracts)
        mult = last_pr["mult"]
        eff_coin_qty = sum(p["eff_coin_qty"] for p in grp) if all(p["eff_coin_qty"] > 0 for p in grp) else 0.0
        entry_notional = sum(p["entry_notional"] for p in grp) if all(p["entry_notional"] for p in grp) else 0.0
        exit_notional = sum(p["exit_notional"] for p in grp) if all(p["exit_notional"] for p in grp) else 0.0
        entry_px = (entry_notional / eff_coin_qty) if eff_coin_qty > 0 else last_pr["entry_px"]
        exit_px = (exit_notional / eff_coin_qty) if eff_coin_qty > 0 else last_pr["exit_px"]
        pos_total_fee = sum_fees(p["pos_total_fee"] for p in grp)
        funding_pnl = sum(p["funding_pnl"] for p in grp)
        gross_pnl = round(sum(p["gross_pnl"] for p in grp), 6)
        book_pnl = round(sum(p["book_pnl"] for p in grp), 6)
        has_explicit_net = all(p["has_explicit_net"] for p in grp)
        is_partial_kc = len(grp) > 1

        win_fills = matched_fills_by_grp[g_idx]

        open_side_tok = "buy" if side == "LONG" else "sell"
        en_fills = [f for f in win_fills if str(f.get("side") or "").lower() == open_side_tok]
        ex_fills = [f for f in win_fills if str(f.get("side") or "").lower() != open_side_tok]

        entry_contracts = sum(_kucoin_fill_contracts(f) for f in en_fills)
        exit_contracts = sum(_kucoin_fill_contracts(f) for f in ex_fills)
        # A reduction may release only a fraction of a larger opening. The
        # attributed exits must still account for exactly the statement's contracts.
        entry_covered = target_known and entry_contracts >= contracts
        exit_covered = target_known and exit_contracts == contracts
        entry_known = entry_covered and all(_kucoin_fee(f) is not None for f in en_fills)
        exit_known = exit_covered and all(_kucoin_fee(f) is not None for f in ex_fills)
        fee_known = entry_known and exit_known
        native_total = all(p["has_total_fee"] for p in grp)

        en_scale = float(contracts / entry_contracts) if entry_covered and entry_contracts > contracts else 1.0
        en_fee = sum_fees((_kucoin_fee(f) or 0.0) for f in en_fills) * en_scale
        ex_fee = sum_fees((_kucoin_fee(f) or 0.0) for f in ex_fills)
        priced_fees = sum_fees((en_fee, ex_fee))
        if fee_known and native_total and pos_total_fee > 0 and priced_fees > 0:
            scale = pos_total_fee / priced_fees
            en_fee *= scale
            ex_fee *= scale
        en_makers = any(str(f.get("liquidity") or "").lower() == "maker" for f in en_fills)
        en_takers = any(str(f.get("liquidity") or "").lower() != "maker" for f in en_fills)
        ex_makers = any(str(f.get("liquidity") or "").lower() == "maker" for f in ex_fills)
        ex_takers = any(str(f.get("liquidity") or "").lower() != "maker" for f in ex_fills)
        en_maker = en_makers and not en_takers
        ex_maker = ex_makers and not ex_takers
        en_mode = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_maker else "MARKET_TAKER")
        ex_mode = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_maker else "MARKET_TAKER")

        total_fee = pos_total_fee if native_total else sum_fees((en_fee, ex_fee))
        gross_known = all(p["has_explicit_gross"] or (p["entry_notional"] and p["exit_notional"]) for p in grp)
        if not has_explicit_net and gross_known:
            book_pnl = round(gross_pnl - total_fee + funding_pnl, 6)

        net_known = has_explicit_net or (gross_known and (native_total or fee_known))
        if not net_known:
            book_pnl = 0.0
        en_bps = (en_fee / entry_notional * 10_000) if (entry_known and entry_notional > 0) else None
        ex_bps = (ex_fee / exit_notional * 10_000) if (exit_known and exit_notional > 0) else None
        sym = normalize_kucoin_symbol(raw_sym)
        keys = [f"kucoin_{p['position_id'] or p['close_id']}_{p['close_ms']}" for p in grp]

        linear_symbol = raw_sym.endswith(("USDTM", "USDCM"))
        base_units = linear_symbol and all(p["known_multiplier"] and p["mult"] == mult for p in grp)
        events = []
        if entry_covered and exit_covered:
            by_time: dict[int, list[dict[str, Any]]] = {}
            for pr in grp:
                by_time.setdefault(pr["close_ms"], []).append(pr)
            evidence = []
            for f in win_fills:
                ts = _kucoin_ts_ms(f.get("createdAt") or f.get("tradeTime"))
                count = _kucoin_fill_contracts(f)
                is_entry = str(f.get("side") or "").lower() == open_side_tok
                matching = by_time.get(ts, [])
                gross = None
                if (not is_entry and linear_symbol and len(matching) == 1 and matching[0]["has_explicit_gross"]
                        and matching[0]["qty"] == count):
                    gross = matching[0]["gross_pnl"]
                evidence.append(_kucoin_event(f, open_side_tok, linear_symbol, mult if base_units else 0, gross))
            events = build_position_events(evidence, side=side, linear=base_units)
        if events and events[-1]["remaining_qty"] > 0:
            is_partial_kc = True

        kc_exit_batches: list[dict[str, Any]] = []
        if len(grp) > 1:
            sub_ex_fills: list[list[dict[str, Any]]] = [[] for _ in grp]
            for ef in ex_fills:
                ef_ts = _kucoin_ts_ms(ef.get("createdAt") or ef.get("tradeTime"))
                best_i = min(range(len(grp)), key=lambda idx_p: (abs(ef_ts - grp[idx_p]["close_ms"]), idx_p))
                sub_ex_fills[best_i].append(ef)
            raw_ex_fee_sum = sum_fees((_kucoin_fee(f) or 0.0) for f in ex_fills)
            ex_fee_scale_kc = (ex_fee / raw_ex_fee_sum) if raw_ex_fee_sum != 0 else 1.0
            rem_kc_ex_fee = ex_fee
            for b_i, p_it in enumerate(grp):
                b_last = b_i == len(grp) - 1
                p_efs = sub_ex_fills[b_i]
                b_fee = sum_fees((_kucoin_fee(f) or 0.0) for f in p_efs) * ex_fee_scale_kc
                if b_last and exit_known and p_efs:
                    b_fee = rem_kc_ex_fee
                rem_kc_ex_fee = sum_fees((rem_kc_ex_fee, -b_fee))
                b_mk = any(str(f.get("liquidity") or "").lower() == "maker" for f in p_efs)
                b_tk = any(str(f.get("liquidity") or "").lower() != "maker" for f in p_efs)
                order_ids = {str(f.get("orderId") or "") for f in p_efs}
                batch_fee_known = (p_it["qty"] > 0 and sum(_kucoin_fill_contracts(f) for f in p_efs) == p_it["qty"]
                                   and all(_kucoin_fee(f) is not None for f in p_efs))
                b_role = ("MAKER" if (b_mk and not b_tk) else "TAKER") if batch_fee_known else "UNKNOWN"
                b_mode = (
                    ("MIXED" if (b_mk and b_tk) else ("LIMIT_MAKER" if b_mk else "MARKET_TAKER"))
                    if (batch_fee_known and p_efs)
                    else (ex_mode if exit_known else "UNKNOWN")
                )
                b_not = float(p_it["exit_notional"])
                b_bps = round(b_fee / b_not * 10_000, 2) if (batch_fee_known and b_not > 0) else None
                b_gpnl = float(p_it["gross_pnl"])
                b_ts = int(p_it["close_ms"])
                kc_exit_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": next(iter(order_ids)) if len(order_ids) == 1 else "",
                        "qty": round(float(p_it["eff_coin_qty"]), 8) if p_it["eff_coin_qty"] else None,
                        **({"contract_count": float(p_it["qty"])} if p_it["qty"] and p_it["mult"] != 1.0 else {}),
                        "role": b_role,
                        "mode_code": b_mode,
                        "fee_known": batch_fee_known,
                        "fee_bps": b_bps,
                        "time_ms": b_ts,
                        "time_str": _fmt_bj_ms(b_ts),
                        "avg_price": round(float(p_it["exit_px"]), 6),
                        "notional_usd": round(b_not, 2) if b_not > 0 else None,
                        "gross_fee_usd": b_fee,
                        "discount_saved_usd": 0.0,
                        "discount_asset": "",
                        "rebate_usd": 0.0,
                        "net_fee_usd": b_fee,
                        "gross_pnl_usd": round(b_gpnl, 4),
                        "net_pnl_usd": round(b_gpnl - b_fee, 4) if batch_fee_known else None,
                    }
                )

        records.append(
            {
                **cycle_journal_keys(keys, is_partial_kc),
                "position_events": events,
                "venue_id": "kucoin",
                "venue_name": "KuCoin",
                "venue_name_zh": "KuCoin",
                "symbol": sym,
                "side": side,
                "qty": round(eff_coin_qty, 8) if eff_coin_qty else None,
                "contract_count": qty if qty and mult != 1.0 else None,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(gross_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "book_pnl_usd": round(book_pnl, 4),
                "net_pnl_known": net_known,
                **({"statement_net_by_day": dated_cash([(p["close_ms"], p["book_pnl"]) for p in grp])}
                   if has_explicit_net and not fee_known else {}),
                "total_fee_known": native_total or fee_known,
                "fill_quantity_complete": entry_covered and exit_covered,
                "total_fee_usd": total_fee,
                "total_rebate_usd": 0.0,
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": total_fee,
                "net_pnl_usd": round(book_pnl, 4),
                "rebate_status": "NONE",
                "is_partial_close": is_partial_kc,
                "entry_leg": {
                    "role": ("MAKER" if en_maker else "TAKER") if en_fills else "UNKNOWN",
                    "mode_code": en_mode if entry_known else "UNKNOWN",
                    "fee_known": entry_known,
                    "fee_bps": round(en_bps, 2) if en_bps is not None else None,
                    "time_ms": open_ms,
                    "avg_price": round(entry_px, 6),
                    "notional_usd": round(entry_notional, 2) if entry_notional > 0 else None,
                    "gross_fee_usd": en_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": 0.0,
                    "rebate_pct": 0.0,
                    "net_fee_usd": en_fee,
                    "rebate_status": "NONE",
                    "settled_at": "",
                },
                "exit_leg": {
                    "role": ("MAKER" if ex_maker else "TAKER") if ex_fills else "UNKNOWN",
                    "mode_code": ex_mode if exit_known else "UNKNOWN",
                    "fee_known": exit_known,
                    "fee_bps": round(ex_bps, 2) if ex_bps is not None else None,
                    "time_ms": close_ms,
                    "avg_price": round(exit_px, 6),
                    "notional_usd": round(exit_notional, 2) if exit_notional > 0 else None,
                    "gross_fee_usd": ex_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": 0.0,
                    "rebate_pct": 0.0,
                    "net_fee_usd": ex_fee,
                    "rebate_status": "NONE",
                    "settled_at": "",
                },
                "exit_batches": kc_exit_batches,
            }
        )
    receipts = snapshot_rebate_receipts("kucoin", {"tx_history": tx_history or []})
    wallet_rebates = sum((r.amount for r in receipts if r.currency in {"USD", "USDT", "USDC"}), Decimal(0))
    if wallet_rebates > 0:
        _allocate_kucoin_wallet_rebates(records, wallet_rebates)
    for pos in positions or ():
        raw_sym = str(pos.get("symbol") or "").upper()
        signed_qty = float(pos.get("currentQty") or 0)
        if not signed_qty or not pos.get("isOpen", True):
            continue
        side = "LONG" if signed_qty > 0 else "SHORT"
        token = "buy" if side == "LONG" else "sell"
        linear_symbol = raw_sym.endswith(("USDTM", "USDCM"))
        multiplier = abs(float(pos.get("multiplier") or 0)) if linear_symbol else 0
        opened = _kucoin_ts_ms(pos.get("openingTimestamp") or pos.get("openTime"))
        pid = str(pos.get("id") or pos.get("positionId") or "")
        live_fills = []
        for f in fills_by_sym.get(raw_sym, []):
            if f.get("positionId") and pid and str(f["positionId"]) != pid:
                continue
            f_side = str(f.get("positionSide") or "").upper()
            if f_side in {"LONG", "SHORT"} and f_side != side:
                continue
            ev = _kucoin_event(f, token, linear_symbol, multiplier)
            if ev["time_ms"] >= opened:
                live_fills.append(ev)
        symbol = normalize_kucoin_symbol(raw_sym)
        raw = project_live_reduction(
            venue="kucoin", symbol=symbol, side=side, fills=live_fills,
            remaining_qty=abs(signed_qty) * (multiplier or 1), avg_entry_price=pos.get("avgEntryPrice"),
            journals={}, history=records, linear=bool(multiplier),
        )
        if raw:
            records.append({**normalize_internal_record_to_public_trade(
                raw, venue_id="kucoin", venue_name="KuCoin", venue_name_zh="KuCoin", color_token="",
            ), "_journal_keys": raw.get("_journal_keys", [])})
    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
