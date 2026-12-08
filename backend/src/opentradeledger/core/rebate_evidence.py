"""Keep each account's provable rebate receipts separate from modeled trade amounts."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import norm_ms, normalize_contract_symbol


@dataclass(frozen=True)
class _Cash:
    receipt_id: str
    time_ms: int
    currency: str
    amount: Decimal
    # An original execution identifier is distinct from a bill/transfer ID.
    symbol: str = ""
    order_id: str = ""
    fill_time_ms: int = 0
    fill_fee: bool = False


def _cash(row, receipt_id, timestamp, currency, value, *, symbol="", order_id="", fill_time_ms=0, fill_fee=False):
    amount = reported_amount(row.get(value))
    if amount is not None and fill_fee:
        amount = -amount
    when = reported_amount(timestamp)
    if not receipt_id or not when or when <= 0 or not currency or amount is None or amount <= 0:
        return None
    when_ms = norm_ms(when)
    if when_ms >= 253402214400000:  # The newest day representable in every dashboard time zone.
        return None
    return _Cash(str(receipt_id), when_ms, str(currency).upper(), amount,
                 str(symbol), str(order_id or ""), fill_time_ms, fill_fee)


def _snapshot_rows(snapshot, stream):
    rows = snapshot.get(stream) if isinstance(snapshot, dict) else None
    if isinstance(rows, list):
        yield from (row for row in rows if isinstance(row, dict))


def _bitget(scope):
    for row in scope.load_records("bills"):
        # The tax export can mirror a funding bill without providing its ID.
        if row.get("_source") != "v3_funding_fin" or str(row.get("type")).lower() != "rebate_rewards":
            continue
        yield _cash(row, row.get("id"), row.get("ts"), row.get("coin"), "amount")


def _okx(snap):
    embedded = {str(f["billId"]) for f in _snapshot_rows(snap, "fills") if f.get("billId")
                and (reported_amount(f.get("fee")) or 0) > 0}
    for row in _snapshot_rows(snap, "asset_bills"):
        if str(row.get("type")) in {"68", "173", "299", "300"}:
            yield _cash(row, row.get("billId"), row.get("ts"), row.get("ccy"), "balChg")
    for row in _snapshot_rows(snap, "bills"):
        if str(row.get("billId")) in embedded:
            continue
        # Trading-account subtype 173 is funding, while funding-account type 173 is an affiliate rebate.
        if str(row.get("subType") or "").lower() not in {"commission_rebate", "fee_rebate", "rebate"}:
            continue
        inst = str(row.get("instId") or "").removesuffix("-SWAP").replace("-", "_")
        yield _cash(row, row.get("billId"), row.get("ts"), row.get("ccy"), "balChg",
                    symbol=inst, order_id=row.get("ordId"))


def _bybit(snap):
    fills = {(e.get("symbol"), str(e["execId"]), str(e.get("orderId") or "")): e.get("execTime")
             for e in _snapshot_rows(snap, "executions") if e.get("execId")}
    for row in _snapshot_rows(snap, "tx_logs"):
        if row.get("type") == "TRADE" and (reported_amount(row.get("fee")) or 0) < 0:
            timestamp = fills.get((row.get("symbol"), str(row.get("tradeId") or ""), str(row.get("orderId") or "")))
            yield _cash(row, row.get("id"), row.get("transactionTime"), row.get("currency"), "fee",
                        symbol=normalize_contract_symbol(row.get("symbol") or ""), order_id=row.get("orderId"),
                        fill_time_ms=norm_ms(timestamp), fill_fee=True)
        elif row.get("type") in {"REBATE", "FEE_REFUND", "FEE_REBATE"}:
            yield _cash(row, row.get("id"), row.get("transactionTime"), row.get("currency"),
                        "change" if row.get("change") not in (None, "") else "cashFlow",
                        symbol=normalize_contract_symbol(row.get("symbol") or ""), order_id=row.get("orderId"))


def _htx(snap):
    for row in _snapshot_rows(snap, "financials"):
        if str(row.get("type")) == "29":
            currency = row.get("asset") or row.get("currency")
            # Financial IDs can repeat across different margin accounts.
            account = str(row.get("margin_account") or row.get("contract_code") or "")
            rid = f"{account}/{row['id']}" if row.get("id") is not None else None
            yield _cash(row, rid, row.get("ts"), currency, "amount")


def _kucoin(snap):
    for row in _snapshot_rows(snap, "tx_history"):
        if str(row.get("type")).upper() == "REBATE" and str(row.get("status")).upper() == "COMPLETED":
            rid = row.get("offset")
            yield _cash(row, str(rid) if rid is not None else None, row.get("time"), row.get("currency"), "amount")


def _bingx(snap):
    for row in _snapshot_rows(snap, "income"):
        if row.get("incomeType") in {"COMMISSION_REBATE", "FEE_REBATE", "REBATE"}:
            yield _cash(row, row.get("tranId"), row.get("time"), row.get("asset"), "income")


_RECORD_READERS = {"bitget": _bitget}
_SNAPSHOT_READERS = {"okx": _okx, "bybit": _bybit, "htx": _htx, "kucoin": _kucoin, "bingx": _bingx}
# Some venues keep the signed credit in fee expense. Their separate rebate total
# can independently contain a modeled kickback.
_CREDITS_IN_REBATE_TOTAL = {"bingx", "htx", "hyperliquid", "okx"}
_SIGNED_EVENTS = _CREDITS_IN_REBATE_TOTAL | {"bybit", "kucoin", "bitget", "easicoin", "mexc"}


def _cash_receipts(venue, scope):
    if venue in _RECORD_READERS:
        source = _RECORD_READERS[venue](scope)
    elif venue in _SNAPSHOT_READERS:
        source = _SNAPSHOT_READERS[venue](scope.get_kv("snapshot") or {})
    else:
        return []
    grouped = defaultdict(set)
    for row in source:
        if row:
            grouped[row.receipt_id].add(row)
    # Repeated copies collapse. Conflicting versions of one bill cannot prove an amount.
    return [next(iter(group)) for group in grouped.values() if len(group) == 1]


def _wire(amount, currency, basis, owner=None):
    entry = {"amount": format(amount, "f"), "currency": currency, "source_basis": basis}
    if owner:
        entry.update(recipient_account_id=owner[0], recipient_label=owner[1])
    return entry


def annotate_rebate_recipients(venue_id, account_id, label, bundle, scoped_store):
    """Annotate rebuilt trades in the same account partition as their signed history."""
    if venue_id == "gate" or bundle.fee_context.get("_native_rebate_evidence") or bundle.fee_context.get("_rebates_annotated"):
        return
    owner = (account_id, label)
    scope = scoped_store.venue_scope(venue_id)
    if scope.venue_id != account_id:
        raise ValueError("Rebate evidence requires the recipient's account partition")

    order_trades = defaultdict(set)
    events_by_order = defaultdict(set)
    for i, trade in enumerate(bundle.trades):
        for event in trade.get("position_events") or []:
            oid = str(event.get("order_id") or "")
            if oid:
                key = (trade.get("symbol"), oid)
                order_trades[key].add(i)
                events_by_order[key].add(event.get("time_ms"))

    evidence = defaultdict(list)
    # A private TRADE bill and its execution are two views of the same fee.
    billed_fills = defaultdict(list)
    covered = defaultdict(Decimal)
    for bill in _cash_receipts(venue_id, scope):
        key = (bill.symbol, bill.order_id)
        trades = order_trades.get(key, set())
        # Native valuation is required before combining a payment with a USD trade estimate.
        if len(trades) == 1 and (bill.fill_fee or bill.currency in {"USD", "USDC", "USDT"}) and (
            not bill.fill_time_ms or bill.fill_time_ms in events_by_order[key]
        ):
            i = next(iter(trades))
            evidence[i].append(_wire(bill.amount, bill.currency, "receipt", owner))
            if bill.fill_fee:
                billed_fills[i, bill.order_id].append(bill.fill_time_ms)
            else:
                covered[i] += bill.amount
        else:
            entry = _wire(bill.amount, bill.currency, "unknown", owner)
            entry["time_ms"] = bill.time_ms
            bundle.fee_context.setdefault("unassigned_rebate_receipts", []).append(entry)

    for i, trade in enumerate(bundle.trades):
        if venue_id in _SIGNED_EVENTS:
            for event in trade.get("position_events") or []:
                oid = str(event.get("order_id") or "")
                cost = reported_amount(event.get("fee_usd"))
                if not oid or cost is None or cost >= 0 or order_trades[(trade.get("symbol"), oid)] != {i}:
                    continue
                matched_times = billed_fills.get((i, oid), [])
                if event.get("time_ms") in matched_times:
                    matched_times.remove(event["time_ms"])
                    continue
                if 0 in matched_times:
                    # An order-level fee lacks its execution ID. That order's fills
                    # cannot safely be added on top of the native wallet amount.
                    continue
                if event.get("action") in {"OPEN", "ADD"} and trade["position_events"][-1].get("remaining_qty") != 0:
                    continue
                # The lifecycle records signed, priced fill fees in USD. This credit is already in its PnL.
                evidence[i].append({**_wire(-cost, "USD", "receipt", owner), "valuation": "usd_equivalent"})
                if venue_id in _CREDITS_IN_REBATE_TOTAL:
                    covered[i] -= cost
        total = reported_amount(trade.get("total_rebate_usd")) or Decimal(0)
        if total > covered[i]:
            evidence[i].append(_wire(total - covered[i], "USD", "unknown"))
        if evidence[i]:
            trade["rebate_attributions"] = evidence[i]
    bundle.fee_context["_rebates_annotated"] = True
