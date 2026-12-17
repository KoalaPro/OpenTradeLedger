"""Strictly read-only Gate.io API v4 signed client with 29-day sliding window backfill."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import httpx

from opentradeledger.adapters.gate.history import GateHistory
from opentradeledger.adapters.gate.stock_markets import MARKETS
from opentradeledger.adapters.gate.transport import (
    _MISSING,
    GateApiHttpError,
    _is_fatal_gate_error,
    _is_valid_gate_futures_account,
    _is_valid_gate_spot_accounts,
    _is_valid_gate_stock_assets,
    _is_valid_gate_unified,
    _is_valid_gate_wallet_total,
    is_unopened_gate_copy_probe,
)
from opentradeledger.adapters.gate.transport import WINDOW_DAYS_SEC as WINDOW_DAYS_SEC
from opentradeledger.adapters.read_transport import READ_RETRY_DELAYS, TRANSIENT_READ_ERRORS
from opentradeledger.adapters.stock_channels import classify_spot_stock_token


class GateReadOnlyClient(GateHistory):
    """HMAC-SHA512 signed read-only REST client for Gate API v4."""

    # ── Live Account, Fee Tier & Active Positions ──────────────────────────────

    async def fetch_live_overview_bundle(self) -> dict[str, Any]:
        warnings: list[str] = []
        failed_fields: list[str] = []
        wallet_total = await self._safe_get(
            "/wallet/total_balance",
            default=_MISSING,
            field_name="wallet_total",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if wallet_total is not _MISSING and not _is_valid_gate_wallet_total(wallet_total):
            if "wallet_total" not in failed_fields:
                failed_fields.append("wallet_total")
            warnings.append("wallet_total: malformed response structure")
            wallet_total = {}
        elif wallet_total is _MISSING:
            wallet_total = {}

        unified = await self._safe_get(
            "/unified/accounts",
            default=_MISSING,
            field_name="unified",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if unified is not _MISSING and not _is_valid_gate_unified(unified):
            if "unified" not in failed_fields:
                failed_fields.append("unified")
            warnings.append("unified: malformed response structure")
            unified = {}
        elif unified is _MISSING:
            unified = {}

        futures_acc = await self._safe_get(
            "/futures/usdt/accounts",
            default=_MISSING,
            field_name="futures_account",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if futures_acc is not _MISSING and not _is_valid_gate_futures_account(futures_acc):
            if "futures_account" not in failed_fields:
                failed_fields.append("futures_account")
            warnings.append("futures_account: malformed response structure")
            futures_acc = {}
        elif futures_acc is _MISSING:
            futures_acc = {}

        spot_accounts = await self._safe_get(
            "/spot/accounts",
            default=_MISSING,
            field_name="spot_accounts",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if spot_accounts is not _MISSING and not _is_valid_gate_spot_accounts(spot_accounts):
            if "spot_accounts" not in failed_fields:
                failed_fields.append("spot_accounts")
            warnings.append("spot_accounts: malformed response structure")
            spot_accounts = []
        elif spot_accounts is _MISSING:
            spot_accounts = []

        futures_pos = await self._safe_get(
            "/futures/usdt/positions",
            default=[],
            field_name="futures_positions",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        futures_open_orders = await self._safe_get(
            "/futures/usdt/orders",
            [("status", "open")],
            default=[],
            field_name="futures_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        futures_price_orders = await self._safe_get(
            "/futures/usdt/price_orders",
            [("status", "open")],
            default=[],
            field_name="futures_price_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        wallet_fee = await self._safe_get(
            "/wallet/fee",
            default={},
            field_name="wallet_fee",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        account_detail = await self._safe_get(
            "/account/detail",
            default={},
            field_name="account_detail",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        stock_assets = await self._safe_get(
            "/stock/users/assets",
            default=_MISSING,
            field_name="stock_assets",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if stock_assets is not _MISSING and not _is_valid_gate_stock_assets(stock_assets):
            if "stock_assets" not in failed_fields:
                failed_fields.append("stock_assets")
            warnings.append("stock_assets: malformed response structure")
            stock_assets = {}
        elif stock_assets is _MISSING:
            stock_assets = {}
        stock_positions = await self._stock_positions_by_market(failed_fields, warnings)
        stock_open_orders = await self._safe_get(
            "/stock/orders",
            default={},
            field_name="stock_open_orders",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        stock_fee_rates = await self._safe_get(
            "/stock/fee-rate",
            default={},
            field_name="stock_fee_rates",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        copy_probe = await self.probe_copy_trading_positions(
            failed_fields=failed_fields,
            warnings=warnings,
        )

        active_f_pos = [
            p for p in (futures_pos if isinstance(futures_pos, list) else [])
            if float(p.get("size") or 0) != 0
        ]

        spot_stock_tickers: dict[str, str] = {}
        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        uni_balances = unified.get("balances") if isinstance(unified, dict) else None
        if isinstance(uni_balances, dict):
            for ccy_k, b_obj in uni_balances.items():
                if not isinstance(b_obj, dict):
                    continue
                qty_v = float(b_obj.get("available") or 0) + float(b_obj.get("freeze") or b_obj.get("locked") or 0)
                if qty_v <= 0:
                    continue
                t_info = classify_spot_stock_token(str(ccy_k), exchange="GATE")
                if not t_info:
                    continue
                tok_s = t_info["token_symbol"]
                pair_s = f"{tok_s}_USDT"
                tk_res = await self._safe_get(
                    "/spot/tickers",
                    [("currency_pair", pair_s)],
                    default=[],
                    signed=False,
                    field_name="spot_stock_bundle",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(tk_res, list) and tk_res and isinstance(tk_res[0], dict) and tk_res[0].get("last"):
                    spot_stock_tickers[tok_s] = str(tk_res[0]["last"])
                tr_res = await self._safe_get(
                    "/spot/my_trades",
                    [("currency_pair", pair_s), ("limit", 100)],
                    default=[],
                    field_name="spot_stock_bundle",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(tr_res, list):
                    spot_stock_trades[tok_s] = [dict(r) for r in tr_res if isinstance(r, dict)]

        unwrapped_stock_assets = (
            stock_assets["data"]
            if (isinstance(stock_assets, dict) and "data" in stock_assets)
            else stock_assets
        )
        out: dict[str, Any] = {
            "wallet_total": wallet_total if isinstance(wallet_total, dict) else {},
            "unified": unified if isinstance(unified, dict) else {},
            "futures_account": futures_acc if isinstance(futures_acc, dict) else {},
            "spot_accounts": [dict(r) for r in spot_accounts if isinstance(r, dict)] if isinstance(spot_accounts, list) else [],
            "futures_positions": active_f_pos,
            "futures_open_orders": futures_open_orders if isinstance(futures_open_orders, list) else [],
            "futures_price_orders": futures_price_orders if isinstance(futures_price_orders, list) else [],
            "wallet_fee": wallet_fee if isinstance(wallet_fee, dict) else {},
            "account_detail": account_detail if isinstance(account_detail, dict) else {},
            "stock_assets": dict(unwrapped_stock_assets) if isinstance(unwrapped_stock_assets, dict) else {},
            "stock_positions": stock_positions,
            "stock_open_orders": ((stock_open_orders.get("data") or {}).get("list") or [])
            if isinstance(stock_open_orders, dict)
            else [],
            "stock_fee_rates": ((stock_fee_rates.get("data") or {}).get("list") or [])
            if isinstance(stock_fee_rates, dict)
            else [],
            "spot_stock_bundle": {
                "tickers": spot_stock_tickers,
                "trades": spot_stock_trades,
            },
            "copy_trading_probe": copy_probe,
        }
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _stock_position_page(self, market):
        path = "/stock/positions"
        # Throttling and transport failures share the same per-page attempt budget.
        for attempt in range(len(READ_RETRY_DELAYS) + 1):
            delay = self._last_stock_page_request.get(path, 0.0) + 0.35 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_stock_page_request[path] = time.monotonic()
            try:
                response = await self._get_once(path, [("exchange", market.lower())], signed=True)
                if isinstance(response, dict) and response.get("label"):
                    raise GateApiHttpError(200, path, response)
                return response
            except GateApiHttpError as exc:
                label = exc.detail.get("label") if isinstance(exc.detail, dict) else ""
                if (exc.status_code != 429 and label != "TOO_MANY_REQUESTS") or attempt == len(READ_RETRY_DELAYS):
                    raise
                await asyncio.sleep(2 ** attempt)
            except TRANSIENT_READ_ERRORS:
                if attempt == len(READ_RETRY_DELAYS):
                    raise
                await asyncio.sleep(READ_RETRY_DELAYS[attempt])

    async def _stock_positions_by_market(self, failed_fields, warnings):
        positions = {}
        for market in MARKETS:
            field = f"stock_positions:{market}"
            try:
                response = await self._stock_position_page(market)
            except (GateApiHttpError, httpx.TransportError) as exc:
                failed_fields.append(field)
                warnings.append(f"{field}: {exc}")
                continue
            data = response.get("data") if isinstance(response, dict) else response
            rows = data.get("list") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("symbol") for r in rows):
                failed_fields.append(field)
                warnings.append(f"{field}: missing Gate position list")
                continue
            for row in rows:
                # Some servers may return multiple markets even with the filter.
                # Keep the row only for its own exchange, preserving leading zeroes.
                exchange = str(row.get("exchange") or market).strip().upper()
                if exchange == market:
                    positions[(market, row["symbol"])] = {**row, "exchange": market.lower()}
        return list(positions.values())

    async def fetch_contract_specs(self) -> dict[str, dict[str, Any]]:
        rows = await self._safe_get("/futures/usdt/contracts", default=[], signed=False)
        out: dict[str, dict[str, Any]] = {}
        if isinstance(rows, list):
            for item in rows:
                name = str(item.get("name") or "").strip()
                if name:
                    out[name] = item
        return out

    async def probe_copy_trading_positions(
        self,
        *,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        try:
            data = await self.raw_get("/copy_trading/positions")
            items = (data.get("data") or {}).get("list") if isinstance(data, dict) else data
            return {
                "accessible": True,
                "reason": "OK",
                "positions": items if isinstance(items, list) else [],
            }
        except Exception as exc:
            if _is_fatal_gate_error(exc):
                raise
            label = ""
            status_code = getattr(exc, "status_code", 0)
            detail = getattr(exc, "detail", None)
            if isinstance(detail, dict):
                label = str(detail.get("label") or detail.get("message") or "")
            warning = f"copy_trading_probe: {exc}"
            if is_unopened_gate_copy_probe(warning):
                return {"accessible": False, "reason": "permission not open yet", "positions": []}
            if warnings is not None:
                warnings.append(warning)
            if failed_fields is not None and "copy_trading_probe" not in failed_fields:
                failed_fields.append("copy_trading_probe")
            return {
                "accessible": False,
                "reason": label or (f"HTTP_{status_code}" if status_code else str(exc)),
                "positions": [],
            }
