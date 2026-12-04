"""Read-only Hong Kong equity history, quotes and holdings derived from that history."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from decimal import Decimal

from opentradeledger.adapters.stock_flows import equity_fill_row
from opentradeledger.core.venue_primitives import dec, f2, norm_ms


HK = "/sapi/v1/equity-hk"
DAY = 86_400_000
# Start before the public launch so the first backfill includes opening day.
HISTORY_START = int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _receipt_key(row, conversion):
    if not isinstance(row, dict):
        return None
    if conversion:
        key = row.get("id")
        if str(key).isdecimal() and row.get("status") in {"S", "P", "F"}:
            return str(key)
    elif row.get("executionId") and row.get("symbol") and row.get("side") in {"BUY", "SELL"}:
        return (row["symbol"], row.get("orderId", ""), row["executionId"])
    return None


async def _history(safe_get, *, conversion, start, now, saved, warnings):
    path = HK + ("/tokenized/history" if conversion else "/trade/history")
    records = {_receipt_key(r, conversion): r for r in saved}
    while start <= now:
        end = min(start + 29 * DAY, now)
        window = [("startTime", start), ("endTime", end)]
        seen = set()
        page, cursor = 1, None
        while True:
            if conversion:
                params = [("limit", 100), ("fromId", cursor)]
            else:
                params = [("size", 100), ("current", page)]
            payload = await safe_get(path, [*window, *params], warnings=warnings)
            batch = payload.get("rows") if isinstance(payload, dict) else None
            if not isinstance(batch, list):
                if payload is not None:
                    warnings.append(f"{path}: missing rows")
                return list(records.values()), False
            keys = [_receipt_key(r, conversion) for r in batch]
            if None in keys or (batch and not set(keys) - seen):
                warnings.append(f"{path}: incomplete or repeated history page")
                return list(records.values()), False
            seen.update(keys)
            records.update(zip(keys, batch))
            if conversion:
                if payload.get("hasMore") is False:
                    break
                next_id = payload.get("nextLastId")
                if (payload.get("hasMore") is not True or not batch or not str(next_id).isdecimal()
                        or int(next_id) <= 0 or (cursor is not None and int(next_id) >= cursor)):
                    warnings.append(f"{path}: incomplete conversion cursor")
                    return list(records.values()), False
                cursor = int(next_id)
            else:
                total = payload.get("total")
                if type(total) is not int or total < 0 or payload.get("page", page) != page or len(seen) > total:
                    warnings.append(f"{path}: inconsistent execution page or total")
                    return list(records.values()), False
                if len(seen) == total:
                    break
                if len(batch) < 100:
                    warnings.append(f"{path}: fewer executions than reported total")
                    return list(records.values()), False
                page += 1
        start = end + 1
    return list(records.values()), True


async def fetch_hk_equities(safe_get, now, previous, warnings):
    # Keep complete account-scoped history for holdings, including old open lots.
    # Revisit pending conversions even after the ordinary overlap has elapsed.
    start = max(HISTORY_START, int(previous.get("checked_ms") or 0) - DAY)
    for row in previous.get("conversions", []):
        if row.get("status") == "P":
            start = min(start, max(HISTORY_START, norm_ms(row.get("createdAt"))))
    trades, trades_ok = await _history(
        safe_get, conversion=False, start=start, now=now, saved=previous.get("trades", []), warnings=warnings,
    )
    conversions, conv_ok = await _history(
        safe_get, conversion=True, start=start, now=now, saved=previous.get("conversions", []), warnings=warnings,
    )
    complete = trades_ok and conv_ok
    bundle = {"trades": trades, "conversions": conversions, "history_complete": complete,
              "checked_ms": now if complete else previous.get("checked_ms", 0), "quotes": {}, "fx": []}
    if complete:
        symbols = sorted(_open_lots(bundle))
        for offset in range(0, len(symbols), 100):
            quoted = await safe_get(HK + "/market/quote", [("symbol", ",".join(symbols[offset:offset + 100]))],
                                    signed=False, warnings=warnings)
            if isinstance(quoted, list):
                bundle["quotes"].update({r["symbol"]: r for r in quoted if isinstance(r, dict) and r.get("symbol")})
        if symbols:
            rates = await safe_get(HK + "/fx/rate", [("timestamp", now)], signed=False, warnings=warnings)
            bundle["fx"] = rates if isinstance(rates, list) else []
    return bundle


def hk_token_catalog(catalog, conversions):
    # A signed, successful share conversion also identifies a token delisted from today's directory.
    rows = {r["assetCode"]: {**r, "stock_market": "HK"} for r in catalog
            if isinstance(r, dict) and r.get("assetCode") and r.get("underlyingEquitySymbol")}
    for r in conversions:
        if r.get("status") == "S" and r.get("tokenizedAsset") and r.get("underlyingSymbol"):
            token = r["tokenizedAsset"]
            rows.setdefault(token, {"assetCode": token, "underlyingEquitySymbol": r["underlyingSymbol"],
                                    "stock_market": "HK"})
    return list(rows.values())


def hk_cash_activity(meta, bundle):
    rows = {}
    receipt_fees = {}
    for r in bundle.get("trades", []):
        if not _receipt_key(r, False):
            continue
        row = equity_fill_row(
            meta, channel="equity:HK", symbol=r["symbol"],
            trade_id=json.dumps([r.get("orderId"), r["executionId"]], separators=(",", ":")),
            side=r.get("side"), time_ms=norm_ms(r.get("executionAt")), qty=r.get("qty"),
            price=r.get("price"), quote_amount=r.get("total"), quote_asset="HKD", fee=r.get("fee"), fee_asset="HKD",
        )
        if row:
            row.update(stock_market="HK", quote_currency="HKD")
            if r.get("quote"):
                row["settlement_currency"] = r["quote"]
            rate = dec(r.get("fillFxRate"))
            if rate > 0:
                row["settlement_fx_rate"] = str(r["fillFxRate"])
            key = row["flow_id"]
            rows[key] = row
            fee = dec(r.get("fee"))
            # The booking rate is HKD per 1 USDC. Today's valuation rate is not a fill rate.
            receipt_fees[key] = ("USD", fee / rate) if rate > 0 and r.get("quote") == "USDC" else ("HKD", fee)
    for r in bundle.get("conversions", []):
        if r.get("status") != "S" or r.get("convertType") not in {"MINT", "REDEEM"}:
            continue
        mint = r["convertType"] == "MINT"
        token, stock = r.get("tokenizedAsset"), r.get("underlyingSymbol")
        if not token or not stock or token == stock or dec(r.get("underlyingAssetAmount")) <= 0:
            continue
        units = dec(r.get("tokenizedAssetAmount"))
        fee = dec(r.get("fee"))
        if units <= 0 or fee < 0:
            continue
        # HK history's tokenizedAssetAmount excludes fees. Net wallet debit/credit includes them.
        qty = dec(r.get("netAmount"), str(units - fee)) if mint else units + fee
        row = equity_fill_row(
            meta, channel="conversion:HK", symbol=token, trade_id=r.get("id"), side="buy" if mint else "sell",
            time_ms=norm_ms(r.get("updatedAt")), qty=qty, quote_asset=stock, quote_amount=r["underlyingAssetAmount"],
            fee=r.get("fee"), fee_asset=token,
        )
        if row:
            row.update(type=r["convertType"].title(), type_zh="股票代币铸造" if mint else "股票代币赎回", stock_market="HK")
            key = row["flow_id"]
            rows[key] = row
            receipt_fees[key] = (token, fee)
    fees = defaultdict(Decimal)
    for currency, amount in receipt_fees.values():
        if amount:
            fees[currency] += amount
    return rows, fees.pop("USD", Decimal(0)), {key: float(value) for key, value in fees.items() if value}


def _open_lots(bundle):
    events = defaultdict(list)
    trades = {_receipt_key(r, False): r for r in bundle.get("trades", [])}
    conversions = {_receipt_key(r, True): r for r in bundle.get("conversions", [])}
    for r in trades.values():
        events[r.get("symbol")].append((norm_ms(r.get("executionAt")), r.get("side"), dec(r.get("qty")), r))
    for r in conversions.values():
        if r.get("status") == "S":
            events[r.get("underlyingSymbol")].append(
                (norm_ms(r.get("updatedAt")), r.get("convertType"), dec(r.get("underlyingAssetAmount")), r)
            )
    lots = {}
    for symbol, history in events.items():
        qty = cost_hkd = cost_usd = Decimal(0)
        for ts, kind, size, r in sorted(history, key=lambda e: e[0]):
            if ts <= 0 or size <= 0:
                break
            if kind == "BUY":
                price, rate = dec(r.get("price")), dec(r.get("fillFxRate"))
                cost_hkd = cost_hkd + size * price if cost_hkd is not None and price > 0 else None
                cost_usd = (cost_usd + size * price / rate if cost_usd is not None and price > 0
                            and rate > 0 and r.get("quote") == "USDC" else None)
                qty += size
            elif kind == "REDEEM":
                # The underlying acquisition cost is not given on the conversion receipt.
                qty += size
                cost_hkd = cost_usd = None
            elif kind in {"SELL", "MINT"} and size <= qty:
                remaining = (qty - size) / qty
                cost_hkd = cost_hkd * remaining if cost_hkd is not None else None
                cost_usd = cost_usd * remaining if cost_usd is not None else None
                qty -= size
                if not qty:
                    cost_hkd = cost_usd = Decimal(0)
            else:
                break
        else:
            if symbol and qty > 0:
                lots[symbol] = (qty, cost_hkd, cost_usd)
    return lots


def hk_holdings(meta, bundle, *, corporate_actions=(), account_uid=""):
    if not bundle.get("history_complete"):
        return []
    rate = next((dec(r.get("fxRate")) for r in bundle.get("fx", []) if isinstance(r, dict)
                 and r.get("currency") == "HKD" and r.get("quoteAsset") == "USDC"), Decimal(0))
    # A balance-changing corporate action can invalidate a position derived solely from
    # executions and conversions. The HK API has no position snapshot to reconcile it to.
    affected = {str(r.get("assetCode") or "").upper().removeprefix("EQ_") for r in corporate_actions
                if isinstance(r, dict) and r.get("eventType") != "CASH_DIVIDEND" and dec(r.get("amount"))
                and (not account_uid or not r.get("userId") or str(r["userId"]) == account_uid)}
    rows = []
    for symbol, (qty, cost_hkd, cost_usd) in sorted(_open_lots(bundle).items()):
        if symbol in affected:
            continue
        quote = bundle.get("quotes", {}).get(symbol, {})
        bid = dec(quote.get("bidPrice"))
        native = bid if bid > 0 else None
        usd = native / rate if native is not None and rate > 0 else None
        value = usd * qty if usd is not None else None
        pnl = value - cost_usd if value is not None and cost_usd is not None else None
        native_value = qty * native if native is not None else None
        native_pnl = native_value - cost_hkd if native_value is not None and cost_hkd is not None else None
        rows.append({
            "venue_id": meta.venue_id, "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
            "symbol": symbol, "name": symbol, "channel": "HK Equity", "channel_zh": "港股正股",
            "stock_market": "HK", "position_source": "reconstructed", "quote_currency": "HKD",
            "shares": f2(qty, 4), "avg_cost_native": f2(cost_hkd / qty, 4) if cost_hkd is not None else None,
            "current_price_native": f2(native, 4) if native is not None else None,
            "market_value_native": f2(native_value, 2) if native_value is not None else None,
            "pnl_native": f2(native_pnl, 2) if native_pnl is not None else None,
            "avg_cost_usd": f2(cost_usd / qty, 4) if cost_usd is not None else None,
            "current_price_usd": f2(usd, 4) if usd is not None else None,
            "market_value_usd": f2(value, 2) if value is not None else None,
            "pnl_usd": f2(pnl, 2) if pnl is not None else None,
            "pnl_pct": f2(pnl * 100 / cost_usd, 2) if pnl is not None and cost_usd else None,
        })
    return rows
