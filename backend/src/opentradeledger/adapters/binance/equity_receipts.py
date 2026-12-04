"""Personal receipts for Binance tokenized conversions and corporate actions."""

from __future__ import annotations

from typing import Any, Mapping

from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_flows import equity_fill_row
from opentradeledger.core.venue_primitives import dec, norm_ms


ACTION_NAMES = {
    "CASH_DIVIDEND": "现金分红", "STOCK_DIVIDEND": "股票股息", "FORWARD_SPLIT": "拆股",
    "REVERSE_SPLIT": "并股", "SPIN_OFF": "分拆", "CASH_MERGER": "现金并购", "STOCK_MERGER": "换股并购",
    "STOCK_AND_CASH_MERGER": "股票及现金并购", "WORTHLESS_REMOVAL": "无价值资产移除",
    "NAME_CHANGE": "更名", "RIGHTS_DISTRIBUTION": "配股权分配",
}


def personal_equity_rows(meta: AdapterMeta, bundle: Mapping[str, Any], uid: str) -> list[dict[str, Any]]:
    rows = {}
    for receipt in bundle.get("tokenized_conversions") or []:
        if not isinstance(receipt, dict) or receipt.get("status") != "S":
            continue
        kind = receipt.get("convertType")
        stock = str(receipt.get("underlyingAsset") or "").strip().upper()
        token = str(receipt.get("tokenizedAsset") or "").strip().upper()
        stock_units = dec(receipt.get("underlyingAssetAmount"))
        if kind not in ("MINT", "REDEEM") or not stock or stock == token or stock_units <= 0:
            continue
        row = equity_fill_row(
            meta, symbol=token, trade_id=receipt.get("issuerRequestId"), channel="conversion",
            side="buy" if kind == "MINT" else "sell", time_ms=norm_ms(receipt.get("updatedAt")),
            qty=receipt.get("tokenizedAssetAmount"), quote_amount=stock_units, quote_asset=stock,
        )
        if row:
            row.update(type=kind.title(), type_zh="股票代币铸造" if kind == "MINT" else "股票代币赎回")
            rows[row["flow_id"]] = row

    for receipt in bundle.get("corporate_actions") or []:
        if not isinstance(receipt, dict) or (uid and receipt.get("userId") and str(receipt["userId"]) != uid):
            continue
        kind = str(receipt.get("eventType") or "").strip().upper()
        asset = str(receipt.get("assetCode") or "").strip().upper().removeprefix("EQ_")
        amount = dec(receipt.get("amount"))
        if not kind or not amount:
            continue
        row = equity_fill_row(
            meta, symbol=asset, trade_id=receipt.get("id"), channel="corporate_action",
            time_ms=norm_ms(receipt.get("dbModifyTime")), qty=abs(amount),
            side="buy" if amount > 0 else "sell", quote_asset="",
        )
        if row:
            row.update(type=kind.replace("_", " ").title(), type_zh=ACTION_NAMES.get(kind, kind))
            if kind in {"CASH_DIVIDEND", "CASH_MERGER", "STOCK_AND_CASH_MERGER"} and asset not in {"USD", "USDC", "USDT"}:
                row["change"] = format(amount, "+f")
            rows[row["flow_id"]] = row
    return list(rows.values())


def stock_convert_rows(meta, cashflows, catalog):
    """Project the already stored Binance Convert receipts into the stock ledger."""
    rows = {}
    for flow in cashflows:
        receipt = flow.get("raw") or {}
        if flow.get("cf_type") != "CONVERT" or receipt.get("orderStatus") != "SUCCESS":
            continue
        source, target = receipt.get("fromAsset"), receipt.get("toAsset")
        if not source or not target or source == target:
            continue
        target_stock = classify_spot_stock_token(target, exchange="BINANCE", dynamic_catalog=catalog)
        stock = target_stock or classify_spot_stock_token(source, exchange="BINANCE", dynamic_catalog=catalog)
        if not stock or dec(receipt.get("fromAmount")) <= 0 or dec(receipt.get("toAmount")) <= 0:
            continue
        row = equity_fill_row(
            meta, channel="binance_convert", symbol=target if target_stock else source,
            trade_id=receipt.get("orderId"), time_ms=norm_ms(receipt.get("createTime")),
            side="buy" if target_stock else "sell", qty=receipt["toAmount" if target_stock else "fromAmount"],
            quote_asset=source if target_stock else target, quote_amount=receipt["fromAmount" if target_stock else "toAmount"],
        )
        if row:
            row.update(type="Convert", type_zh="闪兑", stock_market=stock.get("stock_market") or "US")
            rows[row["flow_id"]] = row
    return list(rows.values())
