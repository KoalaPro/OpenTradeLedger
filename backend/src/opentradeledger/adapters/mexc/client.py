"""Strictly GET-only MEXC Spot v3 & Futures v1 HTTP client (`api.mexc.com` + `contract.mexc.com`)."""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Optional, Sequence

from opentradeledger.adapters.mexc.history import MexcHistory
from opentradeledger.adapters.mexc.transport import (
    _DAY_MS,
    MexcApiError,
    _is_fatal_mexc_error,
    _stock_market,
    logger,
    valid_futures_assets,
    valid_spot_balances,
)
from opentradeledger.adapters.mexc.transport import SPOT_HISTORY_DAYS as SPOT_HISTORY_DAYS
from opentradeledger.adapters.mexc.transport import MexcReadOnlyViolationError as MexcReadOnlyViolationError
from opentradeledger.adapters.spot_trade_activity import discovery_batch
from opentradeledger.adapters.stock_channels import (
    _KNOWN_CRYPTO_EXCLUSIONS,
    classify_spot_stock_token,
)
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS


class MexcReadOnlyClient(MexcHistory):
    """Strictly GET-only async client for MEXC Spot v3 and Futures v1 accounts."""

    async def fetch_transfer_close(self, asset: str, open_ms: int) -> str | None:
        try:
            rows = await self.spot_request("GET", "/api/v3/klines", [
                ("symbol", asset + "USDT"), ("interval", "1m"),
                ("startTime", open_ms), ("endTime", open_ms + 59_999), ("limit", 1),
            ], signed=False)
        except MexcApiError as exc:
            if exc.status_code == 400:
                return None
            raise
        if isinstance(rows, list):
            for row in rows:
                if (isinstance(row, list) and len(row) >= 7 and str(row[0]) == str(open_ms)
                        and str(row[6]) in (str(open_ms + 59_999), str(open_ms + 60_000))):
                    return str(row[4])
        return None

    async def fetch_live_overview_bundle(self, *, previous_stock_bundle: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Fetch live Spot + Futures balances, open positions, open orders, referCode, MX deduct status, and tickers."""
        warnings: list[str] = []
        failed_fields: list[str] = []
        invalid_wallet_fields: list[str] = []
        refer_code = ""
        try:
            ref_res = await self.spot_request("GET", "/api/v3/rebate/referCode", signed=True)
            if isinstance(ref_res, Mapping):
                refer_code = str(ref_res.get("referCode") or "").strip()
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            logger.debug("MEXC referCode probe skipped: %s", exc)

        mx_deduct: dict[str, Any] = {}
        try:
            mxd_res = await self.spot_request("GET", "/api/v3/mxDeduct/enable", signed=True)
            if isinstance(mxd_res, Mapping):
                data_obj = mxd_res.get("data")
                mx_deduct = dict(data_obj) if isinstance(data_obj, Mapping) else dict(mxd_res)
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            logger.debug("MEXC mxDeduct probe skipped: %s", exc)

        spot_balances: list[dict[str, Any]] = []
        non_stable_coins: set[str] = {"MX"}
        spot_err: Optional[Exception] = None
        try:
            sp_acc = await self.spot_request("GET", "/api/v3/account", signed=True)
            rows = sp_acc.get("balances") if isinstance(sp_acc, Mapping) else None
            if not valid_spot_balances(rows):
                invalid_wallet_fields.append("spot_balances")
                raise MexcApiError("Malformed MEXC spot account payload", status_code=200)
            for b in sp_acc["balances"]:
                free_v = float(b.get("free") if b.get("free") is not None else (b.get("balance") or 0.0))
                lock_v = float(b.get("locked") or 0.0)
                if free_v + lock_v > 0:
                    asset_u = str(b.get("asset") or "").strip().upper()
                    spot_balances.append({**b, "free": b["free"] if "free" in b else b["balance"]})
                    if asset_u and asset_u not in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
                        non_stable_coins.add(asset_u)
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            spot_err = exc
            logger.warning("MEXC Spot /api/v3/account error: %s", exc)
            failed_fields.append("spot_balances")
            warnings.append(f"spot_balances: {exc}")

        fut_assets_res, open_pos_res, open_ord_res, tiered_res = await asyncio.gather(
            self.futures_request("GET", "/api/v1/private/account/assets", signed=True),
            self.futures_request("GET", "/api/v1/private/position/open_positions", signed=True),
            self.futures_request(
                "GET",
                "/api/v1/private/order/list/open_orders",
                [("page_num", 1), ("page_size", 100)],
                signed=True,
            ),
            self.futures_request("GET", "/api/v1/private/account/tiered_fee_rate", signed=True),
            return_exceptions=True,
        )

        raw_fut_list: Optional[list[Any]] = None
        if not isinstance(fut_assets_res, BaseException):
            if isinstance(fut_assets_res, Mapping) and "data" in fut_assets_res and isinstance(fut_assets_res["data"], list):
                raw_fut_list = fut_assets_res["data"]
            elif isinstance(fut_assets_res, list):
                raw_fut_list = fut_assets_res
            if not valid_futures_assets(raw_fut_list):
                invalid_wallet_fields.append("futures_assets")
                fut_assets_res = MexcApiError("Malformed MEXC futures assets payload", status_code=200)
                raw_fut_list = None

        for f_name, f_res in (
            ("futures_assets", fut_assets_res),
            ("futures_positions", open_pos_res),
            ("futures_open_orders", open_ord_res),
            ("tiered_fee_rate", tiered_res),
        ):
            if isinstance(f_res, BaseException):
                if isinstance(f_res, asyncio.CancelledError) or _is_fatal_mexc_error(f_res):
                    raise f_res
                failed_fields.append(f_name)
                warnings.append(f"{f_name}: {f_res}")

        if spot_err is not None and isinstance(fut_assets_res, BaseException):
            raise spot_err

        futures_assets: list[dict[str, Any]] = []
        if raw_fut_list is not None:
            for a in raw_fut_list:
                if any(
                    abs(float(a.get(k) or 0.0)) > 0
                    for k in ("equity", "cashBalance", "availableBalance", "bonus", "unrealized", "positionMargin")
                ):
                    cur_u = str(a.get("currency") or "").strip().upper()
                    futures_assets.append(dict(a))
                    if cur_u and cur_u not in ("USDT", "USDC", "USDE", "FDUSD", "USD"):
                        non_stable_coins.add(cur_u)

        futures_positions: list[dict[str, Any]] = []
        if isinstance(open_pos_res, Mapping) and isinstance(open_pos_res.get("data"), list):
            futures_positions = [dict(p) for p in open_pos_res["data"] if float(p.get("holdVol") or 0.0) > 0]

        futures_open_orders: list[dict[str, Any]] = []
        if isinstance(open_ord_res, Mapping):
            d_ord = open_ord_res.get("data")
            if isinstance(d_ord, list):
                futures_open_orders = [dict(o) for o in d_ord]
            elif isinstance(d_ord, Mapping) and isinstance(d_ord.get("resultList"), list):
                futures_open_orders = [dict(o) for o in d_ord["resultList"]]

        tiered_fee_rate: Any = (
            tiered_res.get("data") if isinstance(tiered_res, Mapping) else {}
        )

        spot_tickers: dict[str, str] = {}
        for coin_u in sorted(non_stable_coins):
            try:
                tk = await self.spot_request(
                    "GET",
                    "/api/v3/ticker/price",
                    [("symbol", f"{coin_u}USDT")],
                    signed=False,
                )
                if isinstance(tk, Mapping) and tk.get("price"):
                    spot_tickers[coin_u] = str(tk["price"])
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                continue

        stock_bundle = await self._fetch_stock_bundle(
            spot_balances, previous=previous_stock_bundle, refresh_markets=True,
            failed_fields=failed_fields,
            warnings=warnings,
        )

        out: dict[str, Any] = {
            "refer_code": refer_code,
            "mx_deduct": mx_deduct,
            "spot_balances": spot_balances,
            "spot_tickers": spot_tickers,
            "futures_assets": futures_assets,
            "futures_positions": futures_positions,
            "futures_open_orders": futures_open_orders,
            "tiered_fee_rate": tiered_fee_rate,
            "stock_bundle": stock_bundle,
        }
        if invalid_wallet_fields:
            out["_invalid_wallet_fields"] = invalid_wallet_fields
        if failed_fields:
            out["_failed_fields"] = failed_fields
        if warnings:
            out["_warnings"] = warnings
        return out

    async def _fetch_stock_bundle(
        self,
        spot_balances: Sequence[dict[str, Any]],
        *,
        previous: Optional[dict[str, Any]] = None,
        refresh_markets: bool = False,
        failed_fields: Optional[list[str]] = None,
        warnings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Probe MEXC `Tokenized Stocks` conceptPlate, live fee rates & `/api/v3/myTrades` for non-crypto spot balances."""
        tokenized_catalog: dict[str, dict[str, Any]] = {}
        spot_stock_trades: dict[str, list[dict[str, Any]]] = {}
        spot_stock_fee_rate: dict[str, str] = {}

        candidates = [
            str(b.get("asset") or "").strip().upper()
            for b in spot_balances
            if str(b.get("asset") or "").strip().upper() not in _KNOWN_CRYPTO_EXCLUSIONS
        ]
        previous = previous or {}
        tracked = set(previous.get("tracked_stock_assets") or ()) | set(previous.get("spot_stock_trades") or {})
        previous_catalog = {**(previous.get("tokenized_catalog") or {}), **(previous.get("flow_tokenized_catalog") or {})}
        tokenized_catalog.update({
            asset: row for asset, row in previous_catalog.items()
            if asset in tracked and isinstance(row, dict) and row.get("spot_pair") == asset + "USDT"
        })
        market_catalog = dict(previous.get("stock_market_catalog") or {})
        market_checked = int(previous.get("stock_market_checked_ms") or 0)
        now_ms = int(self._clock_ms())
        if refresh_markets and (not market_checked or now_ms - market_checked >= _DAY_MS):
            try:
                info = await self.spot_request("GET", "/api/v3/exchangeInfo", signed=False)
                all_symbols = info.get("symbols") if isinstance(info, dict) else None
                if isinstance(all_symbols, list):
                    for item in all_symbols:
                        listing = _stock_market(item) if isinstance(item, dict) else None
                        if listing:
                            asset, metadata = listing
                            market_catalog[asset] = metadata
                    market_checked = now_ms
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                if warnings is not None:
                    warnings.append(f"stock exchangeInfo: {exc}")
                market_checked = now_ms - _DAY_MS + 3600_000
        for asset in tracked.union(candidates):
            if asset in market_catalog:
                tokenized_catalog[asset] = market_catalog[asset]
        probe_coins = sorted(set(candidates))[:15]
        if "NVDAX" not in probe_coins:
            probe_coins = ["NVDAX", *probe_coins]

        for coin_u in probe_coins:
            try:
                ex_info = await self.spot_request(
                    "GET",
                    "/api/v3/exchangeInfo",
                    [("symbol", f"{coin_u}USDT")],
                    signed=False,
                )
                if isinstance(ex_info, Mapping):
                    for sym_item in ex_info.get("symbols") or []:
                        if not isinstance(sym_item, Mapping):
                            continue
                        listing = _stock_market(sym_item)
                        if listing and listing[0] == coin_u:
                            if not spot_stock_fee_rate and (
                                sym_item.get("makerCommission") is not None
                                or sym_item.get("takerCommission") is not None
                            ):
                                spot_stock_fee_rate = {
                                    "makerCommission": str(sym_item.get("makerCommission") or "0"),
                                    "takerCommission": str(sym_item.get("takerCommission") or "0"),
                                }
                            if coin_u in candidates or coin_u in tracked:
                                tokenized_catalog[coin_u] = listing[1]
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                logger.debug("MEXC exchangeInfo check skipped for %s: %s", coin_u, exc)

            if coin_u in candidates and classify_spot_stock_token(coin_u, exchange="MEXC", dynamic_catalog=tokenized_catalog):
                try:
                    my_tr = await self.spot_request(
                        "GET",
                        "/api/v3/myTrades",
                        [("symbol", f"{coin_u}USDT"), ("limit", 500)],
                        signed=True,
                    )
                    if isinstance(my_tr, list):
                        spot_stock_trades[coin_u] = [dict(r) for r in my_tr if isinstance(r, Mapping)]
                except Exception as exc:
                    if _is_fatal_mexc_error(exc):
                        raise
                    logger.debug("MEXC myTrades check skipped for %s: %s", coin_u, exc)
                    if warnings is not None:
                        warnings.append(f"stock_bundle.myTrades({coin_u}): {exc}")
                    if failed_fields is not None and "stock_bundle" not in failed_fields:
                        failed_fields.append("stock_bundle")

        monitored = {a for a in tracked.union(candidates)
                     if classify_spot_stock_token(a, exchange="MEXC", dynamic_catalog=tokenized_catalog)}
        discover = discovery_batch(set(VENUE_STOCK_LISTINGS["MEXC"]) | set(market_catalog) | set(tokenized_catalog), monitored,
                                   previous.get("stock_scan_after") or "")
        flow_trades = {}
        completed = dict(previous.get("stock_trade_checked_ms") or {})
        for asset in [*sorted(monitored), *discover]:
            pair = asset + "USDT"
            # MEXC supports one month of history and has no fill-ID cursor.
            # Bisect saturated time windows without dropping equal timestamps.
            start = max(0, now_ms - 30 * _DAY_MS + 1,
                        min(int(completed.get(pair) or 0), now_ms - _DAY_MS))
            pending = [(start, now_ms)]
            records = {}
            success = True
            while pending:
                left, right = pending.pop()
                try:
                    page = await self.spot_request(
                        "GET", "/api/v3/myTrades",
                        [("symbol", pair), ("startTime", left), ("endTime", right), ("limit", 1000)],
                    )
                except Exception as exc:
                    if _is_fatal_mexc_error(exc):
                        raise
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: {exc}")
                    success = False
                    break
                if not isinstance(page, list):
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: malformed page")
                    success = False
                    break
                rows = [r for r in page if isinstance(r, dict) and r.get("symbol") == pair and r.get("id") is not None]
                records.update((r["id"], r) for r in rows)
                if len(page) < 1000:
                    continue
                if left >= right or not all(str(r.get("time")).isdecimal() and left <= int(r["time"]) <= right for r in rows) or not rows:
                    if warnings is not None:
                        warnings.append(f"stock trades {pair}: cannot paginate saturated time range {left}..{right}")
                    success = False
                    break
                middle = (left + right) // 2
                pending.extend([(middle + 1, right), (left, middle)])
            flow_trades[asset] = list(records.values())
            if records:
                monitored.add(asset)
                if asset in market_catalog:
                    tokenized_catalog[asset] = market_catalog[asset]
            if success:
                completed[pair] = now_ms

        return {
            "tokenized_catalog": tokenized_catalog,
            "spot_stock_trades": spot_stock_trades,
            "spot_stock_fee_rate": spot_stock_fee_rate,
            "tracked_stock_assets": sorted(monitored),
            "stock_scan_after": discover[-1] if discover else "",
            "stock_trade_checked_ms": completed,
            "stock_market_catalog": market_catalog,
            "stock_market_checked_ms": market_checked,
            "spot_flow_trades": flow_trades,
        }

    async def fetch_contract_specs(self, symbols: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Fetch `/api/v1/contract/detail` specs (`contractSize`, `makerFeeRate`, `takerFeeRate`) for traded symbols."""
        out: dict[str, dict[str, Any]] = {}
        clean_syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        for sym in clean_syms:
            try:
                res = await self.futures_request(
                    "GET",
                    "/api/v1/contract/detail",
                    [("symbol", sym)],
                    signed=False,
                )
                if isinstance(res, Mapping) and isinstance(res.get("data"), Mapping):
                    out[sym] = dict(res["data"])
            except Exception as exc:
                if _is_fatal_mexc_error(exc):
                    raise
                logger.warning("MEXC contract detail failed for %s: %s", sym, exc)
        return out

    async def fetch_perp_catalog(self) -> dict[str, str]:
        """Fetch public `/api/v1/contract/detail` and extract stock/HK/JP/TW/Pre-IPO/commodity plates."""
        from opentradeledger.core.perp_catalog import parse_mexc_perp_catalog

        try:
            res = await self.futures_request("GET", "/api/v1/contract/detail", (), signed=False)
            return parse_mexc_perp_catalog(res)
        except Exception as exc:
            if _is_fatal_mexc_error(exc):
                raise
            logger.warning("MEXC perp catalog fetch failed: %s", exc)
            return {}
