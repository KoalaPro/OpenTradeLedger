"""Strictly read-only HTX Spot (`GET`) & USDT-M Linear Swap (`POST` query-only) signed REST client.

Signature specification (HTX SignatureVersion=2):
  payload = f"{METHOD}\\n{host_lower}\\n{path}\\n{sorted_urlencoded_query}"
  Signature = Base64(HMAC-SHA256(payload, api_secret))
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlsplit

import httpx

from opentradeledger.adapters.balance_validation import is_finite_number
from opentradeledger.adapters.htx.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.htx.executions import htx_match_realized_pnl as htx_match_realized_pnl
from opentradeledger.adapters.htx.executions import (
    normalize_htx_closed_trades as normalize_htx_closed_trades,
)
from opentradeledger.adapters.htx.records import (
    HtxApiError,
    htx_financial_key,
    htx_match_unique_key,
    htx_swap_equity,
)
from opentradeledger.adapters.htx.records import normalize_htx_symbol as normalize_htx_symbol
from opentradeledger.adapters.read_transport import optional_reader
from opentradeledger.adapters.htx.wallets import account_rows, wallet_rows
from opentradeledger.adapters.stock_fill_sync import checked_rows, next_cursor, stock_pair
from opentradeledger.security.readonly_guard import assert_readonly_request

HTX_ALLOWED_GET_PATHS: tuple[str, ...] = (
    "/v1/order/history",
    "/v1/order/openOrders",
    "/v1/order/matchresults",
    "/v2/user/uid",
    "/v2/sub-user/user-list",
    "/v2/account/ledger",
    "/v2/account/asset-valuation",
    "/v2/user/api-key",
    "/v1/account/accounts",
    "/v1/query/deposit-withdraw",
    "/market/tickers",
)
HTX_ALLOWED_SWAP_POST_PATHS: tuple[str, ...] = (
    "/linear-swap-api/v1/swap_cross_account_info",
    "/linear-swap-api/v1/swap_account_info",
    "/linear-swap-api/v1/swap_cross_position_info",
    "/linear-swap-api/v1/swap_position_info",
    "/linear-swap-api/v3/swap_financial_record_exact",
    "/linear-swap-api/v3/swap_cross_matchresults_exact",
    "/linear-swap-api/v3/swap_matchresults_exact",
    "/linear-swap-api/v1/swap_fee",
    "/linear-swap-api/v1/swap_sub_account_info_list",
    "/linear-swap-api/v1/swap_cross_sub_account_info_list",
    "/linear-swap-api/v1/swap_master_sub_transfer_record",
    "/swap-api/v1/swap_sub_account_info_list",
    "/swap-api/v1/swap_master_sub_transfer_record",
    "/api/v1/contract_sub_account_info_list",
    "/api/v1/contract_master_sub_transfer_record",
)


def _default_htx_utc_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def sign_htx_v2(
    method: str,
    host: str,
    path: str,
    sorted_query_params: list[tuple[str, str]],
    api_secret: str,
) -> str:
    encoded_qs = urlencode(sorted_query_params)
    payload = f"{method.upper()}\n{host.lower()}\n{path}\n{encoded_qs}".encode("utf-8")
    digest = hmac.new(api_secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


class HtxReadOnlyClient:
    """Strictly read-only signed REST client for HTX Spot (`api.huobi.pro`) & Swap (`api.hbdm.com`)."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        spot_base_url: str = "https://api.huobi.pro",
        swap_base_url: str = "https://api.hbdm.com",
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 12.0,
        clock_utc: Optional[Callable[[], str]] = None,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.spot_base_url = spot_base_url.rstrip("/")
        self.swap_base_url = swap_base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=6.0))
        self._clock_utc = clock_utc or _default_htx_utc_ts
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _build_signed_url(
        self,
        method: str,
        base_url: str,
        path: str,
        query_params: Optional[dict[str, Any]] = None,
    ) -> str:
        host = (urlsplit(base_url).netloc or "api.huobi.pro").lower()
        merged: dict[str, str] = {
            "AccessKeyId": self.api_key,
            "SignatureMethod": "HmacSHA256",
            "SignatureVersion": "2",
            "Timestamp": self._clock_utc(),
        }
        for k, v in (query_params or {}).items():
            if v is not None and v != "":
                merged[k] = str(v)
        sorted_items = sorted(merged.items(), key=lambda kv: kv[0])
        sig = sign_htx_v2(method, host, path, sorted_items, self.api_secret)
        final_qs = urlencode([*sorted_items, ("Signature", sig)])
        return f"{base_url}{path}?{final_qs}"

    async def spot_get(
        self,
        path: str,
        params: Optional[dict[str, Any]] = None,
        *,
        signed: bool = True,
        with_next_time: bool = False,
        with_next_id: bool = False,
    ) -> Any:
        assert_readonly_request("GET", path, HTX_ALLOWED_GET_PATHS)
        if signed:
            url = self._build_signed_url("GET", self.spot_base_url, path, params)
        else:
            clean = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
            qs = urlencode(sorted(clean.items()))
            url = f"{self.spot_base_url}{path}" + (f"?{qs}" if qs else "")
        resp = await self._client.get(url)
        if resp.status_code >= 400:
            raise HtxApiError(f"HTX GET {path} HTTP {resp.status_code}: {resp.text[:240]}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise HtxApiError(f"HTX GET {path} unexpected payload type: {type(payload).__name__}")
        st = str(payload.get("status") or "").lower()
        code = payload.get("code")
        code_ok = False
        if code is not None and not isinstance(code, bool):
            try:
                code_ok = int(code) == 200
            except (TypeError, ValueError):
                code_ok = False
        if (st and st != "ok") or (not st and not code_ok):
            raise HtxApiError(
                f"HTX GET {path} error: {payload.get('err-code') or code} {payload.get('err-msg') or payload.get('message') or ''}"
            )
        if with_next_id:
            return payload.get("data"), payload.get("nextId")
        if with_next_time:
            return payload.get("data"), payload.get("next-time")
        return payload.get("data")

    async def swap_query(self, path: str, body: Optional[dict[str, Any]] = None) -> Any:
        return (await self._swap_payload(path, body)).get("data")

    async def _swap_payload(self, path: str, body: Optional[dict[str, Any]]) -> dict[str, Any]:
        payload_body = dict(body or {})
        assert_readonly_request(
            "POST",
            path,
            HTX_ALLOWED_GET_PATHS,
            allowed_post_paths=HTX_ALLOWED_SWAP_POST_PATHS,
            post_payload=payload_body,
        )
        url = self._build_signed_url("POST", self.swap_base_url, path)
        resp = await self._client.post(
            url,
            json=payload_body,
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code >= 400:
            raise HtxApiError(f"HTX POST {path} HTTP {resp.status_code}: {resp.text[:240]}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise HtxApiError(f"HTX POST {path} unexpected payload type: {type(payload).__name__}")
        if "/v3/" in path:
            if str(payload.get("code")) != "200":
                message = payload.get("msg") or payload.get("message") or "request rejected"
                raise HtxApiError(f"HTX POST {path} err={payload.get('code')}: {message}")
        elif str(payload.get("status") or "").lower() != "ok":
            raise HtxApiError(
                f"HTX POST {path} err={payload.get('err_code')}: {payload.get('err_msg', '')}"
            )
        return payload

    async def get_identity(self) -> dict[str, str]:
        uid_val = await self.spot_get("/v2/user/uid")
        uid = str(uid_val or "").strip() if uid_val not in (None, "", 0) else ""
        role = ""
        if uid:
            try:
                keys = await self.spot_get("/v2/user/api-key", {"uid": uid})
                if isinstance(keys, list) and keys and isinstance(keys[0], dict):
                    parent_id = str(keys[0].get("parentId") or "").strip()
                    if parent_id and parent_id != "0" and parent_id != uid:
                        role = "subaccount"
                    else:
                        role = "master"
            except Exception:
                pass
        return {"remote_uid": uid, "account_role": role}

    async def get_spot_balances(self, *, warnings_out: list[str] | None = None) -> list[dict[str, Any]]:
        accts = await self.spot_get("/v1/account/accounts")
        if not isinstance(accts, list):
            raise HtxApiError("Malformed HTX spot accounts/balance payload")
        out: list[dict[str, Any]] = []
        seen_accounts = set()
        spot_checks = []
        allowed_acct_types = {"spot", "margin", "super-margin", "otc", "deposit-earning"}
        # Bracket the independent Earn query with spot reads regardless of directory order.
        for acct in sorted(accts, key=lambda a: isinstance(a, dict) and str(a.get("type")).strip().lower() == "deposit-earning"):
            if (
                not isinstance(acct, dict)
                or acct.get("id") in (None, "")
                or not isinstance(acct.get("type"), str)
                or not acct["type"].strip()
            ):
                raise HtxApiError("Malformed HTX spot accounts/balance payload")
            aid = acct["id"]
            atype_low = acct["type"].strip().lower()
            if atype_low not in allowed_acct_types or str(aid) in seen_accounts:
                continue
            seen_accounts.add(str(aid))
            try:
                payload = await self.spot_get(f"/v1/account/accounts/{aid}/balance")
                rows = account_rows(payload, aid, atype_low)
                out.extend(rows)
                if atype_low == "spot":
                    spot_checks.append((aid, rows))
            except (HtxApiError, httpx.HTTPError, ValueError):
                if atype_low != "deposit-earning" or warnings_out is None:
                    raise
                warnings_out.append("HTX deposit-earning unavailable. 理财余额读取失败，未计入本次估值。")
        if any(row["_account_type"] == "DEPOSIT-EARNING" for row in out):
            for aid, before in spot_checks:
                payload = await self.spot_get(f"/v1/account/accounts/{aid}/balance")
                after = account_rows(payload, aid, "spot")
                if sorted(wallet_rows({"spot_balances": before}, {})) != sorted(wallet_rows({"spot_balances": after}, {})):
                    raise HtxApiError("HTX spot balance changed during Earn query. Retry on next sync.")
        return out

    async def get_swap_accounts(self) -> list[dict[str, Any]]:
        res = await self.swap_query("/linear-swap-api/v1/swap_cross_account_info", {"margin_account": "USDT"})
        if not isinstance(res, list):
            raise HtxApiError("Malformed HTX swap account payload")
        out: list[dict[str, Any]] = []
        for r in res:
            if not isinstance(r, dict):
                raise HtxApiError("Malformed HTX swap account payload")
            htx_swap_equity(r)
            out.append(r)
        return out

    async def get_swap_positions(self) -> list[dict[str, Any]]:
        res = await self.swap_query("/linear-swap-api/v1/swap_cross_position_info", {})
        if not isinstance(res, list) or any(not isinstance(row, dict) for row in res):
            raise HtxApiError("Malformed HTX swap position payload")
        return res

    @staticmethod
    def _build_htx_47h_windows(since_ms: int, now_ms: int) -> list[tuple[int, int]]:
        chunk_ms = 47 * 3600 * 1000
        ninety_days_ms = 90 * 86_400_000 - 60_000
        eff_now = max(0, int(now_ms))
        lower_bound = max(0, min(since_ms, eff_now), eff_now - ninety_days_ms)
        windows: list[tuple[int, int]] = []
        w_end = eff_now
        while w_end >= lower_bound:
            w_start = max(lower_bound, w_end - chunk_ms)
            windows.append((w_start, w_end))
            if w_start <= lower_bound:
                break
            w_end = w_start - 1
        return windows or [(lower_bound, eff_now)]

    @staticmethod
    def _extract_htx_cursor_id(row: dict[str, Any]) -> Optional[int]:
        for key in ("query_id", "id"):
            val = row.get(key)
            if val in (None, ""):
                continue
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
        return None

    async def _swap_history(
        self,
        path: str,
        scope: dict[str, Any],
        key_fn: Callable[[dict[str, Any]], str],
        since_ms: int,
        max_pages: int,
        warnings_out: Optional[list[str]],
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        limit = max(1, int(max_pages))
        for start, end in self._build_htx_47h_windows(since_ms, self._clock_ms()):
            body = {**scope, "start_time": start, "end_time": end, "direct": "prev"}
            for _ in range(limit):
                payload = await self._swap_payload(path, body)
                rows = payload.get("data")
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise HtxApiError(f"Malformed HTX {path} history page")
                if not rows:
                    if payload.get("next_id") is not None or payload.get("remain_size"):
                        raise HtxApiError(f"Malformed HTX {path} empty page with remaining history")
                    break
                for row in rows:
                    merged[key_fn(row)] = row

                # HTX exact endpoints have a server-selected page size. With no explicit
                # continuation metadata even a one-row page may have more history.
                next_id = payload.get("next_id")
                if next_id is None and payload.get("remain_size") == 0:
                    break
                try:
                    cursor = int(next_id) if next_id is not None else min(int(row["query_id"]) for row in rows)
                except (KeyError, ValueError, TypeError) as exc:
                    raise HtxApiError(f"Malformed HTX {path} history cursor") from exc
                previous = body.get("from_id")
                if previous is not None and cursor >= previous:
                    if len(rows) == 1 and cursor == previous and next_id is None and not payload.get("remain_size"):
                        break  # An inclusive cursor may echo the last record once.
                    raise HtxApiError(f"HTX {path} history cursor did not advance for {scope}")
                body["from_id"] = cursor
            else:
                message = f"HTX {path} reached {limit}-page pagination cap for {scope}; history may be truncated."
                if warnings_out is None:
                    raise HtxApiError(message)
                if message not in warnings_out:
                    warnings_out.append(message)
        return list(merged.values())

    async def get_swap_matches(
        self,
        *,
        contract: str,
        isolated: bool = False,
        since_ms: int = 0,
        max_pages: int = 40,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        path = "/linear-swap-api/v3/swap_matchresults_exact" if isolated else "/linear-swap-api/v3/swap_cross_matchresults_exact"
        return await self._swap_history(
            path, {"contract": contract, "trade_type": 0}, htx_match_unique_key, since_ms, max_pages, warnings_out,
        )

    async def get_swap_financial_records(
        self,
        *,
        margin_account: str = "USDT",
        since_ms: int = 0,
        max_pages: int = 40,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        return await self._swap_history(
            "/linear-swap-api/v3/swap_financial_record_exact", {"mar_acct": margin_account},
            htx_financial_key, since_ms, max_pages, warnings_out,
        )

    async def get_deposit_withdraw(
        self,
        kind: str,
        *,
        max_pages: int = 20,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        cursor_from: Optional[str] = None
        for page_idx in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"type": kind, "size": "200", "direct": "next"}
            if cursor_from is not None:
                params["from"] = cursor_from
            res = await self.spot_get("/v1/query/deposit-withdraw", params)
            valid_rows = [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []
            if not valid_rows:
                break

            new_cnt = 0
            num_ids: list[int] = []
            for r in valid_rows:
                rk = str(r.get("id") or r.get("tx-hash") or f"{r.get('created-at')}_{r.get('amount')}_{r.get('currency')}")
                if rk not in merged:
                    merged[rk] = r
                    new_cnt += 1
                cid = self._extract_htx_cursor_id(r)
                if cid is not None:
                    num_ids.append(cid)

            if new_cnt == 0 or len(valid_rows) < 200 or not num_ids:
                break
            if page_idx == max(1, int(max_pages)) - 1:
                if warnings_out is not None:
                    warnings_out.append(f"HTX {kind} history reached {max_pages}-page pagination cap.")
                break

            first_cid = self._extract_htx_cursor_id(valid_rows[0])
            last_cid = self._extract_htx_cursor_id(valid_rows[-1])
            if first_cid is not None and last_cid is not None and first_cid < last_cid:
                next_val = max(num_ids)
                if cursor_from is not None and str(next_val) == cursor_from:
                    next_val += 1
                cursor_from = str(next_val)
            else:
                next_val = min(num_ids)
                if cursor_from is not None and str(next_val) == cursor_from:
                    next_val -= 1
                if next_val <= 0:
                    break
                cursor_from = str(next_val)

        return list(merged.values())

    async def _stock_pairs_traded(self, start, end):
        params = {"start-time": start, "end-time": end, "size": 1000, "direct": "next"}
        seen_pairs, seen_ends = set(), set()
        open_params = {"size": 500, "direct": "next"}
        open_cursors = set()
        open_error = None
        try:
            while True:
                orders = checked_rows(await self.spot_get("/v1/order/openOrders", open_params))
                for row in orders:
                    symbol = row.get("symbol")
                    if stock_pair("HTX", symbol, joined=True) and symbol not in seen_pairs:
                        seen_pairs.add(symbol)
                        yield symbol
                if len(orders) < open_params["size"]:
                    break
                open_params["from"] = next_cursor(orders[-1].get("id"), open_cursors)
        except (HtxApiError, httpx.HTTPError, ValueError) as exc:
            open_error = exc
        while True:
            rows, continuation = await self.spot_get("/v1/order/history", params, with_next_time=True)
            for order in checked_rows(rows):
                symbol = order.get("symbol")
                if stock_pair("HTX", symbol, joined=True) and symbol not in seen_pairs:
                    seen_pairs.add(symbol)
                    yield symbol
            if continuation in (None, ""):
                break
            params["end-time"] = next_cursor(continuation, seen_ends)
        if open_error:
            raise open_error

    async def iter_stock_fills(self, since_ms: int):
        end = self._clock_ms()
        # The all-market order index exposes the last 48h, even for fully sold balances.
        start = max(since_ms, end - 2 * 86_400_000 + 60_000)
        async for symbol in self._stock_pairs_traded(start, end):
            base, quote = stock_pair("HTX", symbol, joined=True)
            params = {"symbol": symbol, "size": 500, "start-time": start, "end-time": end, "direct": "next"}
            seen = set()
            while True:
                batch = checked_rows(await self.spot_get("/v1/order/matchresults", params))
                for row in batch:
                    if row.get("symbol") != symbol or not str(row.get("source") or "").startswith("spot-"):
                        continue
                    fee, fee_asset = row.get("filled-fees"), row.get("fee-currency")
                    if row.get("fee-deduct-state") == "done" and row.get("fee-deduct-currency"):
                        fee, fee_asset = row.get("filled-points"), row["fee-deduct-currency"]
                    yield {
                        "symbol": base, "quote_asset": quote, "trade_id": row.get("id") or row.get("trade-id"),
                        "time_ms": row.get("created-at"), "side": str(row.get("type") or "").split("-")[0],
                        "qty": row.get("filled-amount"), "price": row.get("price"),
                        "fee": fee, "fee_asset": fee_asset,
                    }
                if len(batch) < params["size"]:
                    break
                params["from"] = next_cursor(batch[-1].get("id"), seen)

    async def get_spot_tickers(self) -> dict[str, float]:
        res = await self.spot_get("/market/tickers", signed=False)
        prices: dict[str, float] = {}
        for row in res or []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            for q in ("USDT", "USDC"):
                if sym.endswith(q) and len(sym) > len(q):
                    base = sym[: -len(q)]
                    try:
                        px = float(row.get("close") or 0.0)
                        if px > 0:
                            prices[base] = px
                    except (TypeError, ValueError):
                        pass
                    break
        return prices

    async def fetch_full_snapshot(
        self, *, since_ms: int = 0, previous_snapshot: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []

        def _is_fatal(exc: Exception) -> bool:
            msg_low = str(exc).lower()
            return (
                isinstance(exc, httpx.TransportError)
                or "http 5" in msg_low
                or "http 429" in msg_low
                or "err=1010" in msg_low
                or "err=1056" in msg_low
                or "err=1066" in msg_low
                or "1056" in msg_low
                or "1066" in msg_low
                or "too many" in msg_low
                or "rate limit" in msg_low
                or "system busy" in msg_low
                or "busy" in msg_low
                or "timeout" in msg_low
                or "invalid request" in msg_low
                or "parameter" in msg_low
            )

        swap_accounts: list[dict[str, Any]] = []
        spot_balances: list[dict[str, Any]] = []
        try:
            swap_accounts = await self.get_swap_accounts()
        except Exception as sw_exc:
            if _is_fatal(sw_exc):
                raise
            warnings.append(f"swap_accounts: {sw_exc}")
            failed_fields.append("swap_accounts")
        try:
            earn_warnings = []
            spot_balances = await self.get_spot_balances(warnings_out=earn_warnings)
            prior = (previous_snapshot or {}).get("spot_balances") or []
            if earn_warnings and any(r.get("_account_type") == "DEPOSIT-EARNING" for r in prior):
                raise HtxApiError("HTX Earn unavailable. 暂时沿用上次同时读取的现货与理财余额。")
            warnings.extend(earn_warnings)
        except Exception as sp_exc:
            if _is_fatal(sp_exc) or "swap_accounts" in failed_fields:
                raise sp_exc
            warnings.append(f"spot_balances: {sp_exc}")
            failed_fields.append("spot_balances")

        _opt = optional_reader(_is_fatal, warnings, failed_fields)

        positions = await _opt("positions", self.get_swap_positions(), [])
        history_start = self._clock_ms()
        warning_count = len(warnings)
        previous = previous_snapshot or {}
        contracts: dict[str, set[str]] = {"cross": set(), "isolated": set()}

        def discover(row: dict[str, Any], default_mode: str = "cross") -> None:
            code = str(row.get("contract_code") or "").strip().upper()
            account = str(row.get("margin_account") or "").strip().upper()
            mode = str(row.get("margin_mode") or ("isolated" if "-" in account else default_mode)).lower()
            if mode in contracts and "-" in code:
                contracts[mode].add(code)
            for field in ("margin_account", "face_margin_account"):
                isolated_account = str(row.get(field) or "").strip().upper()
                if "-" in isolated_account:
                    contracts["isolated"].add(isolated_account)

        for field in ("positions", "matches", "financials"):
            for row in previous.get(field) or []:
                discover(row)
        for row in positions:
            discover(row)
        for acc in swap_accounts:
            for field in ("contract_detail", "futures_contract_detail"):
                # Cross-account details also list market-wide idle instruments.
                for row in acc.get(field) or []:
                    if any(float(row.get(k) or 0) for k in ("margin_position", "margin_frozen", "profit_unreal")):
                        discover(row)

        async def isolated_accounts() -> list[dict[str, Any]]:
            rows = await self.swap_query("/linear-swap-api/v1/swap_account_info", {})
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise HtxApiError("Malformed HTX isolated account discovery")

            # The isolated endpoint names a separate margin wallet by contract.
            # A USDT aggregate and cross-account contract_detail are not isolated wallets.
            unique = {}
            for row in rows:
                if (str(row.get("margin_mode") or "isolated").lower() != "isolated"
                        or str(row.get("margin_account") or "").upper() == "USDT"):
                    continue
                contract = str(row.get("contract_code") or "").strip().upper()
                account = str(row.get("margin_account") or contract).strip().upper()
                if account != contract or "-" not in account:
                    raise HtxApiError("Malformed HTX isolated margin account")
                htx_swap_equity(row)
                unique[account] = row
            return list(unique.values())

        isolated_wallets = await _opt("isolated_accounts", isolated_accounts(), [])
        for row in isolated_wallets:
            discover(row, "isolated")

        # A settled or delisted contract may be absent from both current positions
        # and account metadata. Its account-wide fees, settlements or transfers still identify it.
        financials: list[dict[str, Any]] = []
        incomplete_financial_accounts: list[str] = []
        queried: set[str] = set()
        pending = {"USDT", *contracts["isolated"]}
        while pending:
            account = "USDT" if "USDT" in pending else min(pending)
            queried.add(account)
            warnings_before = len(warnings)
            rows = await _opt(f"financials[{account}]", self.get_swap_financial_records(
                margin_account=account, since_ms=since_ms, warnings_out=warnings), [])
            if len(warnings) != warnings_before:
                incomplete_financial_accounts.append(account)
            for row in rows:
                row.setdefault("margin_account", account)
                discover(row, "cross" if account == "USDT" else "isolated")
            financials.extend(rows)
            pending = contracts["isolated"] - queried

        matches = []
        for mode, codes in contracts.items():
            for code in sorted(codes):
                rows = await _opt(f"matches[{mode} {code}]", self.get_swap_matches(
                    contract=code, isolated=mode == "isolated", since_ms=since_ms, warnings_out=warnings), [])
                for row in rows:
                    row.setdefault("margin_mode", mode)
                matches.extend(rows)
        history_ok = len(warnings) == warning_count and "positions" not in failed_fields and "swap_accounts" not in failed_fields
        if since_ms == 0:
            warnings.append("HTX v3 history covers contracts identified from margin accounts, positions, financial records "
                            "and cached history within 90 days. Inactive contracts without this evidence may be missing.")
        deposits = await _opt("deposits", self.get_deposit_withdraw("deposit", warnings_out=warnings), [])
        withdrawals = await _opt("withdrawals", self.get_deposit_withdraw("withdraw", warnings_out=warnings), [])
        tickers = await _opt("tickers", self.get_spot_tickers(), {})

        out_snap: dict[str, Any] = {
            "venue_id": "htx",
            "_htx_history_synced_ms": history_start if history_ok else 0,
            "_incomplete_financial_accounts": incomplete_financial_accounts,
            "isolated_accounts": isolated_wallets,
            "swap_accounts": swap_accounts,
            "spot_balances": spot_balances,
            "positions": positions,
            "matches": matches,
            "financials": financials,
            "deposits": deposits,
            "withdrawals": withdrawals,
            "tickers": tickers,
            "warnings": warnings,
        }
        if failed_fields:
            out_snap["_failed_fields"] = failed_fields
        return out_snap
