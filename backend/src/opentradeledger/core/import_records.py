from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Mapping

from opentradeledger.core.import_columns import (
    _H_ACCOUNT,
    _H_BALANCE,
    _H_BUYER,
    _H_CHANGE,
    _H_CLOSE_FEE,
    _H_CLOSE_PX,
    _H_CLOSE_TIME,
    _H_COIN,
    _H_EXEC_ID,
    _H_EXEC_PX,
    _H_FEE,
    _H_FEE_COIN,
    _H_FUNDING,
    _H_MAKER,
    _H_MARGIN_MODE,
    _H_OFFSET,
    _H_OPEN_FEE,
    _H_OPEN_PX,
    _H_OPEN_TIME,
    _H_ORDER_ID,
    _H_ORDER_PX,
    _H_ORDER_QTY,
    _H_ORDER_TYPE,
    _H_PNL,
    _H_POS_ID,
    _H_QTY,
    _H_REMARK,
    _H_ROLE,
    _H_SIDE,
    _H_STATUS,
    _H_SYMBOL,
    _H_TIME,
    _H_TRADE_TYPE,
    _H_TX_ID,
    _H_TYPE,
    _H_VALUE,
    _dec_str,
    _fingerprint_symbol,
    _has_any_header,
    _is_futures_trade_type,
    _normalize_side_and_action,
    _normalize_symbol,
    _parse_amount_unit,
    _parse_timestamp_ms,
    _pick,
)

# Canonical stream / snapshot field names for each of the 11 exchanges.
_VENUE_TARGET_BUCKETS: dict[str, dict[str, str]] = {
    "bitget": {
        "positions": "positions_history",
        "fills": "fills",
        "orders": "orders",
        "bills": "bills",
        "transfers": "bills",
    },
    "binance": {
        "positions": "fills",
        "fills": "fills",
        "orders": "orders",
        "bills": "income",
        "transfers": "cashflows",
    },
    "gate": {
        "positions": "futures_closes",
        "fills": "futures_trades",
        "orders": "futures_orders",
        "bills": "spot_account_book",
        "transfers": "spot_account_book",
    },
    "mexc": {
        "positions": "positions_history",
        "fills": "deals",
        "orders": "orders",
        "bills": "funding",
        "transfers": "transfers",
    },
    "easicoin": {
        "positions": "closed_pnl",
        "fills": "fills",
        "orders": "orders",
        "bills": "transfers",
        "transfers": "transfers",
    },
    "okx": {
        "positions": "positions_history",
        "fills": "fills",
        "orders": "fills",
        "bills": "bills",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "bybit": {
        "positions": "closed_pnl",
        "fills": "executions",
        "orders": "executions",
        "bills": "tx_logs",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "hyperliquid": {
        "positions": "fills",
        "fills": "fills",
        "orders": "fills",
        "bills": "ledger_updates",
        "transfers": "ledger_updates",
    },
    "kucoin": {
        "positions": "history_positions",
        "fills": "fills",
        "orders": "fills",
        "bills": "tx_history",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "bingx": {
        "positions": "fills",
        "fills": "fills",
        "orders": "orders",
        "bills": "income",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "htx": {
        "positions": "closed_positions",
        "fills": "match_results",
        "orders": "match_results",
        "bills": "financial_records",
        "transfers": "transfers",
    },
}


@dataclass
class ParsedRecord:
    category: str  # positions | fills | orders | bills | transfers
    target_bucket: str
    record_id: str
    sort_ts: float
    payload: dict[str, Any]
    fingerprint: tuple[Any, ...] | None = None
    source_file: str = ""


def _stable_hash(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _parse_positions_row(
    adapter_id: str, row: Mapping[str, str], target_bucket: str,
    tz_offset_hours: int, row_idx: int, source_file: str,
) -> ParsedRecord | None:
    raw_sym = _pick(row, _H_SYMBOL)
    sym = _normalize_symbol(raw_sym)
    if not sym:
        return None
    raw_side_str = _pick(row, _H_SIDE)
    offset_str = _pick(row, _H_OFFSET)
    combined_side = f"{offset_str} {raw_side_str}".strip() if offset_str else raw_side_str
    # Bybit "Closing Direction": Sell closes a Long position, Buy closes a Short position
    if _has_any_header(list(row.keys()), ("closing direction", "平仓方向")):
        cs = raw_side_str.strip().lower()
        pos_side = "long" if ("sell" in cs or "卖" in cs) else "short"
    else:
        pos_side, _, _ = _normalize_side_and_action(combined_side)
    t_open_ms = _parse_timestamp_ms(_pick(row, _H_OPEN_TIME) or _pick(row, _H_TIME), tz_offset_hours)
    t_close_ms = _parse_timestamp_ms(_pick(row, _H_CLOSE_TIME) or _pick(row, _H_TIME), tz_offset_hours)
    if t_close_ms <= 0:
        t_close_ms = t_open_ms
    if t_open_ms <= 0:
        t_open_ms = t_close_ms
    if t_close_ms <= 0:
        return None
    open_px, _ = _parse_amount_unit(_pick(row, _H_OPEN_PX))
    close_px, _ = _parse_amount_unit(_pick(row, _H_CLOSE_PX) or _pick(row, _H_EXEC_PX))
    qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
    qty = abs(qty)
    pnl_raw, _ = _parse_amount_unit(_pick(row, _H_PNL))
    funding, _ = _parse_amount_unit(_pick(row, _H_FUNDING))
    open_fee, _ = _parse_amount_unit(_pick(row, _H_OPEN_FEE))
    close_fee, _ = _parse_amount_unit(_pick(row, _H_CLOSE_FEE))
    if open_fee == 0 and close_fee == 0:
        tot_fee, _ = _parse_amount_unit(_pick(row, _H_FEE))
        close_fee = -abs(tot_fee)
    abs_open_fee = abs(open_fee)
    abs_close_fee = abs(close_fee)
    pos_id = _pick(row, _H_POS_ID) or _pick(row, _H_ORDER_ID)
    rec_id = pos_id or f"imp_pos_{sym}_{pos_side}_{t_close_ms}_{_stable_hash(t_open_ms, t_close_ms, qty, pnl_raw, row_idx)}"
    fp = ("pos", _fingerprint_symbol(sym), pos_side, int(t_close_ms // 1000), round(float(qty), 6))

    if adapter_id == "bitget":
        # Verified against live Bitget API:
        # CSV "仓位盈亏" = gross_pnl - abs(open_fee) - abs(close_fee)
        # API netProfit = CSV "仓位盈亏" + funding
        # API cumRealisedPnl = CSV "仓位盈亏" + abs(open_fee) + abs(close_fee)
        gross_pnl = pnl_raw + abs_open_fee + abs_close_fee
        net_profit = pnl_raw + funding
        payload = {
            "positionId": rec_id,
            "symbol": sym,
            "posSide": pos_side,
            "holdSide": pos_side,
            "marginMode": (_pick(row, _H_MARGIN_MODE) or "crossed").lower(),
            "createdTime": str(t_open_ms),
            "updatedTime": str(t_close_ms),
            "openPriceAvg": _dec_str(open_px),
            "closePriceAvg": _dec_str(close_px),
            "openTotalPos": _dec_str(qty),
            "closeTotalPos": _dec_str(qty),
            "cumRealisedPnl": _dec_str(gross_pnl),
            "netProfit": _dec_str(net_profit),
            "totalFunding": _dec_str(funding),
            "openFeeTotal": _dec_str(-abs_open_fee),
            "closeFeeTotal": _dec_str(-abs_close_fee),
            "_import_file": source_file,
        }
        return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

    if adapter_id == "gate":
        contract = f"{sym[:-4]}_USDT" if sym.endswith("USDT") and "_" not in raw_sym else raw_sym.upper().replace("-", "_").replace("/", "_")
        net_p = pnl_raw + funding
        payload = {
            "contract": contract,
            "side": pos_side,
            "first_open_time": int(t_open_ms // 1000),
            "time": int(t_close_ms // 1000),
            "accum_size": _dec_str(qty),
            "max_size": _dec_str(qty if pos_side == "long" else -qty),
            "long_price": _dec_str(open_px if pos_side == "long" else close_px),
            "short_price": _dec_str(close_px if pos_side == "long" else open_px),
            "pnl_pnl": _dec_str(pnl_raw + abs_open_fee + abs_close_fee),
            "pnl_fee": _dec_str(-(abs_open_fee + abs_close_fee)),
            "pnl_fund": _dec_str(funding),
            "pnl": _dec_str(net_p),
        }
        rec_id = f"{contract}_{payload['first_open_time']}_{payload['time']}_{pos_side}"
        return ParsedRecord("positions", "futures_closes", rec_id, float(payload["time"]), payload, fp, source_file)

    if adapter_id == "okx":
        inst_id = raw_sym.upper() if "-" in raw_sym else (f"{sym[:-4]}-USDT-SWAP" if sym.endswith("USDT") else sym)
        payload = {
            "posId": rec_id,
            "instId": inst_id,
            "posSide": pos_side,
            "cTime": str(t_open_ms),
            "uTime": str(t_close_ms),
            "openAvgPx": _dec_str(open_px),
            "closeAvgPx": _dec_str(close_px),
            "closeTotalPos": _dec_str(qty),
            "realizedPnl": _dec_str(pnl_raw + funding),
            "pnl": _dec_str(pnl_raw + abs_open_fee + abs_close_fee),
            "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
            "fundingFee": _dec_str(funding),
        }
        return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

    if adapter_id == "bybit":
        payload = {
            "orderId": rec_id,
            "symbol": sym,
            "side": "Sell" if pos_side == "long" else "Buy",
            "createdTime": str(t_open_ms),
            "updatedTime": str(t_close_ms),
            "avgEntryPrice": _dec_str(open_px),
            "avgExitPrice": _dec_str(close_px),
            "closedSize": _dec_str(qty),
            "closedPnl": _dec_str(pnl_raw + funding),
        }
        return ParsedRecord("positions", "closed_pnl", rec_id, float(t_close_ms), payload, fp, source_file)

    if adapter_id == "mexc":
        if "_" in raw_sym:
            mexc_sym = raw_sym.strip().upper()
        elif sym.endswith("USDT") and len(sym) > 4:
            mexc_sym = f"{sym[:-4]}_USDT"
        elif sym.endswith("USDC") and len(sym) > 4:
            mexc_sym = f"{sym[:-4]}_USDC"
        else:
            mexc_sym = sym
        m_mode = _pick(row, _H_MARGIN_MODE).lower()
        open_type = 1 if ("逐仓" in m_mode or "isolated" in m_mode) else 2
        payload = {
            "positionId": rec_id,
            "symbol": mexc_sym,
            "positionType": 1 if pos_side == "long" else 2,
            "openType": open_type,
            "state": 3,
            "posSide": pos_side,
            "createTime": t_open_ms,
            "updateTime": t_close_ms,
            "openAvgPrice": _dec_str(open_px),
            "closeAvgPrice": _dec_str(close_px),
            "closeVol": float(qty),
            "realised": _dec_str(pnl_raw + funding),
            "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
            "holdFee": _dec_str(funding),
            "_import_file": source_file,
        }
        return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

    if adapter_id in ("easicoin", "kucoin", "htx"):
        payload = {
            "positionId": rec_id,
            "order_id": rec_id,
            "closeId": rec_id,
            "symbol": sym,
            "posSide": pos_side,
            "side": "Sell" if pos_side == "long" else "Buy",
            "createTime": t_open_ms,
            "updateTime": t_close_ms,
            "closeTime": t_close_ms,
            "openAvgPrice": _dec_str(open_px),
            "closeAvgPrice": _dec_str(close_px),
            "avg_entry_price": _dec_str(open_px),
            "avg_exit_price": _dec_str(close_px),
            "closeVol": _dec_str(qty),
            "closed_size": _dec_str(qty),
            "realised": _dec_str(pnl_raw + funding),
            "closed_pnl": _dec_str(pnl_raw + funding),
            "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
            "funding": _dec_str(funding),
        }
        return ParsedRecord("positions", target_bucket, rec_id, float(t_close_ms), payload, fp, source_file)

    # Binance / Hyperliquid / BingX reconstruct positions from fills; store summary fill record
    payload = {
        "id": rec_id,
        "symbol": sym,
        "side": "SELL" if pos_side == "long" else "BUY",
        "positionSide": pos_side.upper(),
        "time": t_close_ms,
        "price": _dec_str(close_px),
        "qty": _dec_str(qty),
        "quoteQty": _dec_str(qty * close_px),
        "realizedPnl": _dec_str(pnl_raw + funding),
        "commission": _dec_str(abs_open_fee + abs_close_fee),
        "commissionAsset": "USDT",
    }
    return ParsedRecord("positions", target_bucket, rec_id, float(t_close_ms), payload, fp, source_file)


def _parse_fills_row(
    adapter_id: str, row: Mapping[str, str], target_bucket: str,
    tz_offset_hours: int, row_idx: int, source_file: str,
) -> ParsedRecord | None:
    raw_sym = _pick(row, _H_SYMBOL) or _pick(row, _H_COIN)
    sym = _normalize_symbol(raw_sym)
    if not sym:
        return None
    ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
    if ts_ms <= 0:
        return None
    raw_side_str = _pick(row, _H_SIDE)
    offset_str = _pick(row, _H_OFFSET)
    combined_side = f"{offset_str} {raw_side_str}".strip() if offset_str else raw_side_str
    pos_side, ord_side, trade_side = _normalize_side_and_action(combined_side)
    px, _ = _parse_amount_unit(_pick(row, _H_EXEC_PX) or _pick(row, _H_ORDER_PX))
    qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
    qty = abs(qty)
    if qty <= 0:
        return None
    val, _ = _parse_amount_unit(_pick(row, _H_VALUE))
    if val <= 0 and px > 0:
        val = qty * px
    fee_coin_col = _pick(row, _H_FEE_COIN).upper()
    fee, fee_coin = _parse_amount_unit(_pick(row, _H_FEE), fee_coin_col or "USDT")
    fee_abs = abs(fee)
    pnl, _ = _parse_amount_unit(_pick(row, _H_PNL))
    order_id = _pick(row, _H_ORDER_ID)
    exec_id = _pick(row, _H_EXEC_ID)
    role_raw = _pick(row, _H_ROLE).lower()
    maker_raw = _pick(row, _H_MAKER).lower()
    buyer_raw = _pick(row, _H_BUYER).lower()
    order_type_raw = _pick(row, _H_ORDER_TYPE).lower()
    if maker_raw in ("true", "1", "yes", "是"):
        is_maker = True
    elif maker_raw in ("false", "0", "no", "否"):
        is_maker = False
    else:
        is_maker = "maker" in role_raw or ("limit" in order_type_raw and "taker" not in role_raw)
    is_buyer = (
        buyer_raw in ("true", "1", "yes", "是")
        if buyer_raw in ("true", "false", "1", "0", "yes", "no", "是", "否")
        else (ord_side == "buy")
    )
    rec_id = exec_id or f"imp_fill_{order_id or sym}_{ts_ms}_{_stable_hash(sym, ord_side, ts_ms, qty, px, fee_abs, row_idx)}"
    fp = ("fill", order_id or _fingerprint_symbol(sym), _fingerprint_symbol(sym), ord_side, int(ts_ms // 1000), round(float(qty), 6), round(float(px), 6))

    if adapter_id == "bitget":
        payload = {
            "execId": rec_id,
            "orderId": order_id,
            "symbol": sym,
            "side": ord_side,
            "tradeSide": trade_side,
            "posSide": pos_side,
            "execPrice": _dec_str(px),
            "execQty": _dec_str(qty),
            "execValue": _dec_str(val),
            "execPnl": _dec_str(pnl) if _pick(row, _H_PNL) else None,
            "tradeScope": "maker" if is_maker else "taker",
            "feeDetail": [{"feeCoin": fee_coin, "fee": _dec_str(fee_abs)}],
            "createdTime": str(ts_ms),
        }
        return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id == "binance":
        bn_rec_id = f"{sym}_{exec_id}" if exec_id else rec_id
        bn_pos_side = pos_side.upper() if trade_side in ("open_long", "close_long", "open_short", "close_short") else "BOTH"
        payload = {
            "id": int(exec_id) if exec_id.isdigit() else bn_rec_id,
            "orderId": int(order_id) if order_id.isdigit() else order_id,
            "symbol": sym,
            "side": ord_side.upper(),
            "positionSide": bn_pos_side,
            "price": _dec_str(px),
            "qty": _dec_str(qty),
            "quoteQty": _dec_str(val),
            "commission": _dec_str(fee_abs),
            "commissionAsset": fee_coin,
            "realizedPnl": _dec_str(pnl),
            "maker": is_maker,
            "buyer": is_buyer,
            "time": ts_ms,
            "_import_file": source_file,
        }
        return ParsedRecord("fills", "fills", bn_rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id == "gate":
        contract = f"{sym[:-4]}_USDT" if sym.endswith("USDT") and "_" not in raw_sym else raw_sym.upper().replace("-", "_")
        payload = {
            "id": rec_id,
            "order_id": order_id,
            "contract": contract,
            "size": float(qty if ord_side == "buy" else -qty),
            "price": _dec_str(px),
            "fee": _dec_str(fee_abs),
            "role": "maker" if is_maker else "taker",
            "create_time": ts_ms / 1000.0,
        }
        return ParsedRecord("fills", "futures_trades", rec_id, float(ts_ms / 1000.0), payload, fp, source_file)

    if adapter_id == "okx":
        inst_id = raw_sym.upper() if "-" in raw_sym else (f"{sym[:-4]}-USDT-SWAP" if sym.endswith("USDT") else sym)
        payload = {
            "tradeId": rec_id,
            "ordId": order_id,
            "instId": inst_id,
            "side": ord_side,
            "posSide": pos_side,
            "fillPx": _dec_str(px),
            "fillSz": _dec_str(qty),
            "fee": _dec_str(-fee_abs),
            "feeCcy": fee_coin,
            "fillPnl": _dec_str(pnl),
            "execType": "M" if is_maker else "T",
            "ts": str(ts_ms),
        }
        return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id == "bybit":
        payload = {
            "execId": rec_id,
            "orderId": order_id,
            "symbol": sym,
            "side": "Buy" if ord_side == "buy" else "Sell",
            "execPrice": _dec_str(px),
            "execQty": _dec_str(qty),
            "execValue": _dec_str(val),
            "execFee": _dec_str(fee_abs),
            "isMaker": is_maker,
            "execTime": str(ts_ms),
        }
        return ParsedRecord("fills", "executions", rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id == "hyperliquid":
        hl_coin = raw_sym.strip().upper().replace("USDT", "").replace("USDC", "").replace("-PERP", "") or sym
        payload = {
            "tid": rec_id,
            "oid": order_id,
            "coin": hl_coin,
            "symbol": hl_coin,
            "side": "B" if ord_side == "buy" else "A",
            "dir": raw_side_str or trade_side,
            "px": _dec_str(px),
            "sz": _dec_str(qty),
            "closedPnl": _dec_str(pnl),
            "fee": _dec_str(fee_abs),
            "feeToken": fee_coin,
            "time": ts_ms,
        }
        return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

    payload = {
        "id": rec_id,
        "execId": rec_id,
        "tradeId": rec_id,
        "orderId": order_id,
        "symbol": sym,
        "side": ord_side,
        "posSide": pos_side,
        "price": _dec_str(px),
        "qty": _dec_str(qty),
        "size": _dec_str(qty),
        "fee": _dec_str(fee_abs),
        "feeCoin": fee_coin,
        "realizedPnl": _dec_str(pnl),
        "isMaker": is_maker,
        "time": ts_ms,
        "ts": ts_ms,
    }
    return ParsedRecord("fills", target_bucket, rec_id, float(ts_ms), payload, fp, source_file)


def _parse_orders_row(
    adapter_id: str, row: Mapping[str, str], target_bucket: str,
    tz_offset_hours: int, row_idx: int, source_file: str,
) -> ParsedRecord | None:
    raw_sym = _pick(row, _H_SYMBOL)
    sym = _normalize_symbol(raw_sym)
    if not sym:
        return None
    ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
    if ts_ms <= 0:
        return None
    pos_side, ord_side, trade_side = _normalize_side_and_action(_pick(row, _H_SIDE))
    order_id = _pick(row, _H_ORDER_ID) or f"imp_ord_{sym}_{ts_ms}_{row_idx}"
    px, _ = _parse_amount_unit(_pick(row, _H_ORDER_PX))
    avg_px, _ = _parse_amount_unit(_pick(row, _H_EXEC_PX))
    orig_qty, _ = _parse_amount_unit(_pick(row, _H_ORDER_QTY))
    exec_qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
    fee, fee_coin = _parse_amount_unit(_pick(row, _H_FEE))
    status = _pick(row, _H_STATUS) or "filled"
    order_type = _pick(row, _H_ORDER_TYPE) or "market"
    fp = ("order", order_id)
    payload = {
        "orderId": order_id,
        "symbol": sym,
        "side": ord_side,
        "tradeSide": trade_side,
        "posSide": pos_side,
        "orderType": order_type,
        "status": status,
        "orderStatus": status,
        "price": _dec_str(px),
        "avgPrice": _dec_str(avg_px),
        "size": _dec_str(abs(orig_qty)),
        "cumExecQty": _dec_str(abs(exec_qty)),
        "fee": _dec_str(abs(fee)),
        "feeCoin": fee_coin,
        "createdTime": str(ts_ms),
        "updatedTime": str(ts_ms),
    }
    return ParsedRecord("orders", target_bucket, order_id, float(ts_ms), payload, fp, source_file)


def _parse_transfers_row(
    adapter_id: str, row: Mapping[str, str], target_bucket: str,
    tz_offset_hours: int, row_idx: int, source_file: str,
) -> ParsedRecord | None:
    ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
    if ts_ms <= 0:
        return None
    coin = (_pick(row, _H_COIN) or "USDT").upper()
    amt, _ = _parse_amount_unit(_pick(row, _H_QTY), coin)
    amt = abs(amt)
    if amt <= 0:
        return None
    t_raw = _pick(row, _H_TYPE).lower()
    is_deposit = any(k in t_raw for k in ("deposit", "充", "入金"))
    is_withdraw = any(k in t_raw for k in ("withdraw", "提", "出金"))
    if not is_deposit and not is_withdraw:
        return None
    status_raw = (_pick(row, _H_STATUS) or "success").lower()
    status_norm = "success" if any(k in status_raw for k in ("succ", "comp", "done", "成功", "完成")) else status_raw
    tx_id = _pick(row, _H_TX_ID)
    order_id = _pick(row, _H_ORDER_ID)
    direction = "deposit" if is_deposit else "withdraw"
    base_id = order_id or tx_id or f"imp_tx_{direction}_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
    fp = ("transfer", direction, coin, int(ts_ms // 60000), round(float(amt), 6))

    if adapter_id == "bitget":
        src = "v3_deposit" if is_deposit else "v3_withdraw"
        rec_id = f"{src}_{base_id}"
        payload = {
            "_source": src,
            "orderId": base_id,
            "txId": tx_id,
            "coin": coin,
            "size": _dec_str(amt),
            "amount": _dec_str(amt),
            "status": status_norm,
            "createdTime": str(ts_ms),
            "ts": str(ts_ms),
        }
        return ParsedRecord("transfers", "bills", rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id in ("okx", "bybit", "kucoin", "bingx"):
        bucket = "deposits" if is_deposit else "withdrawals"
        payload = {
            "id": base_id,
            "txId": tx_id,
            "txID": tx_id,
            "walletTxId": tx_id or base_id,
            "ccy": coin,
            "coin": coin,
            "currency": coin,
            "amt": _dec_str(amt),
            "amount": _dec_str(amt),
            "status": status_norm,
            "state": "2" if status_norm == "success" else "0",
            "ts": str(ts_ms),
            "createdAt": ts_ms,
            "createTime": str(ts_ms),
            "successAt": str(ts_ms),
        }
        return ParsedRecord("transfers", bucket, base_id, float(ts_ms), payload, fp, source_file)

    payload = {
        "id": base_id,
        "txId": tx_id,
        "coin": coin,
        "currency": coin,
        "type": direction,
        "amount": _dec_str(amt if is_deposit else -amt),
        "change": _dec_str(amt if is_deposit else -amt),
        "status": status_norm,
        "time": int(ts_ms // 1000),
        "ts": ts_ms,
    }
    return ParsedRecord("transfers", target_bucket, base_id, float(ts_ms), payload, fp, source_file)


def _parse_bills_row(
    adapter_id: str, row: Mapping[str, str], target_bucket: str,
    tz_offset_hours: int, row_idx: int, source_file: str,
) -> ParsedRecord | None:
    ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
    if ts_ms <= 0:
        return None
    coin = (_pick(row, _H_COIN) or "USDT").upper()
    amt, _ = _parse_amount_unit(_pick(row, _H_QTY) or _pick(row, _H_CHANGE), coin)
    fee, _ = _parse_amount_unit(_pick(row, _H_FEE), coin)
    bal, _ = _parse_amount_unit(_pick(row, _H_BALANCE), coin)
    b_type = _pick(row, _H_TYPE)
    sym = _normalize_symbol(_pick(row, _H_SYMBOL))
    bill_id = _pick(row, _H_ORDER_ID) or f"imp_bill_{coin}_{ts_ms}_{_stable_hash(b_type, amt, fee, row_idx)}"
    fp = ("bill", coin, int(ts_ms // 1000), round(float(amt), 6), b_type.lower())
    if adapter_id == "bitget":
        src = "v3_uta_fin"
        rec_id = f"{src}_{bill_id}"
        payload = {
            "_source": src,
            "id": bill_id,
            "coin": coin,
            "symbol": sym,
            "type": b_type,
            "businessType": b_type,
            "amount": _dec_str(amt),
            "fee": _dec_str(fee),
            "balance": _dec_str(bal),
            "ts": str(ts_ms),
        }
        return ParsedRecord("bills", "bills", rec_id, float(ts_ms), payload, fp, source_file)

    if adapter_id == "binance":
        op_l = b_type.strip().lower()
        remark = _pick(row, _H_REMARK)
        # Binance「交易流水」contains external cashflows + futures income + internal transfers
        if "p2p" in op_l:
            cf_type = "C2C_BUY" if amt > 0 else "C2C_SELL"
            m_p2p = re.search(r"(\d{15,24})", remark)
            cf_key = f"c2c_{m_p2p.group(1)}" if m_p2p else f"imp_c2c_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
            cf_fp = ("bn_cf", cf_type, coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
            payload = {
                "cf_key": cf_key,
                "cf_type": cf_type,
                "time_ms": ts_ms,
                "asset": coin,
                "amount": _dec_str(abs(amt)),
                "fee": "0",
                "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                "_import_file": source_file,
            }
            return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

        if op_l in ("deposit", "withdraw", "充值", "提现", "提币"):
            cf_type = "DEPOSIT" if (op_l in ("deposit", "充值") or amt > 0) else "WITHDRAW"
            cf_key = f"imp_{cf_type.lower()}_{coin}_{ts_ms}_{_stable_hash(cf_type, coin, ts_ms, _dec_str(abs(amt)))}"
            cf_fp = ("bn_cf", cf_type, coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
            payload = {
                "cf_key": cf_key,
                "cf_type": cf_type,
                "time_ms": ts_ms,
                "asset": coin,
                "amount": _dec_str(abs(amt)),
                "fee": "0",
                "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                "_import_file": source_file,
            }
            return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

        if "merchant acquiring" in op_l or "binance pay" in remark.lower():
            if "crypto box" in op_l:
                return None
            m_pay = re.search(r"(P_[A-Za-z0-9]+)", remark)
            cf_key = f"pay_{m_pay.group(1)}" if m_pay else f"imp_pay_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
            cf_fp = ("bn_cf", "PAY", coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
            payload = {
                "cf_key": cf_key,
                "cf_type": "PAY",
                "time_ms": ts_ms,
                "asset": coin,
                "amount": _dec_str(amt),
                "fee": "0",
                "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                "_import_file": source_file,
            }
            return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

        inc_map = {
            "realized profit and loss": "REALIZED_PNL",
            "fee": "COMMISSION",
            "funding fee": "FUNDING_FEE",
            "referee commission": "COMMISSION_REBATE",
        }
        inc_type = inc_map.get(op_l)
        if inc_type:
            m_tid = re.search(r"TradeID\s*-\s*(\d+)", remark, flags=re.IGNORECASE)
            trade_id = m_tid.group(1) if m_tid else ""
            inc_key = f"imp_{inc_type}_{ts_ms}_{coin}_{_dec_str(amt)}_{trade_id or _stable_hash(inc_type, ts_ms, coin, _dec_str(amt), remark)}"
            inc_fp = ("bn_inc", inc_type, coin, int(ts_ms // 1000), round(float(amt), 6))
            payload = {
                "symbol": sym,
                "incomeType": inc_type,
                "income": _dec_str(amt),
                "asset": coin,
                "time": ts_ms,
                "info": b_type,
                "tradeId": trade_id,
                "_import_file": source_file,
            }
            return ParsedRecord("bills", "income", inc_key, float(ts_ms), payload, inc_fp, source_file)

        # Skip internal wallet transfers / copy portfolio / convert / crypto box to avoid double-counting
        if any(
            k in op_l
            for k in ("transfer", "copy portfolio", "binance convert", "crypto box", "small assets", "划转", "闪兑")
        ):
            return None

    payload = {
        "id": bill_id,
        "billId": bill_id,
        "coin": coin,
        "currency": coin,
        "symbol": sym,
        "type": b_type,
        "amount": _dec_str(amt),
        "fee": _dec_str(fee),
        "balance": _dec_str(bal),
        "ts": str(ts_ms),
        "time": ts_ms,
    }
    return ParsedRecord("bills", target_bucket, bill_id, float(ts_ms), payload, fp, source_file)


_ROW_PARSERS = {
    "positions": _parse_positions_row,
    "fills": _parse_fills_row,
    "orders": _parse_orders_row,
    "transfers": _parse_transfers_row,
    "bills": _parse_bills_row,
}


def _build_venue_record(
    adapter_id: str,
    category: str,
    row: Mapping[str, str],
    *,
    tz_offset_hours: int,
    batch_id: str,
    source_file: str,
    row_idx: int,
) -> ParsedRecord | None:
    """Convert a raw CSV row into the target exchange's native record payload."""
    buckets = _VENUE_TARGET_BUCKETS.get(adapter_id)
    if not buckets:
        return None
    parse = _ROW_PARSERS.get(category)
    if parse is None:
        return None
    if category in ("positions", "fills", "orders"):
        trade_type = _pick(row, _H_TRADE_TYPE)
        if trade_type and not _is_futures_trade_type(trade_type):
            return None
    record = parse(adapter_id, row, buckets[category], tz_offset_hours, row_idx, source_file)
    if record is not None:
        # Preserve the historical JSON field order for bytewise comparisons in the store.
        filename = record.payload.pop("_import_file", None)
        record.payload.update(_import_source="file", _import_batch_id=batch_id)
        if filename is not None:
            record.payload["_import_file"] = filename
    return record
