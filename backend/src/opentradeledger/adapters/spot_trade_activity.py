"""Spot myTrades fills (the Binance and MEXC spot APIs share this response format)."""

from __future__ import annotations

from bisect import bisect_right
from typing import Any, Mapping

from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_flows import equity_fill_row
from opentradeledger.core.venue_primitives import norm_ms


def discovery_batch(catalog: set[str], monitored: set[str], last_asset: str) -> list[str]:
    """Rotate through verified, unheld markets across polls to find past round trips."""
    remaining = sorted(catalog - monitored)
    offset = bisect_right(remaining, last_asset)
    return (remaining[offset:] + remaining[:offset])[:2]


def cached_stock_bundle(cached: dict, fresh: dict) -> dict:
    """Keep fresh independent activity streams when the portfolio snapshot fell back."""
    result = dict(cached)
    for key in ("spot_flow_trades", "equity_flow_trades", "equity_flow_checked_ms", "stock_scan_after",
                "tracked_stock_assets", "stock_trade_cursors", "stock_trade_checked_ms", "account_uid",
                "stock_market_catalog", "stock_market_checked_ms", "tokenized_conversions", "corporate_actions"):
        if key in fresh:
            result[key] = fresh[key]
    for key in ("tokenized_catalog", "tokenized_assets"):
        if key in fresh:
            result["flow_" + key] = fresh[key]
    return result


def spot_trade_cash_rows(
    meta: AdapterMeta, trades: Mapping[str, Any], catalog: Mapping[str, Any],
) -> list[dict[str, Any]]:
    output = {}
    for asset, records in trades.items():
        token = classify_spot_stock_token(asset, exchange=meta.venue_id, dynamic_catalog=catalog)
        if not token:
            continue
        for fill in records or ():
            if not isinstance(fill, Mapping):
                continue
            # Exchange trade IDs are scoped to the market, not the base asset.
            pair = str(fill.get("symbol") or "").strip().upper()
            if not pair.startswith(asset) or not pair[len(asset):]:
                continue
            quote = pair[len(asset):]
            if quote not in ("USDT", "USDC"):
                continue
            fill_id = fill.get("id")
            if fill_id in (None, ""):
                fill_id = fill.get("tradeId")
            if fill_id in (None, ""):
                continue
            buyer = str(fill.get("isBuyer", "")).strip().lower()
            side = {"true": "buy", "false": "sell"}.get(buyer, str(fill.get("side") or "").lower())
            row = equity_fill_row(
                meta, symbol=asset, trade_id=f"{pair}:{fill_id}", side=side,
                time_ms=norm_ms(fill.get("time")), qty=fill.get("qty"), price=fill.get("price"),
                quote_amount=fill.get("quoteQty"), quote_asset=quote,
                fee=fill.get("commission"), fee_asset=fill.get("commissionAsset") or "",
            )
            if row:
                if token.get("stock_market"):
                    row["stock_market"] = token["stock_market"]
                output[row["flow_id"]] = row
    return list(output.values())
