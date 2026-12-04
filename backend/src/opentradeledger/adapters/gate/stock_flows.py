"""Gate stock-token fills for the cash ledger, independent of current inventory."""
from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
import json
from typing import Any

from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.gate.stock_markets import deal_key, deal_metadata, quote_and_rate, receipt_unit, stock_market
from opentradeledger.adapters.gate.cashflows import book_status_ok, external_flow_kind
from opentradeledger.adapters.stock_flows import equity_fill_row, equity_movement_row
from opentradeledger.core.venue_primitives import dec, norm_ms


_STOCK_TYPES_ZH = {
    "150311": "股票代币兑换（股票转入）", "150312": "股票代币兑换（股票转出）",
    "stock-token swap - stock credit": "股票代币兑换（股票转入）",
    "stock-token swap - stock debit": "股票代币兑换（股票转出）",
    "airdrop reward": "空投奖励", "deposit": "资金转入", "withdrawal": "资金转出",
    "withdraw": "资金转出", "fee": "手续费", "dividend": "分红", "buy": "买入",
    "sell": "卖出", "award": "空投奖励",
}

IPO_CODES = {"150222", "150223", "150256", "150258"}


def transaction_type_zh(row):
    name = str(row.get("type_desc") or row.get("type") or "").strip()
    return _STOCK_TYPES_ZH.get(name.lower(), name)


def is_ipo_cash_posting(row):
    unit = str(row.get("unit_text") or row.get("asset") or "").strip().upper()
    if unit != "USDT":
        return False
    detail = row.get("detail") or {}
    name = " ".join(str(x or "") for x in (
        row.get("type"), row.get("type_desc"), detail.get("type") if isinstance(detail, Mapping) else None,
    )).lower()
    return bool({str(row.get("type")), str(row.get("code"))} & IPO_CODES) or any(
        word in name for word in ("ipo", "launchpad", "新股认购", "新股申购", "打新")
    )


def unbooked_ipo_postings(spot_rows, stock_rows):
    """Match Gate's two receipts for an IPO by amount and posting time or related ID."""
    remaining = list(spot_rows)
    receipts = [r for r in stock_rows if is_ipo_cash_posting(r)]
    for receipt in receipts:
        amount = dec(receipt.get("change"))
        ref = str(receipt.get("ref_id") or "")
        stamp = norm_ms(receipt.get("time")) // 1000
        associated = [
            row for row in remaining if
            (ref and ref in {str(row.get("id") or ""), str(row.get("text") or ""), str(row.get("ref_id") or "")})
            or (stamp and norm_ms(row.get("time")) // 1000 == stamp)
        ]
        single = next((row for row in associated if dec(row.get("change")) == amount), None)
        if single is not None:
            remaining.remove(single)
        elif associated and sum(dec(row.get("change")) for row in associated) == amount:
            for row in associated:
                remaining.remove(row)
    return remaining


def transaction_key(row: Mapping[str, Any], *, include_market: bool = True) -> str:
    # ref_id identifies the business, which can post both cash and shares.
    # Replayed postings have the same timestamp, leg, denomination and amount.
    leg = [
        str(row.get("ref_id") or ""), norm_ms(row.get("time")),
        str(row.get("type") or "").lower(), str(row.get("asset") or "").upper(),
        str(row.get("symbol") or "").upper(), str(row.get("unit_text") or row.get("asset") or "").lower(),
        str(dec(row.get("change")).normalize()),
    ]
    detail = row.get("detail")
    market = stock_market(row) or (stock_market(detail) if isinstance(detail, Mapping) else "")
    if include_market and market:
        leg.append(market)
    if not leg[0]:
        leg.append(str(row.get("balance") or ""))
    return json.dumps(leg, ensure_ascii=False, separators=(",", ":"))


def distinct_transactions(rows):
    # An older archive can contain a copy without the exchange field. Prefer
    # the market-tagged receipt while keeping distinct same-symbol markets.
    result = {}
    tagged = set()
    for row in rows:
        key = transaction_key(row)
        old_key = transaction_key(row, include_market=False)
        if key != old_key:
            tagged.add(old_key)
            result.pop(old_key, None)
        elif old_key in tagged:
            continue
        result[key] = row
    return result


def native_fill_activity(meta, deals, orders, receipts):
    """Display each ordinary-stock fill and attach its expressly linked settlement legs once."""
    fills = {}
    by_order = defaultdict(list)
    by_trade = defaultdict(list)
    quantities = defaultdict(Decimal)
    for deal in deals:
        oid = str(deal.get("order_id") or "")
        key = deal_key(deal)
        if not key or key in fills or not oid:
            continue
        order = orders.get(oid, {})
        symbol = str(deal.get("symbol") or order.get("symbol") or "").upper()
        market = stock_market(deal) or stock_market(order)
        if (order.get("symbol") and symbol != str(order["symbol"]).upper()
                or stock_market(deal) and stock_market(order) and stock_market(deal) != stock_market(order)):
            continue
        metadata = deal_metadata(deal, order)
        currency, _ = quote_and_rate(metadata)
        side = {"1": "sell", "2": "buy"}.get(str(metadata.get("side")), "")
        timestamp = norm_ms(deal.get("time") or deal.get("create_time"))
        order_time = not timestamp
        if order_time:
            timestamp = norm_ms(order.get("time_done"))
        # The official deal schema can omit its timestamp. Use the linked order
        # completion time only when known, and explicitly label its provenance.
        flow = equity_fill_row(
            meta, symbol=symbol, trade_id=key, time_ms=timestamp, side=side,
            qty=deal.get("quantity"), price=deal.get("price"), quote_amount=deal.get("value"),
            quote_asset=currency, fee=deal.get("fee"), fee_asset=currency, channel="gate_stock_deal",
        )
        if not flow:
            continue
        if market:
            flow["stock_market"] = market
        if currency:
            flow["quote_currency"] = currency
        if order_time:
            flow["time_basis"] = "order_done"
        fills[key] = flow
        by_order[oid].append(key)
        if deal.get("deal_id") is not None:
            by_trade[str(deal["deal_id"])].append(key)
        quantities[oid] += dec(deal.get("quantity"))

    covered = set()
    for receipt in receipts:
        side = str(receipt.get("type") or "").lower()
        if side not in {"buy", "sell"}:
            continue
        detail = receipt.get("detail")
        detail = detail if isinstance(detail, Mapping) else {}
        oid = str(detail.get("order_id") or receipt.get("order_id") or "")
        trade_id = str(detail.get("deal_id") or receipt.get("deal_id") or "")
        if trade_id:
            keys = by_trade.get(trade_id, [])
            if oid:
                keys = [key for key in keys if key in by_order.get(oid, [])]
        else:
            order = orders.get(oid) or {}
            if not oid or quantities[oid] != dec(order.get("fill_volume") or order.get("filled_amount")):
                continue
            keys = by_order.get(oid, [])
        symbol = str(receipt.get("symbol") or "").upper()
        market = stock_market(receipt) or stock_market(detail)
        matches = [key for key in keys if fills[key]["type"].lower() == side
                   and (not symbol or symbol == fills[key]["symbol"])
                   and (not market or market == fills[key].get("stock_market"))]
        if not matches or (trade_id and len(matches) != 1) or len(matches) != len(keys):
            continue
        # An order-level settlement may cover several executions. Keep all of
        # them, carrying the cash/share posting only once on the last execution.
        target = fills[matches[-1]]
        unit = receipt_unit(receipt, target.get("stock_market"))
        if receipt.get("change") in (None, "") or not unit:
            continue
        settlement = f"{receipt['change']} {unit}"
        target["settlement_detail"] = " / ".join(filter(None, [target.get("settlement_detail"), settlement]))
        covered.add(transaction_key(receipt))
    return list(fills.values()), covered


def stock_fills(live: Mapping[str, Any]) -> Iterable[dict]:
    trades = (live.get("spot_stock_bundle") or {}).get("trades") or {}
    for token, rows in trades.items():
        for row in rows:
            if isinstance(row, dict):
                # Before the history archive, trades were fetched per <token>_USDT.
                yield {**row, "currency_pair": row.get("currency_pair") or f"{token}_USDT"}


def token_pair(row: Mapping[str, Any]) -> tuple[str, str] | None:
    pair = str(row.get("currency_pair") or "").upper().split("_")
    if len(pair) == 2 and pair[1] and classify_spot_stock_token(pair[0], exchange="GATE"):
        return pair[0], pair[1]
    return None


def token_cash_rows(meta, fills: Iterable[Mapping[str, Any]]) -> list[dict]:
    result = {}
    for row in fills:
        pair = token_pair(row)
        if not pair or not row.get("id"):
            continue
        base, quote = pair
        fee, fee_asset = row.get("fee"), row.get("fee_currency")
        if dec(row.get("gt_fee")) > 0:
            fee, fee_asset = row["gt_fee"], "GT"
        elif dec(row.get("point_fee")) > 0:
            fee, fee_asset = row["point_fee"], "POINT"
        flow = equity_fill_row(
            meta, symbol=base, trade_id=f"{quote}:{row['id']}", side=row.get("side"),
            time_ms=norm_ms(row.get("create_time_ms") or row.get("create_time") or row.get("time")),
            qty=row.get("amount"), price=row.get("price"), quote_asset=quote,
            fee=fee, fee_asset=fee_asset or "",
        )
        if flow:
            result[flow["flow_id"]] = flow
    return list(result.values())


def token_movements(meta, book: Iterable[Mapping[str, Any]]) -> list[dict]:
    result = []
    for row in book:
        coin = str(row.get("currency") or "").upper()
        if not row.get("id") or not book_status_ok(row) or not classify_spot_stock_token(coin, exchange="GATE"):
            continue
        kind = str(row.get("type") or "").lower()
        qty = dec(row.get("change"))
        external = external_flow_kind(kind, str(row.get("code") or ""), qty)
        if external in {"in", "out"}:
            name = "Deposit" if external == "in" else "Withdrawal"
        elif kind in {"transfer", "margin_in", "margin_out", "sub_account_transfer", "transfer_in", "transfer_out"}:
            name = "Transfer In" if qty > 0 else "Transfer Out"
        elif kind == "dividend":
            name = "Dividend"
        else:
            continue
        flow = equity_movement_row(meta, symbol=coin, record_id=row["id"], time_ms=norm_ms(row.get("time")),
                                   kind=name, qty=qty, channel="spot_account_book")
        if flow:
            result.append(flow)
    return result


async def archive_stock_history(scope, client, live, previous, now_s, full):
    warnings = []
    fills = [*stock_fills(previous), *stock_fills(live)]
    last = scope.get_kv("stock_token_history_sec", 0)
    if "trades" in (live.get("spot_stock_bundle") or {}) and hasattr(client, "fetch_stock_token_history"):
        if full and last:
            scope.set_kv("stock_token_history_sec", 0)
        since = now_s - 365 * 86400 if full or not last else min(now_s - 86400, last)
        fills.extend(await client.fetch_stock_token_history(since_sec=since, until_sec=now_s, warnings=warnings))
        scanned = not warnings
    else:
        scanned = False
    scope.upsert_records("stock_token_fills", [r for r in fills if token_pair(r) and r.get("id")],
                         key_fn=lambda r: f"{r['currency_pair']}:{r['id']}",
                         ts_fn=lambda r: norm_ms(r.get("create_time_ms") or r.get("create_time")))
    if scanned:
        scope.set_kv("stock_token_history_sec", now_s)
    return warnings
