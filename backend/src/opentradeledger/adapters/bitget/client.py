"""Strictly read-only Bitget REST client (`GET` only, explicit path whitelist).

Supports both Bitget Unified Account (`UTA /api/v3/*`) and Classic Account (`/api/v2/*`),
including live Funding Account assets (`funding-assets`), real-time fee-rate discovery
(`/api/v3/account/fee-rate`), BGB fee deduction savings, order history (`delegateType`
stop-loss/take-profit), and full real-time partner rebate bills (`funding-financial-records`
+ `tax/spot-record`).
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

import httpx

from opentradeledger.adapters.bitget.balances import funding_units
from opentradeledger.adapters.earn import earn_totals
from opentradeledger.adapters.bitget.history import BitgetHistory
from opentradeledger.adapters.bitget.stock_flows import token_pair
from opentradeledger.adapters.bitget.transport import (
    _MISSING,
    BG_WINDOW_MS,
    BitgetApiError,
    _is_fatal_bitget_error,
    _is_valid_bitget_spot_assets,
    _is_valid_bitget_uta_assets,
    valid_funding_assets,
)
from opentradeledger.adapters.bitget.transport import BG_FUTURES_CATEGORIES as BG_FUTURES_CATEGORIES
from opentradeledger.adapters.bitget.transport import (
    BG_HISTORY_MAX_LOOKBACK_MS as BG_HISTORY_MAX_LOOKBACK_MS,
)
from opentradeledger.adapters.bitget.transport import BG_TAX_WINDOW_MS as BG_TAX_WINDOW_MS
from opentradeledger.adapters.stock_channels import classify_spot_stock_token


class BitgetReadOnlyClient(BitgetHistory):
    """Async read-only Bitget client enforcing `GET`-only requests and path whitelisting."""

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        rows = await self._safe_get("/api/v3/market/history-candles", [
            ("category", "SPOT"), ("symbol", asset + "USDT"), ("interval", "1m"),
            ("startTime", open_ms - 1), ("endTime", open_ms + 60_000), ("limit", 2),
        ], signed=False)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, list) and len(row) >= 5 and str(row[0]) == str(open_ms):
                    return str(row[4])
        return None

    async def _flexible_savings(self, warnings):
        positions = []
        params = {"periodType": "flexible", "limit": "100"}
        seen = set()
        while True:
            data = await self._safe_get(
                "/api/v2/earn/savings/assets", params, field_name="earn_positions", warnings=warnings,
            )
            if not isinstance(data, dict) or not isinstance(data.get("resultList"), list):
                return {}
            page = data["resultList"]
            positions.extend(r for r in page if isinstance(r, dict) and r.get("status", "in_holding") == "in_holding")
            if len(page) < 100:
                return earn_totals(positions, "productCoin", "holdAmount", identity="orderId")
            cursor = data.get("endId")
            if not cursor or cursor in seen:
                warnings.append("earn_positions: incomplete page")
                return {}
            seen.add(cursor)
            params["idLessThan"] = cursor

    async def fetch_live_overview_bundle(self) -> dict[str, Any]:
        """Auto-detect UTA v3 vs Classic v2 and fetch live account assets (UTA + Funding), positions, and quotes."""
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        spot_tickers_raw = await self._safe_get(
            "/api/v2/spot/market/tickers",
            signed=False,
            default=[],
            field_name="spot_tickers",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        spot_tickers: dict[str, str] = {"USDT": "1", "USDC": "1", "FDUSD": "1", "USD1": "1"}
        if isinstance(spot_tickers_raw, list):
            for tk in spot_tickers_raw:
                if not isinstance(tk, dict):
                    continue
                sym = str(tk.get("symbol") or "").upper()
                lp = str(tk.get("lastPr") or tk.get("close") or "")
                if sym.endswith("USDT") and lp:
                    spot_tickers[sym[:-4]] = lp

        try:
            uta_assets = await self.get("/api/v3/account/assets")
            if not _is_valid_bitget_uta_assets(uta_assets):
                raise BitgetApiError(200, "/api/v3/account/assets", "MALFORMED", "Malformed Bitget UTA assets payload")
            account_mode = "UTA"
        except Exception as exc:
            if _is_fatal_bitget_error(exc):
                raise
            if isinstance(exc, BitgetApiError) and (
                exc.status_code == 401
                or exc.code
                in (
                    "MALFORMED",
                    "40012",
                    "40009",
                    "400172",
                    "40014",
                    "40001",
                    "40002",
                    "40003",
                    "40004",
                    "40005",
                    "40006",
                    "40007",
                    "40008",
                    "40013",
                    "40037",
                )
            ):
                raise
            uta_assets = None
            account_mode = "CLASSIC"

        if account_mode == "UTA":
            settings = await self._safe_get(
                "/api/v3/account/settings",
                default={},
                field_name="settings",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            funding_assets = await self._safe_get(
                "/api/v3/account/funding-assets",
                default=_MISSING,
                field_name="funding_assets",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            cur_pos = await self._safe_get(
                "/api/v3/position/current-position",
                [("category", "USDT-FUTURES")],
                default={},
                field_name="futures_positions",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            open_ords_res = await self._safe_get(
                "/api/v3/trade/unfilled-orders",
                [("category", "USDT-FUTURES")],
                default={},
                field_name="futures_open_orders",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            open_ords = (
                (open_ords_res.get("list") or [])
                if isinstance(open_ords_res, dict)
                else (open_ords_res if isinstance(open_ords_res, list) else [])
            )
            pos_list = (
                (cur_pos.get("list") or [])
                if isinstance(cur_pos, dict)
                else (cur_pos if isinstance(cur_pos, list) else [])
            )
            uid_val = ""
            if isinstance(settings, dict):
                uid_val = str(settings.get("uid") or settings.get("userId") or "")
            if not uid_val and isinstance(uta_assets, dict):
                uid_val = str(uta_assets.get("uid") or uta_assets.get("userId") or "")
            if funding_assets is _MISSING:
                funding_list: list[dict[str, Any]] = []
            elif not valid_funding_assets(funding_assets):
                if "funding_assets" not in failed_fields:
                    failed_fields.append("funding_assets")
                warnings.append("funding_assets: malformed response structure")
                invalid_wallet_fields.append("funding_assets")
                funding_list = []
            else:
                funding_list = [dict(a) for a in funding_assets]
            stock_bundle = await self._fetch_stock_bundle(
                account_mode="UTA",
                uta_assets=uta_assets,
                funding_assets=funding_list,
                classic_balances=[],
                failed_fields=failed_fields,
                warnings=warnings,
            )
            out_uta: dict[str, Any] = {
                "uid": uid_val,
                "account_mode": "UTA",
                "settings": dict(settings) if isinstance(settings, dict) else {},
                "uta_assets": uta_assets if isinstance(uta_assets, (dict, list)) else {},
                "funding_assets": funding_list,
                "classic_balances": [],
                "futures_accounts": [],
                "futures_positions": [dict(p) for p in (pos_list or []) if isinstance(p, dict)],
                "futures_open_orders": [dict(o) for o in (open_ords or []) if isinstance(o, dict)],
                "spot_tickers": spot_tickers,
                "stock_bundle": stock_bundle,
            }
            if invalid_wallet_fields:
                out_uta["_invalid_wallet_fields"] = invalid_wallet_fields
            if failed_fields:
                out_uta["_failed_fields"] = failed_fields
            if warnings:
                out_uta["_warnings"] = warnings
            return out_uta

        info = await self._safe_get(
            "/api/v2/spot/account/info",
            default={},
            field_name="settings",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        all_bal = await self._safe_get(
            "/api/v2/account/all-account-balance",
            default=_MISSING,
            field_name="classic_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if all_bal is not _MISSING and not isinstance(all_bal, list):
            if "classic_balances" not in failed_fields:
                failed_fields.append("classic_balances")
            warnings.append("classic_balances: malformed response structure")
            all_bal = []
        elif all_bal is _MISSING:
            all_bal = []

        spot_v2_assets = await self._safe_get(
            "/api/v2/spot/account/assets",
            default=_MISSING,
            field_name="spot_assets",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if spot_v2_assets is not _MISSING and not _is_valid_bitget_spot_assets(spot_v2_assets):
            if "spot_assets" not in failed_fields:
                failed_fields.append("spot_assets")
            warnings.append("spot_assets: malformed response structure")
            spot_v2_assets = []
        elif spot_v2_assets is _MISSING:
            spot_v2_assets = []

        mix_acc = await self._safe_get(
            "/api/v2/mix/account/accounts",
            [("productType", "USDT-FUTURES")],
            default=_MISSING,
            field_name="futures_accounts",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if mix_acc is not _MISSING and not isinstance(mix_acc, list):
            if "futures_accounts" not in failed_fields:
                failed_fields.append("futures_accounts")
            warnings.append("futures_accounts: malformed response structure")
            mix_acc = []
        elif mix_acc is _MISSING:
            mix_acc = []

        if {"classic_balances", "spot_assets", "futures_accounts"}.issubset(set(failed_fields)):
            raise BitgetApiError(
                200,
                "/api/v2/spot/account/assets",
                "MALFORMED",
                "; ".join(warnings) or "Malformed Bitget Classic balance payload",
            )
        mix_pos = await self._safe_get(
            "/api/v2/mix/position/all-position",
            [("productType", "USDT-FUTURES"), ("marginCoin", "USDT")],
            default=[],
            field_name="futures_positions",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        mix_open_res = await self._safe_get(
            "/api/v2/mix/order/orders-pending",
            [("productType", "USDT-FUTURES")],
            default={},
            field_name="futures_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        mix_open = (
            (mix_open_res.get("entrustedList") or [])
            if isinstance(mix_open_res, dict)
            else (mix_open_res if isinstance(mix_open_res, list) else [])
        )
        classic_list = [dict(b) for b in (all_bal or []) if isinstance(b, dict)]
        earn = await self._flexible_savings(warnings)
        stock_bundle_classic = await self._fetch_stock_bundle(
            account_mode="CLASSIC",
            uta_assets={},
            funding_assets=[],
            classic_balances=classic_list,
            failed_fields=failed_fields,
            warnings=warnings,
        )
        out_classic: dict[str, Any] = {
            "uid": str((info or {}).get("userId") or (info or {}).get("uid") or ""),
            "account_mode": "CLASSIC",
            "settings": dict(info) if isinstance(info, dict) else {},
            "uta_assets": {},
            "funding_assets": [],
            "classic_balances": classic_list,
            "spot_assets": spot_v2_assets,
            "earn_balances": earn,
            "futures_accounts": [dict(a) for a in (mix_acc or []) if isinstance(a, dict)],
            "futures_positions": [dict(p) for p in (mix_pos or []) if isinstance(p, dict)],
            "futures_open_orders": [dict(o) for o in (mix_open or []) if isinstance(o, dict)],
            "spot_tickers": spot_tickers,
            "stock_bundle": stock_bundle_classic,
        }
        if failed_fields:
            out_classic["_failed_fields"] = failed_fields
        if warnings:
            out_classic["_warnings"] = warnings
        return out_classic

    async def _fetch_stock_bundle(
        self,
        *,
        account_mode: str,
        uta_assets: Any,
        funding_assets: Sequence[dict[str, Any]],
        classic_balances: Sequence[dict[str, Any]],
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Fetch Bitget Stock+ real US stock sub-account & Spot rToken fills (graceful degradation if unopened)."""
        sp_acc = await self._safe_get(
            "/api/v3/stockplus/asset/account",
            default=None,
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        sp_pos_raw = await self._safe_get(
            "/api/v3/stockplus/asset/stock-position",
            default=None,
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        sp_positions = (
            (sp_pos_raw.get("list") or [])
            if isinstance(sp_pos_raw, dict)
            else (sp_pos_raw if isinstance(sp_pos_raw, list) else [])
        )
        sp_executions: list[dict[str, Any]] = []
        sp_transfers: list[dict[str, Any]] = []

        has_sp_equity = False
        if isinstance(sp_acc, dict):
            has_sp_equity = any(
                float(sp_acc.get(k) or 0.0) > 0
                for k in ("totalEquity", "netLiquidationValue", "usdtEquity", "equity", "cashBalance", "available")
            )
        elif isinstance(sp_acc, list) and sp_acc:
            has_sp_equity = True

        if has_sp_equity or sp_positions:
            td_ex = await self._safe_get("/api/v3/stockplus/trade/today-executions", [("limit", 100)], default={})
            hs_ex = await self._safe_get("/api/v3/stockplus/trade/history-executions", [("limit", 100)], default={})
            tr_res = await self._safe_get("/api/v3/stockplus/asset/transfer-records", [("limit", 100)], default={})

            for src_ex in (td_ex, hs_ex):
                rows_ex = (src_ex.get("list") or []) if isinstance(src_ex, dict) else (src_ex if isinstance(src_ex, list) else [])
                for rx in rows_ex or []:
                    if isinstance(rx, dict):
                        sp_executions.append(dict(rx))
            rows_tr = (tr_res.get("list") or []) if isinstance(tr_res, dict) else (tr_res if isinstance(tr_res, list) else [])
            for rtr in rows_tr or []:
                if isinstance(rtr, dict):
                    sp_transfers.append(dict(rtr))

        held_rtokens: set[str] = set()
        uta_arr = (
            (uta_assets.get("assets") or uta_assets.get("list") or [])
            if isinstance(uta_assets, dict)
            else (uta_assets if isinstance(uta_assets, list) else [])
        )
        for ca in uta_arr:
            if isinstance(ca, dict) and float(ca.get("equity") or ca.get("available") or 0.0) > 0:
                c_nm = str(ca.get("coin") or "").strip()
                if classify_spot_stock_token(c_nm, exchange="BITGET"):
                    held_rtokens.add(c_nm.upper())
        for fa in funding_assets:
            if funding_units(fa) > 0:
                c_nm = str(fa.get("coin") or "").strip()
                if classify_spot_stock_token(c_nm, exchange="BITGET"):
                    held_rtokens.add(c_nm.upper())
        for cb in classic_balances:
            c_nm = str(cb.get("coin") or "").strip()
            if float(cb.get("available") or cb.get("usdtBalance") or 0.0) > 0 and classify_spot_stock_token(c_nm, exchange="BITGET"):
                held_rtokens.add(c_nm.upper())

        spot_stock_fills: dict[str, list[dict[str, Any]]] = {}
        for tok in sorted(held_rtokens)[:10]:
            if account_mode == "UTA":
                f_res = await self._safe_get(
                    "/api/v3/trade/fills",
                    [("category", "SPOT"), ("symbol", f"{tok}USDT"), ("limit", 100)],
                    default={},
                )
            else:
                f_res = await self._safe_get(
                    "/api/v2/spot/trade/fills",
                    [("symbol", f"{tok}USDT"), ("limit", 100)],
                    default=[],
                )
            f_rows = (f_res.get("list") or []) if isinstance(f_res, dict) else (f_res if isinstance(f_res, list) else [])
            spot_stock_fills[tok] = [dict(r) for r in (f_rows or []) if isinstance(r, dict)]

        if account_mode == "UTA":
            spot_fr = await self._safe_get(
                "/api/v3/account/fee-rate",
                [("category", "SPOT"), ("symbol", "RNVDAUSDT")],
                default={},
            )
            if not isinstance(spot_fr, dict) or (
                spot_fr.get("makerFeeRate") is None and spot_fr.get("takerFeeRate") is None
            ):
                spot_fr = await self._safe_get(
                    "/api/v3/user/fee-rate",
                    [("category", "SPOT"), ("symbol", "RNVDAUSDT")],
                    default={},
                )
        else:
            spot_fr = await self._safe_get(
                "/api/v2/common/trade-rate",
                [("symbol", "RNVDAUSDT"), ("businessType", "spot")],
                default={},
            )

        return {
            "stockplus_account": dict(sp_acc) if isinstance(sp_acc, dict) else (list(sp_acc) if isinstance(sp_acc, list) else {}),
            "stockplus_positions": [dict(p) for p in (sp_positions or []) if isinstance(p, dict)],
            "stockplus_executions": sp_executions,
            "stockplus_transfers": sp_transfers,
            "spot_stock_fills": spot_stock_fills,
            "spot_stock_fee_rate": dict(spot_fr) if isinstance(spot_fr, dict) else {},
        }

    async def fetch_stock_token_history(
        self, *, account_mode: str, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        uta = account_mode == "UTA"
        path = "/api/v3/trade/fills" if uta else "/api/v2/spot/trade/fills"
        # The exchange exposes at most 90 days of private spot fills.
        now_ms = until_sec * 1000
        start = max(since_sec * 1000, now_ms - 90 * 86400 * 1000 + 1000)
        result = []
        while start <= now_ms:
            end = min(start + BG_WINDOW_MS, now_ms)
            params = {"startTime": start, "endTime": end, "limit": 100}
            if uta:
                params["category"] = "SPOT"
            seen = set()
            while True:
                try:
                    res = await self.get(path, params)
                except (BitgetApiError, httpx.TransportError) as exc:
                    warnings.append(f"stock_token_fills: {exc}")
                    return result
                rows = res.get("list") if isinstance(res, dict) else res
                # UTA explicitly returns a null list on empty pages. Missing fields
                # are a different response and must leave the scan retryable.
                if uta and isinstance(res, dict) and "list" in res and "cursor" in res and rows is None:
                    rows = []
                if not isinstance(rows, list):
                    if not warnings:
                        warnings.append("stock_token_fills: missing Bitget trade list")
                    return result
                if not all(isinstance(r, dict) and r.get("symbol") and (r.get("execId") or r.get("tradeId")) for r in rows):
                    warnings.append("stock_token_fills: invalid Bitget trade")
                    return result
                result.extend(r for r in rows if token_pair(r))
                cursor = res.get("cursor") if uta and isinstance(res, dict) else (rows[-1].get("tradeId") if len(rows) == 100 else None)
                if not cursor and len(rows) < 100:
                    break
                if not isinstance(cursor, (str, int)) or not cursor or cursor in seen:
                    warnings.append("stock_token_fills: Bitget pagination did not advance")
                    return result
                params["cursor" if uta else "idLessThan"] = cursor
                seen.add(cursor)
            start = end + 1
        return result

    async def fetch_stock_cash_history(
        self, *, since_sec: int, until_sec: int, warnings: list[str],
    ) -> list[dict[str, Any]]:
        # Stock+ cash-flow accepts *seconds* and page/size. It is the posted receipt
        # for purchases, sales, transfers, dividends and charges in the stock account.
        result = []
        page = 1
        previous = None
        while True:
            try:
                res = await self.get("/api/v3/stockplus/asset/cash-flow", [
                    ("startTime", since_sec), ("endTime", until_sec), ("page", page), ("size", 500),
                ])
            except (BitgetApiError, httpx.TransportError) as exc:
                warnings.append(f"stockplus_cashflows: {exc}")
                return result
            rows = res.get("list") if isinstance(res, dict) else res
            if not isinstance(rows, list):
                if not warnings:
                    warnings.append("stockplus_cashflows: missing Bitget posting list")
                return result
            if rows and rows == previous:
                warnings.append("stockplus_cashflows: Bitget pagination did not advance")
                return result
            result.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < 500:
                break
            previous = rows
            page += 1
        return result

    async def fetch_perp_catalog(self) -> dict[str, str]:
        """Fetch public USDT-FUTURES contracts and extract `isRwa=YES` stock/commodity perps."""
        from opentradeledger.core.perp_catalog import parse_bitget_perp_catalog

        rows = await self._safe_get(
            "/api/v2/mix/market/contracts",
            [("productType", "USDT-FUTURES")],
            signed=False,
            default=[],
        )
        return parse_bitget_perp_catalog(rows)
