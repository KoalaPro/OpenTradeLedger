"""Stock token identifiers shared by snapshot reads and offline valuation."""

from __future__ import annotations

import re
from typing import Any, Sequence


def binance_stock_catalog(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Support Binance's native fields and stock records saved by older adapters."""
    catalog = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        asset = str(row.get("assetCode") or row.get("asset") or row.get("tokenSymbol") or row.get("symbol") or "").strip().upper()
        underlying = str(row.get("underlyingEquitySymbol") or row.get("underlying") or row.get("underlyingSymbol") or "").strip().upper()
        if asset:
            name = str(row.get("assetName") or row.get("name") or "")
            details = {"underlying": underlying, "name": name, "series": "币安 bStock"}
            # The shared directory includes names such as "Tencent (bStocks) - HK 00700".
            market_label = re.search(r"\bHK\s+(\d{5})\s*$", name, re.IGNORECASE)
            if row.get("stock_market") == "HK" or (market_label and market_label[1] == underlying):
                details["stock_market"] = "HK"
            catalog[asset] = details
    return catalog
