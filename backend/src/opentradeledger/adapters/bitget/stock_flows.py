"""Map Stock+ cash postings and spot equity-token executions to separate source records."""
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from hashlib import sha256
import json
from typing import Any

from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.stock_flows import equity_fill_row, equity_movement_row
from opentradeledger.core.venue_primitives import dec, fmt_bj, norm_ms


def stock_fills(live: Mapping[str, Any]) -> Iterable[dict]:
    fills = (live.get("stock_bundle") or {}).get("spot_stock_fills") or {}
    for token, rows in fills.items():
        for row in rows:
            if isinstance(row, dict):
                yield {**row, "symbol": row.get("symbol") or f"{token}USDT"}


def token_pair(row: Mapping[str, Any]) -> tuple[str, str] | None:
    if str(row.get("category") or "SPOT").upper() != "SPOT":
        return None
    pair = str(row.get("symbol") or "").upper()
    for quote in ("USDT", "USDC", "USD", "EUR", "BTC", "ETH"):
        if pair.endswith(quote) and classify_spot_stock_token(pair[:-len(quote)], exchange="BITGET"):
            return pair[:-len(quote)], quote
    return None


def token_cash_rows(meta, fills: Iterable[Mapping[str, Any]]) -> list[dict]:
    result = {}
    for row in fills:
        pair = token_pair(row)
        fid = row.get("execId") or row.get("tradeId") or row.get("id")
        if not pair or not fid:
            continue
        base, quote = pair
        fee_detail = row.get("feeDetail") or []
        if isinstance(fee_detail, Mapping):
            fee_detail = [fee_detail]
        fees = {}
        for part in fee_detail:
            if isinstance(part, Mapping) and part.get("feeCoin"):
                coin = str(part["feeCoin"]).upper()
                fees[coin] = fees.get(coin, 0) + abs(dec(part.get("totalFee") or part.get("fee")))
        # Keep different denominations separate instead of summing incomparable fees.
        fee_asset, fee = next(iter(fees.items())) if len(fees) == 1 else ("", None)
        flow = equity_fill_row(
            meta, symbol=base, trade_id=f"{quote}:{fid}", side=row.get("side"),
            time_ms=norm_ms(row.get("createdTime") or row.get("execTime") or row.get("cTime") or row.get("time")),
            qty=row.get("execQty") or row.get("size") or row.get("quantity"),
            price=row.get("execPrice") or row.get("priceAvg") or row.get("price"),
            quote_amount=row.get("execValue") or row.get("amount"), quote_asset=quote, fee=fee, fee_asset=fee_asset,
        )
        if flow:
            if len(fees) > 1:
                flow["fee_detail"] = " + ".join(f"{v:f} {c}" for c, v in sorted(fees.items()) if v)
            result[flow["flow_id"]] = flow
    return list(result.values())


def token_movements(meta, bills: Iterable[Mapping[str, Any]]) -> list[dict]:
    result = {}
    for row in bills:
        coin = str(row.get("coin") or "").upper()
        if not classify_spot_stock_token(coin, exchange="BITGET"):
            continue
        source = row.get("_source")
        status = str(row.get("status") or "").lower()
        if status and status not in {"success", "completed", "done"}:
            continue
        kind = str(row.get("businessType") or row.get("type") or "").lower()
        qty = dec(row.get("size") if row.get("size") is not None else row.get("amount"))
        rid = row.get("bizOrderId") or row.get("orderId") or row.get("billId") or row.get("id")
        fee = None
        fee_asset = ""
        if source in {"v3_deposit", "v3_withdraw"} and status:
            name = "Deposit" if source == "v3_deposit" else "Withdrawal"
            qty = abs(qty) if name == "Deposit" else -abs(qty)
            fee = row.get("fee")
            fee_asset = row.get("feeCoin") or row.get("feeCurrency") or coin
        elif source == "v2_spot_bill" and kind in {"deposit", "withdraw"}:
            name = "Deposit" if kind == "deposit" else "Withdrawal"
            if (kind == "deposit" and qty <= 0) or (kind == "withdraw" and qty >= 0):
                continue
        elif source in {"v3_funding_fin", "v2_spot_bill"} and kind in {"dividend", "transfer_in", "transfer_out"}:
            name = {"dividend": "Dividend", "transfer_in": "Transfer In", "transfer_out": "Transfer Out"}[kind]
        else:
            # Deposits/withdrawals can also appear in funding and tax ledgers.
            # Spot fills already include their trading fees.
            continue
        if not rid:
            continue
        channel = "wallet" if name in {"Deposit", "Withdrawal"} else source
        flow = equity_movement_row(
            meta, symbol=coin, record_id=f"{name}:{rid}", kind=name, channel=channel, qty=qty,
            time_ms=norm_ms(row.get("createdTime") or row.get("cTime") or row.get("ts")),
            fee=fee, fee_asset=fee_asset,
        )
        if flow:
            result[flow["flow_id"]] = flow
    return list(result.values())


def cash_time_ms(row: Mapping[str, Any]) -> int:
    raw = row.get("businessTime") or row.get("cTime") or row.get("ts") or row.get("time")
    if isinstance(raw, str) and "T" in raw:
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return int(stamp.timestamp() * 1000) if stamp.tzinfo else 0
        except (ValueError, OSError, OverflowError):
            return 0
    return norm_ms(raw)


def cash_receipts(rows: Iterable[Mapping[str, Any]]) -> Iterable[dict]:
    """Cash-flow has no documented ID. Keep multiplicity for identical postings."""
    count = Counter()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        amount = next((row[key] for key in ("amount", "change", "balance") if row.get(key) not in (None, "")), None)
        name = str(row.get("transactionFlowName") or row.get("type") or row.get("bizType") or "").strip()
        if amount is None or not dec(amount) or not name or not cash_time_ms(row):
            continue
        if row.get("_stock_flow_id"):
            yield dict(row)
            continue
        rid = row.get("id") or row.get("billId") or row.get("flowId") or row.get("transactionId")
        if rid is None:
            parts = [cash_time_ms(row), name, row.get("direction"), row.get("currency"), row.get("symbol"),
                     str(dec(amount).normalize()), row.get("description")]
            fingerprint = sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
            count[fingerprint] += 1
            rid = f"{fingerprint}:{count[fingerprint]}"
        yield {**row, "_stock_flow_id": f"stockplus:cash:{rid}"}


def native_cash_rows(meta, receipts: Iterable[Mapping[str, Any]]) -> list[dict]:
    result = {}
    for row in cash_receipts(receipts):
        name = str(row.get("transactionFlowName") or row.get("type") or row.get("bizType") or "")
        coin = str(row.get("currency") or "USD").upper()
        amount = next(dec(row[key]) for key in ("amount", "change", "balance") if row.get(key) not in (None, ""))
        direction = str(row.get("direction") or "").lower()
        if direction in ("in", "out"):
            amount = abs(amount) if direction == "in" else -abs(amount)
        name_u = name.upper()
        name_zh = name
        for prefix, label in (("BUY", "美股买入"), ("SELL", "美股卖出"), ("DEPOSIT", "股票账户转入"),
                              ("WITHDRAW", "股票账户转出"), ("WITHDRAWAL", "股票账户转出"), ("DIVIDEND", "美股现金分红"),
                              ("CASH DIVIDEND", "美股现金分红"), ("TRADING FEE", "交易手续费"), ("FEE", "手续费")):
            if name_u == prefix or name_u.startswith(prefix + " ") or name_u.startswith(prefix + "_"):
                name_zh = label
                break
        ts_ms = cash_time_ms(row)
        rid = row["_stock_flow_id"]
        result[rid] = {
            "flow_id": rid, "venue_id": "bitget", "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh, "time_ms": ts_ms,
            "time_str": fmt_bj(ts_ms, "%Y-%m-%d %H:%M"), "type": name, "type_zh": name_zh,
            "symbol": str(row.get("symbol") or coin), "change": f"{amount:+f} {coin}",
        }
    return list(result.values())


async def archive_stock_history(scope, client, live, previous, now_s, full):
    warnings = []
    stock = live.get("stock_bundle") or {}
    mode = str(live.get("account_mode") or "UTA")
    fills = [*stock_fills(previous), *stock_fills(live)]
    last = scope.get_kv(f"stock_token_history_sec:{mode}", 0)
    scanned = False
    if "spot_stock_fills" in stock and hasattr(client, "fetch_stock_token_history"):
        if full and last:
            scope.set_kv(f"stock_token_history_sec:{mode}", 0)
        since = now_s - 90 * 86400 if full or not last else min(now_s - 86400, last)
        fills.extend(await client.fetch_stock_token_history(
            account_mode=mode, since_sec=since, until_sec=now_s, warnings=warnings,
        ))
        scanned = not warnings
    scope.upsert_records("stock_token_fills", [
        r for r in fills if token_pair(r) and (r.get("execId") or r.get("tradeId") or r.get("id"))
    ], key_fn=lambda r: f"{r['symbol']}:{r.get('execId') or r.get('tradeId') or r.get('id')}",
       ts_fn=lambda r: norm_ms(r.get("createdTime") or r.get("execTime") or r.get("cTime")))
    if scanned:
        scope.set_kv(f"stock_token_history_sec:{mode}", now_s)

    cash = [
        *cash_receipts((previous.get("stock_bundle") or {}).get("stockplus_cashflows") or []),
        *cash_receipts(stock.get("stockplus_cashflows") or []),
    ]
    cash_warnings = []
    account = stock.get("stockplus_account")
    # The native account response includes a currency list even after the last sale.
    cash_scanned = False
    if (account or stock.get("stockplus_positions")) and hasattr(client, "fetch_stock_cash_history"):
        last = scope.get_kv("stockplus_cash_history_sec", 0)
        if full and last:
            scope.set_kv("stockplus_cash_history_sec", 0)
        since = now_s - 365 * 86400 if full or not last else min(now_s - 7 * 86400, last)
        receipts = await client.fetch_stock_cash_history(since_sec=since, until_sec=now_s, warnings=cash_warnings)
        cash.extend(cash_receipts(receipts))
        cash_scanned = not cash_warnings
    scope.upsert_records("stockplus_cashflows", cash, key_fn=lambda r: r["_stock_flow_id"], ts_fn=cash_time_ms)
    if cash_scanned:
        scope.set_kv("stockplus_cash_history_sec", now_s)
    return warnings + cash_warnings
