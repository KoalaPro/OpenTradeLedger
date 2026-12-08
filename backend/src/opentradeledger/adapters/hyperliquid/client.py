"""Strictly read-only Hyperliquid Info API client (`0x` public wallet address, zero private keys).

Security guarantee:
  - Only `POST /info` with explicitly whitelisted read-only `type` values is permitted.
  - `/exchange` (order/cancel/withdraw) and any signed action payloads are hard-blocked by `readonly_guard`.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import math
import time
from typing import Any, Callable, Optional

import httpx

from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, usd_fee
from opentradeledger.core.venue_primitives import sum_fees
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash

from opentradeledger.core.account_partition import AccountIdentityError, normalize_evm_address
from opentradeledger.security.readonly_guard import assert_readonly_request

TZ_UTC8 = timezone(timedelta(hours=8))

HYPERLIQUID_ALLOWED_POST_PATHS: tuple[str, ...] = ("/info",)
HYPERLIQUID_ALLOWED_INFO_TYPES: tuple[str, ...] = (
    "clearinghouseState",
    "spotClearinghouseState",
    "userFills",
    "userFillsByTime",
    "userFunding",
    "userNonFundingLedgerUpdates",
    "userVaultEquities",
    "subAccounts",
    "userRole",
    "userAbstraction",
    "allMids",
    "meta",
    "spotMeta",
    "spotMetaAndAssetCtxs",
)
HYPERLIQUID_ALLOWED_POST_TYPES: tuple[str, ...] = HYPERLIQUID_ALLOWED_INFO_TYPES


class HyperliquidApiError(RuntimeError):
    """Raised when Hyperliquid `/info` returns an HTTP error or unexpected payload."""


def _is_valid_hl_num(val: Any) -> bool:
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


def standalone_perp_equity(snapshot: dict[str, Any]) -> float:
    """Unified and portfolio-margin balances are carried in spotClearinghouseState."""
    if snapshot.get("abstraction_mode") in {"unifiedAccount", "portfolioMargin"}:
        return 0.0
    clearinghouse = snapshot.get("clearinghouse") or {}
    return float((clearinghouse.get("marginSummary") or {}).get("accountValue") or 0)


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


def funding_record_key(row: dict[str, Any]) -> tuple[int, str, str]:
    # Funding on different markets and hours can share the all-zero transaction hash.
    delta = row.get("delta") if isinstance(row.get("delta"), dict) else row
    timestamp = int(row.get("time") or delta.get("time") or 0)
    coin = str(delta.get("coin") or row.get("coin") or "").upper()
    return timestamp, coin, str(row.get("hash") or "")


class HyperliquidReadOnlyClient:
    """Zero-secret read-only client querying Hyperliquid L1 public `/info` state by `0x` address."""

    def __init__(
        self,
        *,
        wallet_address: str,
        base_url: str = "https://api.hyperliquid.xyz",
        client: Optional[httpx.AsyncClient] = None,
        timeout_sec: float = 14.0,
        clock_ms: Optional[Callable[[], int]] = None,
        max_fill_pages: int = 10,
    ) -> None:
        norm_addr = normalize_evm_address(wallet_address)
        if not norm_addr:
            raise AccountIdentityError("INVALID_WALLET_ADDRESS")
        self.wallet_address = norm_addr
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=6.0))
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.max_fill_pages = max(1, int(max_fill_pages))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request_info(self, payload: dict[str, Any], *, method: str = "POST", path: str = "/info") -> Any:
        assert_readonly_request(
            method,
            path,
            (),
            allowed_post_paths=HYPERLIQUID_ALLOWED_POST_PATHS,
            allowed_post_types=HYPERLIQUID_ALLOWED_INFO_TYPES,
            post_payload=payload,
        )
        url = f"{self.base_url}{path}"
        resp = await self._client.post(url, json=payload, headers={"Content-Type": "application/json"})
        if resp.status_code == 429:
            # The public IP quota resets every minute. Retry the identical cursor once.
            try:
                wait_s = float(resp.headers.get("Retry-After", 60))
            except ValueError:
                wait_s = 60
            if 0 <= wait_s <= 120:
                await asyncio.sleep(wait_s)
                resp = await self._client.post(url, json=payload, headers={"Content-Type": "application/json"})
        if resp.status_code >= 400:
            raise HyperliquidApiError(f"Hyperliquid POST {path} HTTP {resp.status_code}: {resp.text[:240]}")
        return resp.json()

    async def get_clearinghouse_state(self) -> dict[str, Any]:
        res = await self.request_info({"type": "clearinghouseState", "user": self.wallet_address})
        if (
            not isinstance(res, dict)
            or not isinstance(res.get("marginSummary"), dict)
            or "accountValue" not in res["marginSummary"]
            or not _is_valid_hl_num(res["marginSummary"].get("accountValue"))
            or ("assetPositions" in res and not isinstance(res.get("assetPositions"), list))
        ):
            raise HyperliquidApiError("Malformed clearinghouseState payload")
        return res

    async def get_spot_state(self) -> dict[str, Any]:
        res = await self.request_info({"type": "spotClearinghouseState", "user": self.wallet_address})
        if not isinstance(res, dict) or "balances" not in res or not isinstance(res["balances"], list):
            raise HyperliquidApiError("Malformed spotClearinghouseState payload")
        for bal in res["balances"]:
            if (
                not isinstance(bal, dict)
                or not isinstance(bal.get("coin"), str)
                or not bal["coin"].strip()
                or "total" not in bal
                or not _is_valid_hl_num(bal.get("total"))
            ):
                raise HyperliquidApiError("Malformed spotClearinghouseState payload")
        return res

    async def get_subaccounts(self) -> list[dict[str, str]]:
        res = await self.request_info({"type": "subAccounts", "user": self.wallet_address})
        if not isinstance(res, list):
            return []
        out: list[dict[str, str]] = []
        for row in res:
            if not isinstance(row, dict):
                continue
            addr = normalize_evm_address(str(row.get("subAccountUser") or ""))
            if not addr or addr == self.wallet_address:
                continue
            name = str(row.get("name") or "").strip() or f"Sub {addr[:6]}...{addr[-4:]}"
            ch = row.get("clearinghouseState") if isinstance(row.get("clearinghouseState"), dict) else {}
            ms = ch.get("marginSummary") if isinstance(ch.get("marginSummary"), dict) else {}
            eq_str = str(ms.get("accountValue") or "0")
            out.append({"name": name, "address": addr, "equity_usd": eq_str})
        return out

    async def get_raw_all_mids(self) -> dict[str, float]:
        res = await self.request_info({"type": "allMids"})
        if not isinstance(res, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in res.items():
            raw_k = str(k or "").strip()
            if not raw_k:
                continue
            norm_k = raw_k if raw_k.startswith("@") else raw_k.upper()
            try:
                px = float(v)
                if math.isfinite(px) and px > 0:
                    out[norm_k] = px
            except (TypeError, ValueError):
                continue
        return out

    async def get_all_mids(self) -> dict[str, float]:
        raw = await self.get_raw_all_mids()
        return {k: v for k, v in raw.items() if not k.startswith("@") and "/" not in k}

    async def get_spot_meta(self) -> dict[str, Any]:
        res = await self.request_info({"type": "spotMeta"})
        return res if isinstance(res, dict) else {}

    async def get_spot_markets(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            data = await self.request_info({"type": "spotMetaAndAssetCtxs"})
        except (HyperliquidApiError, httpx.RequestError, ValueError):
            data = None
        meta = data[0] if isinstance(data, list) and data else None
        if isinstance(meta, dict) and isinstance(meta.get("tokens"), list) and isinstance(meta.get("universe"), list):
            contexts = data[1] if len(data) > 1 and isinstance(data[1], list) else []
            return meta, contexts
        # A context outage must not discard a usable accounting quote.
        return await self.get_spot_meta(), []

    async def get_vault_equities(self) -> list[dict[str, Any]]:
        res = await self.request_info({"type": "userVaultEquities", "user": self.wallet_address})
        if not isinstance(res, list):
            raise HyperliquidApiError("Malformed userVaultEquities payload")
        out: list[dict[str, Any]] = []
        for r in res:
            if not isinstance(r, dict) or "equity" not in r or not _is_valid_hl_num(r.get("equity")):
                raise HyperliquidApiError("Malformed userVaultEquities payload")
            out.append(r)
        return out

    @staticmethod
    def _fill_unique_key(r: dict[str, Any]) -> str:
        return str(r.get("tid") or r.get("hash") or f"{r.get('oid')}_{r.get('time')}_{r.get('coin')}")

    async def _merge_fill_boundary(
        self, timestamp: int, collected: dict[str, dict[str, Any]]
    ) -> None:
        # A range ending on the burst can expose different IDs than an exact-ms page.
        page = await self.request_info(
            {
                "type": "userFillsByTime",
                "user": self.wallet_address,
                "startTime": max(0, timestamp - 1),
                "endTime": timestamp,
            }
        )
        if isinstance(page, list):
            for row in page:
                if isinstance(row, dict) and int(row.get("time") or 0) == timestamp:
                    collected[self._fill_unique_key(row)] = row

    async def get_user_fills(
        self,
        *,
        since_ms: int = 0,
        warnings_out: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}

        if since_ms <= 0:
            res = await self.request_info({"type": "userFills", "user": self.wallet_address})
            first_page = [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []
            first_ts_list: list[int] = []
            for r in first_page:
                collected[self._fill_unique_key(r)] = r
                rts = int(r.get("time") or 0)
                if rts > 0:
                    first_ts_list.append(rts)

            if len(first_page) < 2000 or not first_ts_list:
                return list(collected.values())

            boundary_ts = min(first_ts_list)
            first_at_boundary_keys = {
                self._fill_unique_key(r)
                for r in first_page
                if int(r.get("time") or 0) == boundary_ts
            }

            truncated = False
            same_ms_res = await self.request_info(
                {
                    "type": "userFillsByTime",
                    "user": self.wallet_address,
                    "startTime": boundary_ts,
                    "endTime": boundary_ts,
                }
            )
            same_ms_rows = [r for r in same_ms_res if isinstance(r, dict)] if isinstance(same_ms_res, list) else []
            same_ms_keys: set[str] = set()
            for r in same_ms_rows:
                fk = self._fill_unique_key(r)
                collected[fk] = r
                if int(r.get("time") or 0) == boundary_ts:
                    same_ms_keys.add(fk)

            if len(same_ms_rows) >= 2000:
                known_before_probe = len(collected)
                await self._merge_fill_boundary(boundary_ts, collected)
                # Identical, disjoint or inconsistent full pages leave coverage uncertain.
                truncated = (
                    same_ms_keys.issubset(first_at_boundary_keys)
                    or same_ms_keys.isdisjoint(first_at_boundary_keys)
                    or len(collected) > known_before_probe
                )

            low_bound = 0
            high_bound = boundary_ts - 1
            for page_idx in range(self.max_fill_pages):
                if high_bound < low_bound:
                    break
                page_res = await self.request_info(
                    {
                        "type": "userFillsByTime",
                        "user": self.wallet_address,
                        "startTime": low_bound,
                        "endTime": high_bound,
                    }
                )
                valid_rows = [r for r in page_res if isinstance(r, dict)] if isinstance(page_res, list) else []
                if not valid_rows:
                    if page_idx == 0 and not same_ms_rows:
                        truncated = True
                    break

                new_cnt = 0
                page_ts_list: list[int] = []
                for r in valid_rows:
                    fk = self._fill_unique_key(r)
                    if fk not in collected:
                        collected[fk] = r
                        new_cnt += 1
                    rts = int(r.get("time") or 0)
                    page_ts_list.append(rts)

                if len(valid_rows) < 2000 or not page_ts_list:
                    break
                if new_cnt == 0:
                    truncated = True
                    break

                p_min = min(page_ts_list)
                p_max = max(page_ts_list)
                if p_min == p_max:
                    await self._merge_fill_boundary(p_max, collected)
                    truncated = True
                    low_bound = p_max + 1
                else:
                    low_bound = p_max

                if page_idx == self.max_fill_pages - 1 and low_bound <= high_bound:
                    truncated = True
                    break

            if truncated and warnings_out is not None:
                warnings_out.append(
                    "Hyperliquid userFills reached 2,000 per-page Info API cap; older trades may be truncated."
                )
            return list(collected.values())

        cursor_start = max(0, int(since_ms))
        truncated = False
        for page_idx in range(self.max_fill_pages):
            res = await self.request_info(
                {
                    "type": "userFillsByTime",
                    "user": self.wallet_address,
                    "startTime": cursor_start,
                }
            )
            valid_rows = [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []
            if not valid_rows:
                break
            page_ts_list: list[int] = []
            new_cnt = 0
            for r in valid_rows:
                fk = self._fill_unique_key(r)
                if fk not in collected:
                    collected[fk] = r
                    new_cnt += 1
                rts = int(r.get("time") or 0)
                page_ts_list.append(rts)
            if len(valid_rows) < 2000 or not page_ts_list:
                break
            max_ts = max(page_ts_list)
            min_ts = min(page_ts_list)
            if min_ts == max_ts:
                await self._merge_fill_boundary(max_ts, collected)
                truncated = True
            if new_cnt == 0 or page_idx == self.max_fill_pages - 1:
                truncated = True
                break
            if max_ts > cursor_start and min_ts < max_ts:
                cursor_start = max_ts
            else:
                cursor_start = max(cursor_start, max_ts) + 1

        if truncated and warnings_out is not None:
            warnings_out.append(
                "Hyperliquid userFillsByTime reached 2,000 per-page pagination cap during incremental sync; fills may be truncated."
            )
        return list(collected.values())

    async def get_user_funding(
        self,
        *,
        since_ms: int = 0,
        max_pages: int = 40,
        warnings_out: Optional[list[str]] = None,
        continuation_out: Optional[list[int]] = None,
    ) -> list[dict[str, Any]]:
        collected: dict[tuple[int, str, str], dict[str, Any]] = {}
        cursor = max(0, int(since_ms))
        for _ in range(max(1, max_pages)):
            rows = await self.request_info(
                {"type": "userFunding", "user": self.wallet_address, "startTime": cursor}
            )
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise HyperliquidApiError("Malformed userFunding response")
            for row in rows:
                collected[funding_record_key(row)] = row
            if len(rows) < 500:
                break

            times = [funding_record_key(row)[0] for row in rows]
            latest = max(times)
            if latest < cursor:
                raise HyperliquidApiError("userFunding page did not respect startTime")
            if min(times) == latest:
                # The API has no second cursor for a full page at a single millisecond.
                if warnings_out is not None:
                    warnings_out.append(f"Hyperliquid userFunding: 500 rows at {latest}; coverage at this time is uncertain.")
                cursor = latest + 1
            else:
                # Repeat the last timestamp to include the rest of its markets on the next page.
                cursor = latest
        else:
            if warnings_out is not None:
                warnings_out.append(f"Hyperliquid userFunding reached the {max_pages}-page limit; history continues on the next sync.")
            if continuation_out is not None:
                continuation_out.append(cursor)
        return list(collected.values())

    async def get_ledger_updates(
        self,
        *,
        since_ms: int = 0,
        max_pages: int = 40,
        warnings_out: Optional[list[str]] = None,
        continuation_out: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}
        cursor_start = max(0, int(since_ms)) if since_ms > 0 else 0

        for page_idx in range(max(1, int(max_pages))):
            res = await self.request_info(
                {"type": "userNonFundingLedgerUpdates", "user": self.wallet_address, "startTime": cursor_start}
            )
            if not isinstance(res, list) or any(not isinstance(r, dict) for r in res):
                raise HyperliquidApiError("Malformed userNonFundingLedgerUpdates: expected a list of records")
            valid_rows = res
            if not valid_rows:
                break

            new_cnt = 0
            page_ts_list: list[int] = []
            for r in valid_rows:
                delta = r.get("delta") if isinstance(r.get("delta"), dict) else r
                ts = int(r.get("time") or delta.get("time") or 0)
                if ts <= 0 or not delta.get("type"):
                    raise HyperliquidApiError("Malformed userNonFundingLedgerUpdates record")
                tp = str(delta.get("type") or "")
                amt = str(delta.get("usdc") or delta.get("amount") or "")
                lk = str(r.get("hash") or f"{ts}_{tp}_{amt}")
                if lk not in collected:
                    collected[lk] = r
                    new_cnt += 1
                page_ts_list.append(ts)

            if len(valid_rows) < 500:
                break
            latest = max(page_ts_list)
            stalled = not new_cnt or latest <= cursor_start
            if stalled or page_idx == max(1, int(max_pages)) - 1:
                if warnings_out is not None:
                    reason = "no cursor progress" if stalled else f"{max_pages}-page (500/page) pagination cap"
                    warnings_out.append(f"Hyperliquid userNonFundingLedgerUpdates: {reason} at {latest}.")
                if continuation_out is not None:
                    continuation_out.append(max(cursor_start, latest))
                break
            cursor_start = latest  # Inclusive boundary: retain every distinct record at this timestamp.

        return list(collected.values())

    async def fetch_full_snapshot(
        self, *, since_ms: int = 0, funding_since_ms: int | None = None, ledger_since_ms: int | None = None,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []
        clearinghouse = await self.get_clearinghouse_state()

        async def _opt_aux(name: str, coro: Any, default: Any) -> Any:
            try:
                return await coro
            except Exception as exc:
                msg_low = str(exc).lower()
                if isinstance(exc, httpx.TransportError) or "http 5" in msg_low or "http 429" in msg_low:
                    raise
                warnings.append(f"{name}: {exc}")
                failed_fields.append(name)
                return default

        spot = await _opt_aux("spot", self.get_spot_state(), {"balances": []})
        raw_mids = await self.get_raw_all_mids()
        fills = await self.get_user_fills(since_ms=since_ms, warnings_out=warnings)
        resume: list[int] = []
        funding = await self.get_user_funding(
            since_ms=since_ms if funding_since_ms is None else funding_since_ms,
            max_pages=6, warnings_out=warnings, continuation_out=resume,
        )
        recent_start = max(0, self._clock_ms() - 2 * 3_600_000)
        if resume and resume[0] < recent_start:
            # Keep current settlements visible while a high-volume wallet is catching up.
            recent = await self.get_user_funding(since_ms=recent_start, max_pages=6, warnings_out=warnings)
            funding = list({funding_record_key(r): r for r in (*funding, *recent)}.values())
        ledger_resume: list[int] = []
        ledger_updates = await self.get_ledger_updates(
            since_ms=since_ms if ledger_since_ms is None else ledger_since_ms,
            warnings_out=warnings, continuation_out=ledger_resume,
        )

        spot_meta, spot_contexts = await _opt_aux("spot_meta", self.get_spot_markets(), ({}, []))
        subaccounts = await _opt_aux("subaccounts", self.get_subaccounts(), [])
        vault_equities = await _opt_aux("vault_equities", self.get_vault_equities(), [])

        mids = {k: v for k, v in raw_mids.items() if not k.startswith("@") and "/" not in k}
        spot_token_prices, spot_tickers, has_spot_meta, spot_markets = build_hyperliquid_spot_prices(
            raw_mids, spot_meta, spot_contexts,
        )
        has_at_mids = any(k.startswith("@") for k in raw_mids)
        if "spot_meta" in failed_fields:
            failed_fields.extend(["spot_tickers", "spot_token_prices", "has_spot_meta", "stock_pairs"])

        # Role and abstraction are independent public queries. A missing optional
        # response cannot discard the regular ledger or an already verified mode.
        address_info = {}
        try:
            mode = await self.request_info({"type": "userAbstraction", "user": self.wallet_address})
            if isinstance(mode, str) and mode in {"default", "disabled", "dexAbstraction", "unifiedAccount", "portfolioMargin"}:
                address_info["abstraction_mode"] = mode
        except (httpx.HTTPError, HyperliquidApiError):
            pass
        if "abstraction_mode" not in address_info:
            failed_fields.append("abstraction_mode")
        try:
            role = await self.request_info({"type": "userRole", "user": self.wallet_address})
            if isinstance(role, dict) and role.get("role") in {"user", "vault", "agent", "missing"}:
                address_info["family_parent_uid"] = ""
            elif isinstance(role, dict) and role.get("role") == "subAccount" and isinstance(role.get("data"), dict):
                parent = normalize_evm_address(str(role["data"].get("master") or ""))
                if parent and parent != self.wallet_address:
                    address_info["family_parent_uid"] = parent
        except (httpx.HTTPError, HyperliquidApiError):
            pass
        if "family_parent_uid" not in address_info:
            failed_fields.append("family_parent_uid")

        out: dict[str, Any] = {
            **address_info,
            "venue_id": "hyperliquid",
            "wallet_address": self.wallet_address,
            "clearinghouse": clearinghouse,
            "spot": spot,
            "vault_equities": vault_equities,
            "tickers": mids,
            "spot_tickers": spot_tickers,
            "spot_token_prices": spot_token_prices,
            "spot_markets": spot_markets,
            "stock_pairs": hyperliquid_stock_pairs(spot_meta),
            "has_spot_meta": has_spot_meta,
            "has_at_mids": has_at_mids,
            "fills": fills,
            "funding_history": funding,
            "_funding_resume_ms": resume[0] if resume else None,
            "ledger_updates": ledger_updates,
            "_ledger_resume_ms": ledger_resume[0] if ledger_resume else None,
            "subaccounts": subaccounts,
            "warnings": warnings,
        }
        if failed_fields:
            out["_failed_fields"] = failed_fields
        return out


_HL_QUOTE_STABLES = {"USDC", "USDT", "USDH", "USD"}


def hyperliquid_stock_pairs(spot_meta):
    """Resolve userFills coin names through spotMeta; wallet and market indices are distinct."""
    tokens = {str(t["index"]): str(t["name"]).upper() for t in spot_meta.get("tokens", [])
              if isinstance(t, dict) and t.get("index") is not None and t.get("name")}
    pairs = {}
    ambiguous = set()
    for market in spot_meta.get("universe", []):
        if not isinstance(market, dict) or market.get("index") is None:
            continue
        ids = market.get("tokens")
        if not isinstance(ids, list) or len(ids) != 2:
            continue
        base_id, quote_id = map(str, ids)
        base, quote = tokens.get(base_id), tokens.get(quote_id)
        named = str(market.get("name") or "").upper()
        index = f"@{market['index']}"
        if not base or not quote or named not in {index, f"{base}/{quote}"}:
            continue
        identity = {"symbol": base, "token_index": base_id, "quote_asset": quote}
        for alias in {named, index}:
            if alias in pairs and pairs[alias] != identity:
                ambiguous.add(alias)
            pairs[alias] = identity
    return {key: row for key, row in pairs.items() if key not in ambiguous
            and classify_spot_stock_token(row["symbol"], exchange="HYPERLIQUID", token_index=row["token_index"])}


def cached_hyperliquid_stock_pairs(snapshot):
    rows = snapshot.get("stock_pairs")
    if not isinstance(rows, dict):
        # Older snapshots have one priced order book per token index.
        rows, ambiguous = {}, set()
        for token_id, market in (snapshot.get("spot_markets") or {}).items():
            if not isinstance(market, dict) or not market.get("pair"):
                continue
            key = str(market["pair"]).upper()
            if key in rows:
                ambiguous.add(key)
            rows[key] = {"symbol": market.get("asset"), "token_index": token_id, "quote_asset": market.get("quote_asset")}
        for key in ambiguous:
            rows.pop(key)
    return {key: row for key, row in rows.items() if isinstance(row, dict)
            and (key.startswith("@") and key[1:].isdigit() or key == f"{row.get('symbol')}/{row.get('quote_asset')}")
            and classify_spot_stock_token(row.get("symbol"), exchange="HYPERLIQUID", token_index=row.get("token_index"))}


def build_hyperliquid_spot_prices(
    raw_mids: dict[str, float],
    spot_meta: dict[str, Any] | None,
    contexts: list[dict[str, Any]],
) -> tuple[dict[str, float], dict[str, float], bool, dict[str, dict[str, Any]]]:
    markets: dict[str, dict[str, Any]] = {}
    volumes: dict[str, float | None] = {}
    for ctx in contexts:
        if not isinstance(ctx, dict) or not isinstance(ctx.get("coin"), str):
            continue
        pair_id = ctx["coin"].strip().upper()
        volume = ctx.get("dayNtlVlm")
        # Ambiguous or invalid observations cannot establish zero turnover.
        if pair_id in volumes or not _is_valid_hl_num(volume) or float(volume) < 0:
            volumes[pair_id] = None
        else:
            volumes[pair_id] = float(volume)
    spot_by_token: dict[str, float] = {}
    spot_by_coin: dict[str, float] = {}

    for key, px in raw_mids.items():
        base, _, quote = key.partition("/")
        if base and quote in _HL_QUOTE_STABLES and px > 0:
            spot_by_coin[base] = px

    meta = spot_meta or {}
    tokens, universe = meta.get("tokens"), meta.get("universe")
    if not isinstance(tokens, list) or not isinstance(universe, list) or not universe:
        return spot_by_token, spot_by_coin, False, markets

    token_names = {
        str(t["index"]): str(t["name"]).strip().upper() for t in tokens
        if isinstance(t, dict) and t.get("index") is not None and t.get("name")
    }
    symbol_counts = Counter(token_names.values())
    for pair in universe:
        if not isinstance(pair, dict):
            continue
        token_ids = pair.get("tokens")
        if not isinstance(token_ids, list) or len(token_ids) != 2:
            continue
        base_id, quote_id = map(str, token_ids)
        asset = token_names.get(base_id)
        quote = token_names.get(quote_id)
        if not asset or quote not in _HL_QUOTE_STABLES:
            continue
        pair_id = str(pair.get("name") or "").strip().upper()
        indexed_name = f"@{pair['index']}" if pair.get("index") is not None else ""
        if pair_id != indexed_name and pair_id != f"{asset}/{quote}":
            continue
        # Only the venue-declared pair name and its official numeric ID are aliases.
        # An invented BASE/QUOTE alias could borrow a same-named token's price or volume.
        px = raw_mids.get(pair_id) or raw_mids.get(indexed_name)
        if px is None or not math.isfinite(px) or px <= 0:
            continue
        if base_id in markets and quote_id != "0":
            continue
        spot_by_token[base_id] = px
        spot_by_coin[asset] = px
        volume = volumes.get(pair_id) if pair_id in volumes else volumes.get(indexed_name)
        markets[base_id] = {
            "asset": asset, "pair": pair_id, "quote_asset": quote,
            "price": px, "volume_24h_quote": volume,
        }
    for asset, count in symbol_counts.items():
        if count > 1:
            spot_by_coin.pop(asset, None)
    return spot_by_token, spot_by_coin, True, markets


def resolve_hyperliquid_spot_price(bal: dict[str, Any], snap: dict[str, Any]) -> float:
    ccy = str(bal.get("coin") or "").strip().upper()
    if not ccy:
        return 0.0
    if ccy in _HL_QUOTE_STABLES:
        return 1.0
    spot_tok_px = snap.get("spot_token_prices") if isinstance(snap.get("spot_token_prices"), dict) else {}
    spot_coin_px = snap.get("spot_tickers") if isinstance(snap.get("spot_tickers"), dict) else {}
    tok_idx = bal.get("token")
    if tok_idx is not None:
        try:
            return max(0.0, float(spot_tok_px.get(str(tok_idx)) or 0.0))
        except (TypeError, ValueError):
            return 0.0
    if ccy in spot_coin_px:
        try:
            return max(0.0, float(spot_coin_px[ccy] or 0.0))
        except (TypeError, ValueError):
            return 0.0
    if not snap.get("has_spot_meta") and not snap.get("has_at_mids") and tok_idx is None:
        tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
        try:
            return max(0.0, float(tickers.get(ccy) or 0.0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def resolve_hyperliquid_spot_market(
    bal: dict[str, Any], snap: dict[str, Any], *, unit_price: float, quantity: float,
) -> dict[str, Any]:
    markets = snap.get("spot_markets") or {}
    asset = str(bal.get("coin") or "").strip().upper()
    if bal.get("token") is not None:
        market = markets.get(str(bal["token"]))
    else:
        matches = [m for m in markets.values() if m.get("asset") == asset]
        market = matches[0] if len(matches) == 1 else None
    if not market or market.get("asset") != asset or unit_price <= 0 or market.get("price") != unit_price:
        return {"liquidity": "unknown"}
    volume = market.get("volume_24h_quote")
    liquidity = "unknown"
    if _is_valid_hl_num(volume) and float(volume) >= 0:
        volume = float(volume)
        if volume == 0:
            liquidity = "zero_volume"
        elif quantity * unit_price > volume:
            liquidity = "holding_exceeds_volume"
        else:
            liquidity = "unflagged"
    else:
        volume = None
    return {
        "pair": market["pair"], "quote_asset": market["quote_asset"], "price": unit_price,
        "volume_24h_quote": volume, "liquidity": liquidity,
        "source": "Hyperliquid spotMetaAndAssetCtxs" if volume is not None else None,
    }


def _norm_hl_symbol(raw_coin: str) -> str:
    c = (raw_coin or "").strip()
    if not c:
        return "UNKNOWN_USDC"
    if ":" in c:
        c = c.split(":", 1)[1]
    c_up = c.upper()
    if "_" in c_up:
        return c_up
    if c_up.endswith(("USDC", "USDT", "USD")) and len(c_up) > 4:
        return f"{c_up[:-4]}_{c_up[-4:]}"
    return f"{c_up}_USDC"


def normalize_hyperliquid_closed_trades(
    fills: list[dict[str, Any]],
    funding_rows: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Reconstructs closed perpetual trades with exact entry/exit fees, Maker rebates (`fee < 0`), and funding."""
    sorted_fills = sorted(
        (f for f in fills if isinstance(f, dict) and not str(f.get("coin") or "").startswith("@")),
        key=lambda f: (int(f.get("time") or 0), int(f.get("tid") or 0)),
    )

    funding_by_coin: dict[str, list[dict[str, Any]]] = {}
    consumed_funding: set[tuple[int, str, str]] = set()
    for fr in funding_rows or []:
        if not isinstance(fr, dict):
            continue
        delta = fr.get("delta") if isinstance(fr.get("delta"), dict) else fr
        coin = str(delta.get("coin") or fr.get("coin") or "").strip().upper()
        if not coin:
            continue
        ts = int(fr.get("time") or delta.get("time") or 0)
        usdc = float(delta.get("usdc") or fr.get("usdc") or 0.0)
        fid = funding_record_key(fr)
        funding_by_coin.setdefault(coin, []).append({"_id": fid, "time": ts, "usdc": usdc})

    open_lots: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []

    def _emit_hl_record(
        *,
        coin_key: str,
        raw_coin: str,
        trade_side: str,
        qty: float,
        open_ms: int,
        close_ms: int,
        entry_px: float,
        exit_px: float,
        entry_notional: float,
        exit_notional: float,
        entry_gross_fee: float,
        exit_gross_fee: float,
        entry_rebate: float,
        exit_rebate: float,
        en_known: bool,
        ex_known: bool,
        net_known: bool,
        en_makers: bool,
        en_takers: bool,
        ex_makers: bool,
        ex_takers: bool,
        closed_pnl: float,
        tid_str: str,
        is_partial: bool,
        exit_batches: list[dict[str, Any]] | None = None,
        journal_keys: list[str] | None = None,
        position_events: list[dict[str, Any]] | None = None,
    ) -> None:
        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_coin.get(coin_key, []):
            if fl["_id"] in consumed_funding:
                continue
            if open_ms - 5_000 <= fl["time"] <= close_ms + 5_000:
                consumed_funding.add(fl["_id"])
                funding_pnl += float(fl["usdc"])
                funding_receipts.append((fl["time"], fl["usdc"]))

        total_fee = sum_fees((entry_gross_fee, exit_gross_fee))
        total_rebate = sum_fees((entry_rebate, exit_rebate))
        net_fee = sum_fees((total_fee, -total_rebate))
        book_pnl = round(closed_pnl - total_fee + funding_pnl, 6)
        net_pnl = round(book_pnl + total_rebate, 6)

        entry_bps = (entry_gross_fee / entry_notional * 10_000) if entry_notional > 0 else 0.0
        exit_bps = (exit_gross_fee / exit_notional * 10_000) if exit_notional > 0 else 0.0
        sym = _norm_hl_symbol(raw_coin)
        settled_str = _fmt_bj_ms(close_ms) if total_rebate > 0 else ""
        en_is_maker = en_makers and not en_takers
        ex_is_maker = ex_makers and not ex_takers
        en_mode = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        ex_mode = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")

        if not net_known:
            book_pnl = net_pnl = 0.0
        records.append(
            {
                **cycle_journal_keys(journal_keys or [f"hl_{tid_str}_{close_ms}"], is_partial),
                "position_events": position_events or [],
                "venue_id": "hyperliquid",
                "venue_name": "Hyperliquid",
                "venue_name_zh": "Hyperliquid",
                "symbol": sym,
                "side": trade_side,
                "qty": round(qty, 8),
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(closed_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": round(book_pnl, 4),
                "total_fee_known": net_known,
                "net_pnl_known": net_known,
                "total_fee_usd": total_fee,
                "total_rebate_usd": total_rebate,
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": net_fee,
                "net_pnl_usd": round(net_pnl, 4),
                "rebate_status": "SETTLED",
                "is_partial_close": is_partial,
                "entry_leg": {
                    "role": "MAKER" if en_is_maker else "TAKER",
                    "mode_code": en_mode,
                    "fee_known": en_known,
                    "fee_bps": round(entry_bps, 2) if en_known else None,
                    "time_ms": open_ms,
                    "avg_price": round(entry_px, 6),
                    "notional_usd": round(entry_notional, 2),
                    "gross_fee_usd": entry_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": entry_rebate,
                    "rebate_pct": 100.0 if entry_rebate > 0 and entry_gross_fee == 0 else (
                        round((entry_rebate / entry_gross_fee) * 100.0, 2) if entry_gross_fee > 0 else 0.0
                    ),
                    "net_fee_usd": sum_fees((entry_gross_fee, -entry_rebate)),
                    "rebate_status": "SETTLED",
                    "settled_at": settled_str,
                },
                "exit_leg": {
                    "role": "MAKER" if ex_is_maker else "TAKER",
                    "mode_code": ex_mode,
                    "fee_known": ex_known,
                    "fee_bps": round(exit_bps, 2) if ex_known else None,
                    "time_ms": close_ms,
                    "avg_price": round(exit_px, 6),
                    "notional_usd": round(exit_notional, 2),
                    "gross_fee_usd": exit_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": exit_rebate,
                    "rebate_pct": 100.0 if exit_rebate > 0 and exit_gross_fee == 0 else (
                        round((exit_rebate / exit_gross_fee) * 100.0, 2) if exit_gross_fee > 0 else 0.0
                    ),
                    "net_fee_usd": sum_fees((exit_gross_fee, -exit_rebate)),
                    "rebate_status": "SETTLED",
                    "settled_at": settled_str,
                },
                "exit_batches": list(exit_batches or []),
            }
        )

    def _flush_hl_lot(coin_key: str, lot: dict[str, Any], *, full_close: bool) -> None:
        exits = lot.get("exits") or []
        if not exits:
            return
        closed_q = sum(float(x["sz"]) for x in exits)
        open_q = float(lot["qty"])
        alloc_ratio = 1.0 if (full_close or open_q <= 1e-12) else min(1.0, closed_q / open_q)
        open_ms = int(lot["open_ms"])
        close_ms = max(int(x["ts"]) for x in exits)
        entry_notional = float(lot["notional"]) * alloc_ratio
        entry_px = (float(lot["notional"]) / open_q) if open_q > 0 else float(exits[0]["px"])
        entry_gross_fee = float(lot["gross_fee"]) * alloc_ratio
        entry_rebate = float(lot["rebate"]) * alloc_ratio
        exit_notional = sum(float(x["notional"]) for x in exits)
        exit_px = (exit_notional / closed_q) if closed_q > 0 else float(exits[-1]["px"])
        exit_gross_fee = sum_fees(float(x["fee_paid"]) for x in exits)
        exit_rebate = sum_fees(float(x["maker_rebate"]) for x in exits)
        events = (
            build_position_events(lot["event_fills"], side=str(exits[-1]["trade_side"]), linear=True)
            if lot["from_flat"] else []
        )
        for fill, event in zip(exits, (e for e in events if e["action"] in {"REDUCE", "CLOSE"})):
            if event["gross_pnl_usd"] is not None:
                fill["closed_pnl"] = event["gross_pnl_usd"]
        closed_pnl_sum = sum(float(x["closed_pnl"]) for x in exits)
        distinct_oids = {str(x["oid"]) for x in exits if x.get("oid")}
        distinct_ts = {int(x["ts"]) for x in exits}
        is_partial = (not full_close) or len(distinct_oids) > 1 or (len(exits) > 1 and len(distinct_ts) > 1)
        hl_batches: list[dict[str, Any]] = []
        hl_by_oid: dict[str, list[dict[str, Any]]] = {}
        for idx_e, x_e in enumerate(exits):
            ok_e = str(x_e.get("oid") or "").strip() or f"ts_{x_e['ts']}_{idx_e}"
            hl_by_oid.setdefault(ok_e, []).append(x_e)
        if len(hl_by_oid) > 1:
            ordered_hl = sorted(hl_by_oid.values(), key=lambda g_e: max(int(y["ts"]) for y in g_e))
            for b_i, g_e in enumerate(ordered_hl):
                bq = sum(float(y["sz"]) for y in g_e)
                bnot = sum(float(y["notional"]) for y in g_e)
                bpx = (bnot / bq) if bq > 0 else float(g_e[-1]["px"])
                bfee = sum_fees(float(y["fee_paid"]) for y in g_e)
                breb = sum_fees(float(y["maker_rebate"]) for y in g_e)
                batch_known = all(y["fee_known"] for y in g_e)
                bnetf = sum_fees((bfee, -breb))
                bgpnl = sum(float(y["closed_pnl"]) for y in g_e)
                bmk = any(bool(y["is_maker"]) for y in g_e)
                btk = any(not bool(y["is_maker"]) for y in g_e)
                bts = max(int(y["ts"]) for y in g_e)
                hl_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": str(g_e[0].get("oid") or ""),
                        "qty": round(bq, 8),
                        "role": "MAKER" if (bmk and not btk) else "TAKER",
                        "mode_code": "MIXED" if (bmk and btk) else ("LIMIT_MAKER" if bmk else "MARKET_TAKER"),
                        "fee_known": batch_known,
                        "fee_bps": round(bfee / bnot * 10_000, 2) if batch_known and bnot > 0 else None,
                        "time_ms": bts,
                        "time_str": _fmt_bj_ms(bts),
                        "avg_price": round(bpx, 6),
                        "notional_usd": round(bnot, 2),
                        "gross_fee_usd": bfee,
                        "discount_saved_usd": 0.0,
                        "discount_asset": "",
                        "rebate_usd": breb,
                        "net_fee_usd": bnetf,
                        "gross_pnl_usd": round(bgpnl, 4),
                        "net_pnl_usd": round(bgpnl - bfee + breb, 4) if batch_known else None,
                    }
                )
        _emit_hl_record(
            coin_key=coin_key,
            raw_coin=str(lot["raw_coin"]),
            trade_side=str(exits[-1]["trade_side"]),
            qty=closed_q,
            open_ms=open_ms,
            close_ms=close_ms,
            entry_px=entry_px,
            exit_px=exit_px,
            entry_notional=entry_notional,
            exit_notional=exit_notional,
            entry_gross_fee=entry_gross_fee,
            exit_gross_fee=exit_gross_fee,
            entry_rebate=entry_rebate,
            exit_rebate=exit_rebate,
            en_known=lot["entry_fees_known"],
            ex_known=all(x["fee_known"] for x in exits),
            net_known=lot["entry_fees_known"] and all(x["fee_known"] for x in exits),
            en_makers=bool(lot["maker_notional"] > 0),
            en_takers=bool(lot["taker_notional"] > 0),
            ex_makers=any(bool(x["is_maker"]) for x in exits),
            ex_takers=any(not bool(x["is_maker"]) for x in exits),
            closed_pnl=closed_pnl_sum,
            tid_str=str(exits[-1]["tid_str"]),
            is_partial=is_partial,
            exit_batches=hl_batches,
            journal_keys=[f"hl_{x['tid_str']}_{x['ts']}" for x in exits],
            position_events=events,
        )

    for idx, fill in enumerate(sorted_fills):
        raw_coin = str(fill.get("coin") or "").strip()
        if not raw_coin or "/" in raw_coin:
            continue
        coin_key = raw_coin.upper()
        px = float(fill.get("px") or 0.0)
        sz = abs(float(fill.get("sz") or 0.0))
        if px <= 0 or sz <= 0:
            continue
        ts = int(fill.get("time") or 0)
        charged = usd_fee(fill.get("fee"), fill.get("feeToken") or "USDC")
        fee_paid = max(0.0, charged or 0.0)
        maker_rebate = max(0.0, -(charged or 0.0))
        crossed = bool(fill.get("crossed", True))
        event_role = ("taker" if crossed else "maker") if fill.get("crossed") is not None else ""
        dir_str = str(fill.get("dir") or "").strip()
        closed_pnl = float(fill.get("closedPnl") or 0.0)
        side_tok = str(fill.get("side") or "").upper()
        tid_str = str(fill.get("tid") or fill.get("oid") or idx)
        oid_str = str(fill.get("oid") or "").strip()

        is_close = ("Close" in dir_str) or (">" in dir_str) or (abs(closed_pnl) > 1e-9)
        if not is_close:
            lot = open_lots.setdefault(
                coin_key,
                {
                    "raw_coin": raw_coin,
                    "qty": 0.0,
                    "closed_qty": 0.0,
                    "notional": 0.0,
                    "gross_fee": 0.0,
                    "rebate": 0.0,
                    "open_ms": float(ts),
                    "maker_notional": 0.0,
                    "taker_notional": 0.0,
                    "from_flat": abs(float(fill.get("startPosition") or 0.0)) <= 1e-12,
                    "entry_fees_known": True,
                    "event_fills": [],
                    "exits": [],
                },
            )
            if (lot["qty"] - lot["closed_qty"]) <= 1e-12 and not lot["exits"]:
                lot["open_ms"] = float(ts)
            lot["raw_coin"] = raw_coin
            lot["entry_fees_known"] &= charged is not None
            lot["event_fills"].append(event_fill(ts, sz, px, True, charged, oid_str, role=event_role))
            lot["qty"] += sz
            lot["notional"] += px * sz
            lot["gross_fee"] = sum_fees((lot["gross_fee"], fee_paid))
            lot["rebate"] = sum_fees((lot["rebate"], maker_rebate))
            if not crossed:
                lot["maker_notional"] += px * sz
            else:
                lot["taker_notional"] += px * sz
            continue

        # Determine closed trade direction: closing Long sells ("A"), closing Short buys ("B")
        if "Long" in dir_str and not dir_str.startswith("Short >"):
            trade_side = "LONG"
        elif "Short" in dir_str and not dir_str.startswith("Long >"):
            trade_side = "SHORT"
        else:
            trade_side = "LONG" if side_tok in {"A", "SELL"} else "SHORT"

        lot = open_lots.get(coin_key)
        rem_open_q = (float(lot["qty"]) - float(lot["closed_qty"])) if lot else 0.0
        if lot and rem_open_q > 1e-12:
            event_gross = closed_pnl if fill.get("closedPnl") not in (None, "") else None
            if sz <= rem_open_q + 1e-9:
                lot["event_fills"].append(event_fill(ts, sz, px, False, charged, oid_str, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "sz": sz,
                        "px": px,
                        "notional": px * sz,
                        "fee_known": charged is not None,
                        "fee_paid": fee_paid,
                        "maker_rebate": maker_rebate,
                        "closed_pnl": closed_pnl,
                        "is_maker": not crossed,
                        "ts": ts,
                        "oid": oid_str,
                        "tid_str": tid_str,
                        "trade_side": trade_side,
                    }
                )
                lot["closed_qty"] += sz
                if float(lot["qty"]) - float(lot["closed_qty"]) <= 1e-9:
                    _flush_hl_lot(coin_key, lot, full_close=True)
                    open_lots.pop(coin_key, None)
            else:
                close_sh = rem_open_q / sz
                open_sh = 1.0 - close_sh
                lot["event_fills"].append(event_fill(ts, rem_open_q, px, False,
                                                    charged * close_sh if charged is not None else None,
                                                    oid_str, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "sz": rem_open_q,
                        "px": px,
                        "notional": px * rem_open_q,
                        "fee_known": charged is not None,
                        "fee_paid": fee_paid * close_sh,
                        "maker_rebate": maker_rebate * close_sh,
                        "closed_pnl": closed_pnl,
                        "is_maker": not crossed,
                        "ts": ts,
                        "oid": oid_str,
                        "tid_str": tid_str,
                        "trade_side": trade_side,
                    }
                )
                lot["closed_qty"] = float(lot["qty"])
                _flush_hl_lot(coin_key, lot, full_close=True)
                rem_sz = sz - rem_open_q
                open_lots[coin_key] = {
                    "raw_coin": raw_coin,
                    "qty": rem_sz,
                    "closed_qty": 0.0,
                    "notional": px * rem_sz,
                    "gross_fee": fee_paid * open_sh,
                    "rebate": maker_rebate * open_sh,
                    "open_ms": float(ts),
                    "maker_notional": (px * rem_sz) if not crossed else 0.0,
                    "taker_notional": (px * rem_sz) if crossed else 0.0,
                    "from_flat": True,
                    "entry_fees_known": charged is not None,
                    "event_fills": [event_fill(ts, rem_sz, px, True,
                                               charged * open_sh if charged is not None else None, oid_str, role=event_role)],
                    "exits": [],
                }
        else:
            if sz > 0:
                entry_px = (px - closed_pnl / sz) if trade_side == "LONG" else (px + closed_pnl / sz)
                if entry_px <= 0:
                    entry_px = px
            else:
                entry_px = px
            _emit_hl_record(
                coin_key=coin_key,
                raw_coin=raw_coin,
                trade_side=trade_side,
                qty=sz,
                open_ms=ts,
                close_ms=ts,
                entry_px=entry_px,
                exit_px=px,
                entry_notional=entry_px * sz,
                exit_notional=px * sz,
                entry_gross_fee=0.0,
                exit_gross_fee=fee_paid,
                entry_rebate=0.0,
                exit_rebate=maker_rebate,
                en_known=False,
                ex_known=charged is not None,
                net_known=charged is not None,
                en_makers=False,
                en_takers=False,
                ex_makers=not crossed,
                ex_takers=crossed,
                closed_pnl=closed_pnl,
                tid_str=tid_str,
                is_partial=False,
            )

    for ck_rem, lot_rem in list(open_lots.items()):
        if lot_rem.get("exits"):
            _flush_hl_lot(ck_rem, lot_rem, full_close=False)

    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
