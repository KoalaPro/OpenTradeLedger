"""Strictly read-only Binance (币安) REST client (`GET` only, explicit path whitelist).

Supports both Binance Unified / Portfolio Margin (`https://papi.binance.com`) and
Classic USD-M Futures (`https://fapi.binance.com`) accounts, plus Spot/SAPI read-only ledgers.
"""

from __future__ import annotations

import time
from typing import Any, Optional, Sequence

from opentradeledger.adapters.binance.earn import flexible_positions, spot_units
from opentradeledger.adapters.binance.history import BinanceHistory
from opentradeledger.adapters.binance.hk_stocks import HK, fetch_hk_equities, hk_token_catalog
from opentradeledger.adapters.binance.stock_catalog import binance_stock_catalog
from opentradeledger.adapters.binance.transport import (
    _MISSING,
    SAPI_30D_WINDOW_MS,
    BinanceApiError,
    _is_fatal_binance_error,
    _is_valid_binance_fapi_account,
    _is_valid_binance_papi_account,
    _is_valid_binance_spot_account,
    valid_wallet_balances,
)
from opentradeledger.adapters.binance.transport import C2C_HISTORY_MS as C2C_HISTORY_MS
from opentradeledger.adapters.binance.transport import C2C_PATH as C2C_PATH
from opentradeledger.adapters.binance.transport import C2C_UNSETTLED_STATUSES as C2C_UNSETTLED_STATUSES
from opentradeledger.adapters.binance.transport import CAPITAL_WINDOW_MS as CAPITAL_WINDOW_MS
from opentradeledger.adapters.binance.transport import INCOME_WINDOW_MS as INCOME_WINDOW_MS
from opentradeledger.adapters.binance.transport import TRANSFER_HISTORY_MS as TRANSFER_HISTORY_MS
from opentradeledger.adapters.binance.transport import UM_TRADE_WINDOW_MS as UM_TRADE_WINDOW_MS
from opentradeledger.adapters.binance.transport import _parse_utc_str_ms as _parse_utc_str_ms
from opentradeledger.adapters.binance.transport import valid_spot_balances as valid_spot_balances
from opentradeledger.adapters.spot_trade_activity import discovery_batch
from opentradeledger.adapters.stock_channels import _KNOWN_CRYPTO_EXCLUSIONS, classify_spot_stock_token
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS


class BinanceReadOnlyClient(BinanceHistory):
    """HMAC-SHA256 hex signed strictly read-only client for Binance Spot/SAPI + PAPI/FAPI."""

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        end_ms = open_ms + 59_999
        try:
            rows = await self.raw_get(
                "/api/v3/klines",
                [("symbol", asset + "USDT"), ("interval", "1m"), ("startTime", open_ms),
                 ("endTime", end_ms), ("limit", 1)],
                signed=False,
            )
        except BinanceApiError as exc:
            if exc.status_code == 400:
                return None
            raise
        if isinstance(rows, list):
            for row in rows:
                if (isinstance(row, list) and len(row) >= 7 and str(row[0]) == str(open_ms)
                        and str(row[6]) == str(end_ms)):
                    return str(row[4])
        return None

    async def fetch_bnb_daily_prices(self, *, full_history: bool = False) -> dict[str, str]:
        limit = 450 if full_history else 14
        rows = await self._safe_get(
            "/api/v3/klines",
            [("symbol", "BNBUSDT"), ("interval", "1d"), ("limit", limit)],
            signed=False,
            default=[],
        )
        out: dict[str, str] = {}
        if isinstance(rows, list):
            for kl in rows:
                if isinstance(kl, (list, tuple)) and len(kl) >= 5:
                    open_ms = int(kl[0])
                    close_px = str(kl[4])
                    # Store both UTC date and Beijing date keys for seamless lookup
                    utc_day = time.strftime("%Y-%m-%d", time.gmtime(open_ms / 1000.0))
                    bj_day = time.strftime("%Y-%m-%d", time.gmtime(open_ms / 1000.0 + 8 * 3600))
                    out[utc_day] = close_px
                    out[bj_day] = close_px
        tk = await self._safe_get(
            "/api/v3/ticker/price",
            [("symbol", "BNBUSDT")],
            signed=False,
            default={},
        )
        if isinstance(tk, dict) and tk.get("price"):
            out["LIVE"] = str(tk["price"])
        return out

    async def fetch_live_overview_bundle(self, *, previous_stock_bundle: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        self._pagination_warnings = []
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        spot_acc: Any = {}
        try:
            raw_spot = await self.raw_get("/api/v3/account", [("omitZeroBalances", "true")])
            if not _is_valid_binance_spot_account(raw_spot):
                failed_fields.append("spot_balances")
                warnings.append("spot_balances: malformed response structure")
                invalid_wallet_fields.append("spot_balances")
            else:
                spot_acc = raw_spot
        except Exception as sp_exc:
            if _is_fatal_binance_error(sp_exc):
                raise
            if isinstance(sp_exc, BinanceApiError) and isinstance(sp_exc.detail, dict):
                if sp_exc.detail.get("code") in (-1021, -1022, -2014):
                    raise
            failed_fields.append("spot_balances")
            warnings.append(f"spot_balances: {sp_exc}")

        raw_wallet_bal = await self._safe_get(
            "/sapi/v1/asset/wallet/balance",
            [("quoteAsset", "USDT")],
            default=_MISSING,
            field_name="wallet_balances",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        if raw_wallet_bal is _MISSING:
            wallet_bal: list[dict[str, Any]] = []
        elif not valid_wallet_balances(raw_wallet_bal):
            if "wallet_balances" not in failed_fields:
                failed_fields.append("wallet_balances")
            warnings.append("wallet_balances: malformed response structure")
            invalid_wallet_fields.append("wallet_balances")
            wallet_bal = []
        else:
            wallet_bal = raw_wallet_bal

        bnb_burn = await self._safe_get(
            "/sapi/v1/bnbBurn",
            default={},
            field_name="bnb_burn",
            failed_fields=failed_fields,
            warnings=warnings,
        )

        account_mode = "PAPI"
        futures_balances: list[dict[str, Any]] = []
        futures_positions: list[dict[str, Any]] = []
        futures_open_orders: list[dict[str, Any]] = []
        pm_account: dict[str, Any] = {}

        papi_acc: Any = None
        papi_err: Optional[Exception] = None
        try:
            papi_acc = await self.raw_get("/papi/v1/account")
            if not _is_valid_binance_papi_account(papi_acc):
                papi_err = BinanceApiError(200, "/papi/v1/account", "Malformed PAPI account payload")
                papi_acc = None
        except Exception as exc:
            if _is_fatal_binance_error(exc):
                raise
            if isinstance(exc, BinanceApiError) and isinstance(exc.detail, dict):
                if exc.detail.get("code") in (-1021, -1022, -2014):
                    raise
            papi_err = exc

        if _is_valid_binance_papi_account(papi_acc):
            pm_account = dict(papi_acc)
            if "accountEquity" not in pm_account and "actualEquity" in pm_account:
                pm_account["accountEquity"] = str(pm_account.get("actualEquity") or "0")
            bal_res = await self._safe_get(
                "/papi/v1/balance",
                default=[],
                field_name="futures_balances",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(bal_res, list):
                futures_balances = [dict(b) for b in bal_res if isinstance(b, dict)]
            um_acc = await self._safe_get(
                "/papi/v1/um/account",
                default={},
                field_name="futures_positions",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(um_acc, dict):
                for p in um_acc.get("positions") or []:
                    if abs(float(p.get("positionAmt") or 0)) > 0:
                        futures_positions.append(dict(p))
            oo_res = await self._safe_get(
                "/papi/v1/um/openOrders",
                default=[],
                field_name="futures_open_orders",
                failed_fields=failed_fields,
                warnings=warnings,
            )
            if isinstance(oo_res, list):
                futures_open_orders = [dict(o) for o in oo_res if isinstance(o, dict)]
        else:
            fapi_acc: Any = None
            fapi_err: Optional[Exception] = None
            try:
                fapi_acc = await self.raw_get("/fapi/v2/account")
                if not _is_valid_binance_fapi_account(fapi_acc):
                    fapi_err = BinanceApiError(200, "/fapi/v2/account", "Malformed FAPI account payload")
                    fapi_acc = None
            except Exception as f_exc:
                if _is_fatal_binance_error(f_exc):
                    raise
                if isinstance(f_exc, BinanceApiError) and isinstance(f_exc.detail, dict):
                    if f_exc.detail.get("code") in (-1021, -1022, -2014):
                        raise
                fapi_err = f_exc
            if fapi_acc is None:
                warnings.append(f"futures_account: papi={papi_err}; fapi={fapi_err}")
                for fk in ("pm_account", "futures_balances", "futures_positions", "futures_open_orders"):
                    if fk not in failed_fields:
                        failed_fields.append(fk)
            else:
                account_mode = "FAPI"
                pm_account = {
                    "accountEquity": str(
                        fapi_acc.get("totalMarginBalance")
                        if fapi_acc.get("totalMarginBalance") is not None
                        else (fapi_acc.get("totalWalletBalance") or "0")
                    ),
                    "totalAvailableBalance": str(fapi_acc.get("availableBalance") or "0"),
                }
                for a in fapi_acc.get("assets") or []:
                    if isinstance(a, dict) and abs(float(a.get("walletBalance") or 0)) > 0:
                        futures_balances.append(dict(a))
                pos_risk = await self._safe_get(
                    "/fapi/v2/positionRisk",
                    default=[],
                    field_name="futures_positions",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(pos_risk, list):
                    for p in pos_risk:
                        if abs(float(p.get("positionAmt") or 0)) > 0:
                            futures_positions.append(dict(p))
                oo_res = await self._safe_get(
                    "/fapi/v1/openOrders",
                    default=[],
                    field_name="futures_open_orders",
                    failed_fields=failed_fields,
                    warnings=warnings,
                )
                if isinstance(oo_res, list):
                    futures_open_orders = [dict(o) for o in oo_res if isinstance(o, dict)]

        # Enrich any open positions missing markPrice via public futures ticker
        for pos in futures_positions:
            if not float(pos.get("markPrice") or 0) and pos.get("symbol"):
                tk_p = await self._safe_get(
                    "/fapi/v1/ticker/price",
                    [("symbol", str(pos["symbol"]))],
                    signed=False,
                    default={},
                )
                if isinstance(tk_p, dict) and tk_p.get("price"):
                    pos["markPrice"] = str(tk_p["price"])

        spot_balances = [
            dict(b)
            for b in ((spot_acc or {}).get("balances") or [])
            if (float(b.get("free") or 0) + float(b.get("locked") or 0)) > 0
        ]
        earn = {}
        if any(float(w.get("balance") or 0) > 0 and any(k in w["walletName"].upper() for k in ("EARN", "SAVING"))
               for w in wallet_bal):
            earn = await flexible_positions(self, warnings)
        units = spot_units({"spot_balances": spot_balances, "earn_balances": earn})
        held = [{"asset": a, "free": str(q), "locked": "0"} for a, q in units.items()]
        spot_tickers: dict[str, str] = {"USDT": "1", "USDC": "1", "FDUSD": "1", "USD1": "1"}
        symbols = {a + "USDT": a for a in units if a not in spot_tickers}
        if len(symbols) > 15:
            quotes = await self._safe_get("/api/v3/ticker/price", signed=False, default=[])
            for quote in quotes if isinstance(quotes, list) else ():
                if isinstance(quote, dict) and quote.get("symbol") in symbols and quote.get("price"):
                    spot_tickers[symbols[quote["symbol"]]] = str(quote["price"])
        else:
            for pair, asset in symbols.items():
                quote = await self._safe_get("/api/v3/ticker/price", [("symbol", pair)], signed=False, default={})
                if isinstance(quote, dict) and quote.get("price"):
                    spot_tickers[asset] = str(quote["price"])

        spot_comm_rates: dict[str, str] = {}
        if isinstance(spot_acc, dict):
            cr_obj = spot_acc.get("commissionRates")
            if isinstance(cr_obj, dict) and (cr_obj.get("maker") is not None or cr_obj.get("taker") is not None):
                spot_comm_rates = {
                    "maker": str(cr_obj.get("maker") or "0"),
                    "taker": str(cr_obj.get("taker") or "0"),
                }
            elif spot_acc.get("makerCommission") is not None or spot_acc.get("takerCommission") is not None:
                spot_comm_rates = {
                    "maker": str(float(spot_acc.get("makerCommission") or 0) / 10000.0),
                    "taker": str(float(spot_acc.get("takerCommission") or 0) / 10000.0),
                }

        stock_bundle = await self._fetch_stock_bundle(
            held, previous=previous_stock_bundle,
            account_uid=str((spot_acc or {}).get("uid") or ""),
            spot_comm_rates=spot_comm_rates,
            failed_fields=failed_fields,
            warnings=warnings,
        )

        catalog = binance_stock_catalog(stock_bundle.get("tokenized_assets", []))
        for balance in held:
            asset = balance["asset"]
            info = classify_spot_stock_token(asset, exchange="BINANCE", dynamic_catalog=catalog)
            if asset in spot_tickers or not info or info.get("stock_market") != "HK":
                continue
            for quote in ("USDT", "USDC"):
                ticker = await self._safe_get("/api/v3/ticker/price", [("symbol", asset + quote)], signed=False)
                if isinstance(ticker, dict) and ticker.get("price"):
                    spot_tickers[asset] = str(ticker["price"])
                    break

        out: dict[str, Any] = {
            "uid": int((spot_acc or {}).get("uid") or 0),
            "account_mode": account_mode,
            "bnb_burn": dict(bnb_burn) if isinstance(bnb_burn, dict) else {},
            "wallet_balances": [dict(w) for w in (wallet_bal or []) if isinstance(w, dict)],
            "spot_balances": spot_balances,
            "earn_balances": earn,
            "spot_tickers": spot_tickers,
            "pm_account": pm_account,
            "futures_balances": futures_balances,
            "futures_positions": futures_positions,
            "futures_open_orders": futures_open_orders,
            "stock_bundle": stock_bundle,
        }
        if invalid_wallet_fields:
            out["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _fetch_equity_receipts(self, *, now_ms: int, warnings: list[str]) -> dict[str, list]:
        # Both signed endpoints report this account's balance changes. The
        # bStocks corporate-action path is an alias of the equity endpoint.
        streams = {
            "tokenized_conversions": ("/sapi/v1/equity/tokenized/history", "rows"),
            "corporate_actions": ("/sapi/v1/equity/corp-action/history", "items"),
        }
        result = {}
        for key, (path, field) in streams.items():
            conversion = field == "rows"
            params = ([("size", 100), ("startTime", max(0, now_ms - 365 * 86400_000)), ("endTime", now_ms)]
                      if conversion else [("limit", 100)])
            cursor = []
            seen = set()
            result[key] = []
            while True:
                try:
                    payload = await self.raw_get(path, [*params, *cursor])
                except BinanceApiError as exc:
                    warnings.append(f"{key}: {exc}")
                    if _is_fatal_binance_error(exc):
                        return result
                    break
                if payload == []:
                    break
                batch = payload.get(field) if isinstance(payload, dict) else None
                if not isinstance(batch, list):
                    warnings.append(f"{key}: malformed history page")
                    break
                result[key].extend(r for r in batch if isinstance(r, dict))
                if conversion:
                    if payload.get("hasMore") is False or (not payload.get("hasMore") and not batch):
                        break
                    next_cursor = [("lastId", payload.get("nextLastId"))]
                else:
                    if payload.get("nextTime") is None and payload.get("nextId") is None:
                        break
                    next_cursor = [("lastTime", payload.get("nextTime")), ("lastId", payload.get("nextId"))]
                cursor_key = tuple(str(value) for _, value in next_cursor)
                if not all(v.isdecimal() and int(v) > 0 for v in cursor_key) or cursor_key in seen or not batch:
                    warnings.append(f"{key}: incomplete history, cursor did not advance")
                    break
                cursor = next_cursor
                seen.add(cursor_key)
        return result

    async def _fetch_stock_bundle(
        self,
        spot_balances: Sequence[dict[str, Any]],
        *,
        previous: Optional[dict[str, Any]] = None,
        account_uid: str = "",
        spot_comm_rates: Optional[dict[str, str]] = None,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Fetch personal equity activity and verified bStock markets."""
        now_ms = self._now_ms()
        equity_trades_res = await self._safe_get(
            "/sapi/v1/equity/trade/history",
            [("startTime", max(0, now_ms - SAPI_30D_WINDOW_MS)), ("endTime", now_ms), ("size", 100)],
            default=[],
            field_name="stock_bundle",
            failed_fields=failed_fields,
            warnings=warnings,
        )
        equity_trades: list[dict[str, Any]] = []
        if isinstance(equity_trades_res, list):
            equity_trades = [dict(r) for r in equity_trades_res if isinstance(r, dict)]
        elif isinstance(equity_trades_res, dict):
            rows_eq = equity_trades_res.get("rows") or equity_trades_res.get("list") or equity_trades_res.get("data") or []
            if isinstance(rows_eq, list):
                equity_trades = [dict(r) for r in rows_eq if isinstance(r, dict)]

        equity_open_orders_res = await self._safe_get("/sapi/v1/equity/order/open-orders", default=[])
        equity_open_orders = (
            [dict(o) for o in equity_open_orders_res if isinstance(o, dict)]
            if isinstance(equity_open_orders_res, list)
            else []
        )

        # Fetch live quotes for any equity symbol with trade history
        eq_syms = sorted({str(t.get("symbol") or "").strip().upper() for t in equity_trades if t.get("symbol")})
        equity_quotes: dict[str, dict[str, Any]] = {}
        for esym in eq_syms[:20]:
            q_res = await self._safe_get("/sapi/v1/equity/market/quote", [("symbol", esym)], default={})
            if isinstance(q_res, dict) and q_res:
                equity_quotes[esym] = dict(q_res)

        previous = previous or {}
        if previous.get("account_uid") and previous["account_uid"] != account_uid:
            previous = {}
        candidate_spot_assets = [
            str(sb.get("asset") or "").strip().upper()
            for sb in spot_balances
            if str(sb.get("asset") or "").strip().upper() not in _KNOWN_CRYPTO_EXCLUSIONS
        ]
        tokenized_assets: list[dict[str, Any]] = []
        dyn_cat: dict[str, dict[str, Any]] = {}
        tracked = set(previous.get("spot_stock_trades") or {}) | set(previous.get("tracked_stock_assets") or ())
        ta_res = await self._safe_get("/sapi/v1/equity/market/tokenized-assets", signed=False, default=[])
        rows_ta = (
            ta_res
            if isinstance(ta_res, list)
            else ((ta_res.get("data") or ta_res.get("list") or []) if isinstance(ta_res, dict) else [])
        )
        tokenized_assets = [dict(row) for row in rows_ta if isinstance(row, dict)]
        hk_snapshot = await fetch_hk_equities(
            self._safe_get, now_ms, (previous.get("hk_equity") or {}) if account_uid and previous.get("account_uid") == account_uid else {},
            warnings if warnings is not None else [],
        )
        hk_assets = await self._safe_get(HK + "/market/tokenized-assets", signed=False, default=[])
        hk_rows = hk_token_catalog(hk_assets if isinstance(hk_assets, list) else [], hk_snapshot["conversions"])
        known_assets = {r.get("assetCode"): r for r in tokenized_assets if r.get("assetCode")}
        for hk_row in hk_rows:
            if hk_row["assetCode"] in known_assets:
                known_assets[hk_row["assetCode"]].update(hk_row)
            else:
                tokenized_assets.append(hk_row)
        dyn_cat = binance_stock_catalog(tokenized_assets)
        for row in [*(previous.get("tokenized_assets") or []), *(previous.get("flow_tokenized_assets") or [])]:
            for asset, details in binance_stock_catalog([row]).items():
                if asset in tracked and asset not in dyn_cat:
                    tokenized_assets.append(row)
                    dyn_cat[asset] = details

        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        for index, cand in enumerate(candidate_spot_assets):
            info = classify_spot_stock_token(cand, exchange="BINANCE", dynamic_catalog=dyn_cat)
            if info and (index < 15 or info.get("stock_market") == "HK"):
                tr_rows = await self._safe_get("/api/v3/myTrades", [("symbol", f"{cand}USDT"), ("limit", 500)], default=[])
                if not tr_rows:
                    tr_rows = await self._safe_get("/api/v3/myTrades", [("symbol", f"{cand}USDC"), ("limit", 500)], default=[])
                if isinstance(tr_rows, list):
                    spot_stock_trades[cand] = [dict(r) for r in tr_rows if isinstance(r, dict)]

        # The extra history is used only for cash activity. Keep the existing
        # cost-basis snapshot independent of pagination and the second market.
        monitored = {asset for asset in tracked.union(candidate_spot_assets)
                     if classify_spot_stock_token(asset, exchange="BINANCE", dynamic_catalog=dyn_cat)}
        universe = set(VENUE_STOCK_LISTINGS["BINANCE"]) | set(dyn_cat)
        discover = discovery_batch(universe, monitored, previous.get("stock_scan_after") or "")
        next_ids = dict(previous.get("stock_trade_cursors") or {}) if account_uid else {}
        flow_trades: dict[str, list[dict[str, Any]]] = {}
        for asset in [*sorted(monitored), *discover]:
            for quote in ("USDT", "USDC"):
                pair = asset + quote
                cursor = int(next_ids.get(pair) or 0)
                while True:
                    try:
                        page = await self.raw_get("/api/v3/myTrades", [("symbol", pair), ("fromId", cursor), ("limit", 1000)])
                    except BinanceApiError as exc:
                        if _is_fatal_binance_error(exc):
                            raise
                        if not (isinstance(exc.detail, dict) and exc.detail.get("code") == -1121) and warnings is not None:
                            warnings.append(f"stock trades {pair}: {exc}")
                        break
                    if not isinstance(page, list):
                        if warnings is not None:
                            warnings.append(f"stock trades {pair}: malformed page")
                        break
                    batch = [r for r in page if isinstance(r, dict) and r.get("symbol") == pair
                             and str(r.get("id", "")).isdecimal() and int(r["id"]) >= cursor]
                    flow_trades.setdefault(asset, []).extend(batch)
                    if batch:
                        monitored.add(asset)
                        cursor = max(int(r["id"]) for r in batch) + 1
                        next_ids[pair] = cursor
                    if len(page) < 1000:
                        break
                    if not batch:
                        if warnings is not None:
                            warnings.append(f"stock trades {pair}: full page with no advancing trade ID")
                        break

        # The official equity endpoint is paged per execution. Its normal
        # portfolio snapshot covers 29 days. On upgrade, also read older
        # history within the same one-year horizon as the rest of the adapter.
        flow_eq = []
        last_check = int(previous.get("equity_flow_checked_ms") or 0) if account_uid else 0
        eq_complete = False
        if isinstance(equity_trades_res, (dict, list)) and not (failed_fields and "stock_bundle" in failed_fields):
            eq_start = max(0, now_ms - 365 * 86400_000, min(last_check, now_ms - 86400_000))
            eq_end = now_ms
            eq_seen = set()
            while eq_end >= eq_start:
                start = max(eq_start, eq_end - SAPI_30D_WINDOW_MS)
                page_no = 1
                while True:
                    if page_no == 1 and eq_end == now_ms and start == max(0, now_ms - SAPI_30D_WINDOW_MS):
                        payload = equity_trades_res
                    else:
                        payload = await self._safe_get(
                            "/sapi/v1/equity/trade/history",
                            [("startTime", start), ("endTime", eq_end), ("current", page_no), ("size", 100)],
                            default=None, warnings=warnings,
                        )
                    rows = payload.get("rows", payload.get("list", payload.get("data"))) if isinstance(payload, dict) else payload
                    if not isinstance(rows, list):
                        break
                    before = len(eq_seen)
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        key = (r.get("symbol"), r.get("executionId") or r.get("tradeId") or r.get("id"))
                        if key[1] is not None and key not in eq_seen:
                            flow_eq.append(r)
                            eq_seen.add(key)
                    if len(rows) < 100:
                        eq_end = start - 1
                        break
                    if len(eq_seen) == before:
                        if warnings is not None:
                            warnings.append("equity trade history: full page with no advancing execution ID")
                        break
                    page_no += 1
                if eq_end != start - 1:
                    break
            eq_complete = eq_end < eq_start

        receipts = await self._fetch_equity_receipts(now_ms=now_ms, warnings=warnings if warnings is not None else [])
        return {
            **receipts,
            "hk_equity": hk_snapshot,
            "tokenized_assets": tokenized_assets,
            "equity_trades": equity_trades,
            "equity_flow_trades": flow_eq,
            "equity_flow_checked_ms": now_ms if eq_complete else last_check,
            "spot_flow_trades": flow_trades,
            "tracked_stock_assets": sorted(monitored),
            "stock_scan_after": discover[-1] if discover else "",
            "stock_trade_cursors": next_ids,
            "account_uid": account_uid,
            "equity_open_orders": equity_open_orders,
            "equity_quotes": equity_quotes,
            "spot_stock_trades": spot_stock_trades,
            "spot_commission_rates": dict(spot_comm_rates or {}),
        }

    async def fetch_perp_catalog(self) -> dict[str, str]:
        """Fetch public USD-M `/fapi/v1/exchangeInfo` and extract official stock/HK/Pre-IPO/commodity tags."""
        from opentradeledger.core.perp_catalog import parse_binance_perp_catalog

        payload = await self._safe_get("/fapi/v1/exchangeInfo", signed=False, default={})
        return parse_binance_perp_catalog(payload)
