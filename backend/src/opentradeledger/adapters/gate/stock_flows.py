"""Gate stock-token fills for the cash ledger, independent of current inventory."""
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
import json
from typing import Any

from opentradeledger.adapters.stock_channels import classify_spot_stock_token
from opentradeledger.adapters.gate.stock_markets import deal_key, deal_metadata, quote_and_rate, receipt_unit, stock_market
from opentradeledger.adapters.gate.cashflows import book_status_ok, external_flow_kind
from opentradeledger.adapters.stock_flows import equity_fill_row, equity_movement_row
from opentradeledger.core.venue_primitives import dec, f2, fmt_bj, norm_ms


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


def _verified_non_futures_rebates(
    spot_account_book: Sequence[Mapping[str, Any]],
    partner_rebates: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Corroborate Gate SPOT and STOCKS wallet pu_rebate credits once against partner_rebates."""
    raw_rows = [
        r for r in spot_account_book
        if r.get("type") == "pu_rebate"
        and str(r.get("currency") or "").strip().upper() == "USDT"
        and dec(r.get("change")) > 0
        and norm_ms(r.get("time"))
        and book_status_ok(r)
    ]
    postings: dict[Any, dict[tuple[int, str, Decimal], Mapping[str, Any]]] = defaultdict(dict)
    for index, row in enumerate(raw_rows):
        key: Any = str(row.get("id") or "").strip() or index
        identity = (norm_ms(row["time"]), "USDT", dec(row["change"]))
        postings[key].setdefault(identity, row)
    rows = [next(iter(group.values())) for group in postings.values() if len(group) == 1]

    by_amount: dict[Decimal, list[tuple[int, int, str]]] = defaultdict(list)
    for i, r in enumerate(partner_rebates):
        if str(r.get("commission_asset") or "").strip().upper() != "USDT":
            continue
        ct = norm_ms(r.get("commission_time"))
        amt = dec(r.get("commission_amount"))
        src = str(r.get("source") or "").strip().upper()
        if ct > 0 and amt > 0 and src:
            by_amount[amt].append((i, ct, src))

    candidates: list[tuple[int, ...]] = []
    for row in rows:
        when = norm_ms(row["time"])
        amt = dec(row["change"])
        candidates.append(tuple(i for i, ct, _ in by_amount[amt] if abs(when - ct) <= 10_000))
    uses = Counter(i for group in candidates for i in group)
    wallets: dict[tuple[int, ...], list[int]] = defaultdict(list)
    for idx, group in enumerate(candidates):
        wallets[group].append(idx)

    confirmed: dict[tuple[int, ...], Mapping[str, Any]] = {}
    for group, indices in wallets.items():
        if not group or len(group) != len(indices) or any(uses[i] != len(group) for i in group):
            continue
        if len(group) > 1:
            reports = [partner_rebates[i] for i in group]
            terms = {(str(r.get("source") or "").upper(), norm_ms(r.get("commission_time"))) for r in reports}
            wallet_ids = {str(rows[i].get("id") or "") for i in indices}
            if len(wallet_ids) != len(indices) or "" in wallet_ids or len(terms) != 1:
                continue
        confirmed[group] = partner_rebates[group[0]]

    spot_receipts: list[dict[str, Any]] = []
    stock_receipts: list[dict[str, Any]] = []
    for row, group in zip(rows, candidates, strict=True):
        rec = confirmed.get(group)
        if not rec:
            continue
        src = str(rec.get("source") or "").strip().upper()
        item = {
            "wallet_id": str(row.get("id") or "").strip(),
            "time_ms": norm_ms(row["time"]),
            "commission_time_ms": norm_ms(rec.get("commission_time")),
            "amount_usd": dec(row["change"]),
            "source": src,
        }
        if src == "SPOT":
            spot_receipts.append(item)
        elif src in {"STOCK", "STOCKS", "TRADFI", "XSTOCKS"}:
            stock_receipts.append(item)
    spot_receipts.sort(key=lambda r: (r["commission_time_ms"], r["time_ms"], r["wallet_id"]))
    stock_receipts.sort(key=lambda r: (r["commission_time_ms"], r["time_ms"], r["wallet_id"]))
    return spot_receipts, stock_receipts


def _fill_fee_usd(row: Mapping[str, Any], base: str, quote: str) -> Decimal:
    if dec(row.get("gt_fee")) > 0 or dec(row.get("point_fee")) > 0:
        return Decimal("0")
    fee = abs(dec(row.get("fee")))
    if fee <= 0:
        return Decimal("0")
    fee_ccy = str(row.get("fee_currency") or "").strip().upper()
    if fee_ccy in {"USDT", "USD", "USDC"}:
        return fee
    if fee_ccy == base and quote in {"USDT", "USD", "USDC"}:
        return fee * dec(row.get("price"))
    return Decimal("0")


def reconcile_gate_stock_rebates(
    *,
    token_fills: Iterable[Mapping[str, Any]],
    stock_deals: Sequence[Mapping[str, Any]],
    stock_orders: Sequence[Mapping[str, Any]],
    spot_account_book: Sequence[Mapping[str, Any]],
    partner_rebates: Sequence[Mapping[str, Any]],
    now_s: float,
) -> dict[str, Any]:
    """Match corroborated Gate SPOT/STOCKS wallet rebates to stock-token and stock fills."""
    spot_receipts, stock_receipts = _verified_non_futures_rebates(spot_account_book, partner_rebates)

    # Deduplicate token fills by flow_id
    unique_fills: dict[str, dict[str, Any]] = {}
    for row in token_fills:
        pair = token_pair(row)
        if not pair or not row.get("id"):
            continue
        base, quote = pair
        ts_ms = norm_ms(row.get("create_time_ms") or row.get("create_time") or row.get("time"))
        if not ts_ms:
            continue
        flow_id = json.dumps(["spot", base, f"{quote}:{row['id']}"], ensure_ascii=False, separators=(",", ":"))
        unique_fills[flow_id] = {
            "flow_id": flow_id,
            "symbol": base,
            "time_ms": ts_ms,
            "fee_usd": _fill_fee_usd(row, base, quote),
        }

    # Detect non-stock-token spot order fees in spot_account_book so we never misattribute generic spot rebates
    non_stock_fee_times: list[int] = []
    for row in spot_account_book:
        if str(row.get("type") or "").lower() != "order_fee" or not book_status_ok(row):
            continue
        ccy = str(row.get("currency") or "").strip().upper()
        if not ccy or classify_spot_stock_token(ccy, exchange="GATE"):
            continue
        ts = norm_ms(row.get("time"))
        if ts:
            non_stock_fee_times.append(ts)

    # Group SPOT receipts into hourly settlement batches (Gate's :10 payout run can span 1-2 min)
    batches: list[list[dict[str, Any]]] = []
    for rec in spot_receipts:
        if batches and abs(rec["commission_time_ms"] - batches[-1][-1]["commission_time_ms"]) <= 180_000:
            batches[-1].append(rec)
        else:
            batches.append([rec])

    matched_flow_rebates: dict[str, dict[str, Any]] = {}
    matched_fill_ids: set[str] = set()
    matched_spot_total = Decimal("0")
    matched_spot_count = 0

    for batch in batches:
        batch_ts = batch[0]["commission_time_ms"]
        win_lo, win_hi = batch_ts - 18 * 3600 * 1000, batch_ts - 20_000
        if any(win_lo <= t <= win_hi for t in non_stock_fee_times):
            continue
        window_fills = [
            item for item in unique_fills.values()
            if item["flow_id"] not in matched_fill_ids
            and item["fee_usd"] > 0
            and win_lo <= item["time_ms"] <= win_hi
        ]
        if len(window_fills) != len(batch) or not window_fills:
            continue
        fills_sorted = sorted(window_fills, key=lambda x: (x["fee_usd"], x["time_ms"], x["flow_id"]))
        recs_sorted = sorted(batch, key=lambda x: (x["amount_usd"], x["time_ms"], x["wallet_id"]))
        ratios = [r["amount_usd"] / f["fee_usd"] for f, r in zip(fills_sorted, recs_sorted, strict=True)]
        if any(not (Decimal("0.10") <= ratio <= Decimal("0.90")) for ratio in ratios):
            continue
        ordered_ratios = sorted(ratios)
        median = ordered_ratios[len(ordered_ratios) // 2]
        if any(abs(ratio - median) > median * Decimal("0.15") for ratio in ratios):
            continue
        for f, r, ratio in zip(fills_sorted, recs_sorted, ratios, strict=True):
            matched_fill_ids.add(f["flow_id"])
            matched_spot_total += r["amount_usd"]
            matched_spot_count += 1
            matched_flow_rebates[f["flow_id"]] = {
                "rebate_usd": f2(r["amount_usd"], 6),
                "rebate_pct": f2(ratio * Decimal("100"), 1),
                "rebate_status": "SETTLED",
                "rebate_time_str": fmt_bj(r["time_ms"] / 1000, "%m-%d %H:%M"),
            }

    # Mark recent unmatched token fills within Gate's 4h settlement window as PENDING when account receives SPOT rebates
    now_ms = int(now_s * 1000)
    pending_symbols: set[str] = set()
    if spot_receipts:
        for item in unique_fills.values():
            if item["flow_id"] in matched_fill_ids or item["fee_usd"] <= 0:
                continue
            age_ms = now_ms - item["time_ms"]
            if 0 <= age_ms <= 4 * 3600 * 1000:
                matched_flow_rebates[item["flow_id"]] = {"rebate_status": "PENDING"}
                pending_symbols.add(item["symbol"])

    # Match STOCKS receipts to Gate ordinary stock deals when uniquely corroborated
    orders_by_id = {str(o.get("id") or o.get("order_id") or ""): o for o in stock_orders if o.get("id") or o.get("order_id")}
    deal_items: list[dict[str, Any]] = []
    seen_deals: set[str] = set()
    for deal in stock_deals:
        key = deal_key(deal)
        if not key or key in seen_deals:
            continue
        seen_deals.add(key)
        oid = str(deal.get("order_id") or "")
        order = orders_by_id.get(oid, {})
        symbol = str(deal.get("symbol") or order.get("symbol") or "").upper()
        meta_d = deal_metadata(deal, order)
        _, rate = quote_and_rate(meta_d)
        fee = abs(dec(deal.get("fee")))
        fee_usd = (fee * rate) if rate is not None else Decimal("0")
        ts_ms = norm_ms(deal.get("time") or deal.get("create_time")) or norm_ms(order.get("time_done"))
        if symbol and ts_ms and fee_usd > 0:
            flow_id = json.dumps(["gate_stock_deal", symbol, key], ensure_ascii=False, separators=(",", ":"))
            deal_items.append({"flow_id": flow_id, "time_ms": ts_ms, "fee_usd": fee_usd})

    stock_total = Decimal("0")
    stock_count = 0
    used_deals: set[str] = set()
    for rec in stock_receipts:
        stock_total += rec["amount_usd"]
        stock_count += 1
        win_lo, win_hi = rec["commission_time_ms"] - 24 * 3600 * 1000, rec["commission_time_ms"] - 20_000
        cands = [
            d for d in deal_items
            if d["flow_id"] not in used_deals
            and win_lo <= d["time_ms"] <= win_hi
            and Decimal("0.10") <= (rec["amount_usd"] / d["fee_usd"]) <= Decimal("0.90")
        ]
        if len(cands) == 1:
            d = cands[0]
            used_deals.add(d["flow_id"])
            ratio = rec["amount_usd"] / d["fee_usd"]
            matched_flow_rebates[d["flow_id"]] = {
                "rebate_usd": f2(rec["amount_usd"], 6),
                "rebate_pct": f2(ratio * Decimal("100"), 1),
                "rebate_status": "SETTLED",
                "rebate_time_str": fmt_bj(rec["time_ms"] / 1000, "%m-%d %H:%M"),
            }

    # Per-symbol token fee & rebate summary
    by_symbol: dict[str, dict[str, Any]] = {}
    for item in unique_fills.values():
        sym = item["symbol"]
        entry = by_symbol.setdefault(sym, {"gross": Decimal("0"), "rebate": Decimal("0"), "count": 0, "pending": False})
        entry["gross"] += item["fee_usd"]
        info = matched_flow_rebates.get(item["flow_id"])
        if info and info.get("rebate_status") == "SETTLED":
            entry["rebate"] += dec(info.get("rebate_usd"))
            entry["count"] += 1
        elif info and info.get("rebate_status") == "PENDING":
            entry["pending"] = True

    symbol_summary: dict[str, dict[str, Any]] = {}
    for sym, entry in by_symbol.items():
        status = "SETTLED" if entry["rebate"] > 0 else ("PENDING" if entry["pending"] else ("ZERO_FEE" if entry["gross"] == 0 else "NONE"))
        symbol_summary[sym] = {
            "gross_fee_usd": f2(entry["gross"], 6),
            "rebate_usd": f2(entry["rebate"], 6),
            "rebate_count": entry["count"],
            "rebate_status": status,
        }

    return {
        "total_rebates_usd": matched_spot_total + stock_total,
        "rebate_count": matched_spot_count + stock_count,
        "by_flow_id": matched_flow_rebates,
        "by_symbol": symbol_summary,
    }


def token_cash_rows(
    meta,
    fills: Iterable[Mapping[str, Any]],
    rebates_by_flow: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict]:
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
            if rebates_by_flow and flow["flow_id"] in rebates_by_flow:
                flow.update(rebates_by_flow[flow["flow_id"]])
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
