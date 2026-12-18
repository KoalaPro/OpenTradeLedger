"""Strictly read-only Hyperliquid Info API client (`0x` public wallet address, zero private keys).

Security guarantee:
  - Only `POST /info` with explicitly whitelisted read-only `type` values is permitted.
  - `/exchange` (order/cancel/withdraw) and any signed action payloads are hard-blocked by `readonly_guard`.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from typing import Any, Callable, Optional

import httpx

from opentradeledger.adapters.balance_validation import is_finite_number
from opentradeledger.adapters.hyperliquid.executions import TZ_UTC8 as TZ_UTC8
from opentradeledger.adapters.hyperliquid.executions import (
    normalize_hyperliquid_closed_trades as normalize_hyperliquid_closed_trades,
)
from opentradeledger.adapters.hyperliquid.records import _HL_QUOTE_STABLES, funding_record_key
from opentradeledger.adapters.hyperliquid.records import _norm_hl_symbol as _norm_hl_symbol
from opentradeledger.adapters.hyperliquid.records import (
    cached_hyperliquid_stock_pairs as cached_hyperliquid_stock_pairs,
)
from opentradeledger.adapters.hyperliquid.records import (
    resolve_hyperliquid_spot_market as resolve_hyperliquid_spot_market,
)
from opentradeledger.adapters.hyperliquid.records import (
    resolve_hyperliquid_spot_price as resolve_hyperliquid_spot_price,
)
from opentradeledger.adapters.hyperliquid.records import standalone_perp_equity as standalone_perp_equity
from opentradeledger.adapters.hyperliquid.earn import lending_state, staking_units
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.core.account_partition import AccountIdentityError, normalize_evm_address
from opentradeledger.security.readonly_guard import assert_readonly_request

HYPERLIQUID_ALLOWED_POST_PATHS: tuple[str, ...] = ("/info",)
HYPERLIQUID_ALLOWED_INFO_TYPES: tuple[str, ...] = (
    "clearinghouseState",
    "spotClearinghouseState",
    "userFills",
    "userFillsByTime",
    "userFunding",
    "userNonFundingLedgerUpdates",
    "userVaultEquities",
    "delegatorSummary",
    "borrowLendUserState",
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
            or not is_finite_number(res["marginSummary"].get("accountValue"))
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
                or not is_finite_number(bal.get("total"))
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

    async def get_earn_state(self, warnings):
        result = {"staking_hype": "0", "lending": {}}
        for query, key, parse in (("delegatorSummary", "staking_hype", staking_units),
                                  ("borrowLendUserState", "lending", lending_state)):
            try:
                data = await self.request_info({"type": query, "user": self.wallet_address})
                result[key] = parse(data)
            except (HyperliquidApiError, httpx.HTTPError, ValueError):
                result.setdefault("_earn_unavailable", []).append(key)
                warnings.append(f"Hyperliquid {query} unavailable. 质押或借贷信息不完整。")
        return result

    async def get_vault_equities(self) -> list[dict[str, Any]]:
        res = await self.request_info({"type": "userVaultEquities", "user": self.wallet_address})
        if not isinstance(res, list):
            raise HyperliquidApiError("Malformed userVaultEquities payload")
        out: list[dict[str, Any]] = []
        for r in res:
            if not isinstance(r, dict) or "equity" not in r or not is_finite_number(r.get("equity")):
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
        earn = {}
        if "spot" in failed_fields:
            vault_equities = []
            failed_fields.extend(["staking_hype", "lending", "lending_tokens", "vault_equities"])
        else:
            earn = await self.get_earn_state(warnings)
            vault_equities = await _opt_aux("vault_equities", self.get_vault_equities(), [])
            if float(earn["staking_hype"]) > 0 or vault_equities:
                confirmed = await self.get_spot_state()

                def quantities(state):
                    return {str(b.get("token", b["coin"])): float(b["total"]) for b in state["balances"]
                            if (float(earn["staking_hype"]) and b["coin"].upper() == "HYPE")
                            or (vault_equities and b["coin"].upper() == "USDC")}

                if quantities(spot) != quantities(confirmed):
                    raise HyperliquidApiError("Spot balance changed during Earn query. Retry on next sync.")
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

        earn["lending_tokens"] = {
            str(t["index"]): str(t["name"]).upper() for t in spot_meta.get("tokens", [])
            if isinstance(t, dict) and t.get("name") and str(t.get("index")) in earn.get("lending", {})
        }
        out: dict[str, Any] = {
            **address_info,
            "venue_id": "hyperliquid",
            "wallet_address": self.wallet_address,
            "clearinghouse": clearinghouse,
            "spot": spot,
            **earn,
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
        if pair_id in volumes or not is_finite_number(volume) or float(volume) < 0:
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
