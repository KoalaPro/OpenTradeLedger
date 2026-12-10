from decimal import Decimal

import pytest

from opentradeledger.adapters.base import VenueLedgerBundle
from opentradeledger.core.store import LedgerStore


def annotate(venue, scope, trades):
    from opentradeledger.core import rebate_evidence
    bundle = VenueLedgerBundle(venue, {}, trades, [], [], [])
    rebate_evidence.annotate_rebate_recipients(venue, scope.account_id, "Child", bundle, scope)
    return bundle


@pytest.mark.parametrize("venue", "binance bybit bitget okx mexc kucoin htx bingx hyperliquid easicoin".split())
def test_unproven_rebate_is_unknown_even_when_legacy_calculation_says_settled(tmp_path, venue):
    scoped = LedgerStore(tmp_path).for_account(venue, venue)
    trade = {"trade_id": "round-trip", "total_rebate_usd": 1.75, "rebate_status": "SETTLED"}
    annotate(venue, scoped, [trade])
    assert trade["rebate_attributions"] == [{"source_basis": "unknown", "amount": "1.75", "currency": "USD"}]


def test_okx_funding_wallet_settlement_cannot_be_assigned_by_time_or_counted_twice(tmp_path):
    scope = LedgerStore(tmp_path).for_account("okx", "okx")
    when = 1732280000000
    bill = {"billId": "1", "type": "68", "ccy": "USDT", "ts": when, "balChg": "1.888"}
    scope.venue_scope("okx").set_kv("snapshot", {"asset_bills": [bill, bill, {**bill, "billId": "2", "type": "83"}]})
    trade = {"trade_id": "t", "total_rebate_usd": 2, "close_time_ms": when, "symbol": "BTC_USDT"}
    bundle = annotate("okx", scope, [trade])
    assert trade["rebate_attributions"] == [{"source_basis": "unknown", "amount": "2", "currency": "USD"}]
    receipt, = bundle.fee_context["unassigned_rebate_receipts"]
    assert (receipt["recipient_account_id"], receipt["currency"], Decimal(receipt["amount"])) == ("okx", "USDT", Decimal("1.888"))


def test_fill_fee_credit_and_ratio_have_separate_evidence(tmp_path):
    scope = LedgerStore(tmp_path).for_account("bingx", "bingx")
    trade = {"trade_id": "t", "symbol": "BTC_USDT", "total_rebate_usd": "0.08", "position_events": [
        {"action": "CLOSE", "time_ms": 1732280000000, "order_id": "42", "qty": 2, "remaining_qty": 0, "fee_usd": -0.03}]}
    annotate("bingx", scope, [trade])
    assert [(r.get("recipient_account_id"), r["source_basis"], Decimal(r["amount"])) for r in trade["rebate_attributions"]] == [
        ("bingx", "receipt", Decimal("0.03")), (None, "unknown", Decimal("0.05"))]


def test_gate_explicit_recipient_survives_other_venue_annotation(tmp_path):
    trade = {"trade_id": "gate-1", "total_rebate_usd": 1, "rebate_attributions": [
        {"recipient_account_id": "gate", "currency": "USDT", "amount": "1", "source_basis": "matched"}]}
    scope = LedgerStore(tmp_path).for_account("gate__child", "gate")
    annotate("gate", scope, [trade])
    assert trade["rebate_attributions"] == [{"recipient_account_id": "gate", "currency": "USDT", "amount": "1", "source_basis": "matched"}]


@pytest.mark.parametrize("venue", ["easicoin", "mexc", "kucoin", "bybit", "bitget"])
def test_negative_execution_fee_is_already_in_expense_and_does_not_verify_a_separate_estimate(tmp_path, venue):
    scope = LedgerStore(tmp_path).for_account(venue, venue)
    trade = {"trade_id": "t", "symbol": "BTC_USDT", "total_rebate_usd": "0.11", "position_events": [
        {"action": "CLOSE", "time_ms": 1732280000000, "order_id": "42", "qty": 2, "remaining_qty": 0, "fee_usd": -0.03}]}
    annotate(venue, scope, [trade])
    receipt, unknown = trade["rebate_attributions"]
    assert (receipt["recipient_account_id"], receipt["amount"], receipt["valuation"]) == (venue, "0.03", "usd_equivalent")
    assert unknown == {"source_basis": "unknown", "amount": "0.11", "currency": "USD"}


def test_bybit_fee_on_private_trade_bill_with_no_retained_fill_is_unassigned(tmp_path):
    scope = LedgerStore(tmp_path).for_account("bybit", "bybit")
    row = {"id": "100", "type": "TRADE", "currency": "BTC", "fee": "-0.0000111200",
           "cashFlow": "2.5", "orderId": "51", "tradeId": "71", "transactionTime": 1732280000000}
    scope.venue_scope("bybit").set_kv("snapshot", {"tx_logs": [row, row, {**row, "type": "SETTLEMENT", "id": "101"}]})
    bundle = annotate("bybit", scope, [])
    receipt, = bundle.fee_context["unassigned_rebate_receipts"]
    assert (receipt["amount"], receipt["currency"]) == ("0.0000111200", "BTC")
    assert "receipt_id" not in receipt
    from opentradeledger.core.rebate_evidence import annotate_rebate_recipients
    annotate_rebate_recipients("bybit", "bybit", "Child", bundle, scope)
    assert bundle.fee_context["unassigned_rebate_receipts"] == [receipt]


def test_private_log_and_same_negative_execution_are_one_credit(tmp_path):
    scope = LedgerStore(tmp_path).for_account("bybit", "bybit")
    when = 1732280000000
    row = {"id": "100", "type": "TRADE", "currency": "USDT", "symbol": "BTCUSDT", "fee": "-0.13",
           "orderId": "51", "tradeId": "71", "transactionTime": when}
    scope.venue_scope("bybit").set_kv("snapshot", {"tx_logs": [row], "executions": [
        {"execId": "71", "orderId": "51", "execTime": when, "symbol": "BTCUSDT"}]})
    trade = {"symbol": "BTC_USDT", "trade_id": "t", "total_rebate_usd": "0.20", "position_events": [
        {"action": "CLOSE", "time_ms": when, "order_id": "51", "qty": 1, "remaining_qty": 0, "fee_usd": -0.13}]}
    bundle = annotate("bybit", scope, [trade])
    receipt, unknown = trade["rebate_attributions"]
    assert (receipt["amount"], receipt["currency"], receipt.get("recipient_account_id")) == ("0.13", "USDT", "bybit")
    assert unknown["amount"] == "0.20" and not bundle.fee_context.get("unassigned_rebate_receipts")


@pytest.mark.parametrize("venue,stream,valid,excluded", [
    ("htx", "financials", {"type": 29, "id": "2", "asset": "USDT", "amount": "0.25", "ts": 1732280000000},
     {"type": 30}),
    ("kucoin", "tx_history", {"type": "Rebate", "status": "Completed", "offset": 1, "currency": "USDT",
                               "amount": "0.25", "time": 1732280000000}, {"status": "Pending", "offset": 2}),
    ("bingx", "income", {"incomeType": "COMMISSION_REBATE", "tranId": "1", "asset": "USDT", "income": "0.25",
                         "time": 1732280000000}, {"incomeType": "FUNDING_FEE", "tranId": "2"}),
    ("bitget", "bills", {"type": "rebate_rewards", "_source": "v3_funding_fin", "id": "1", "coin": "USDT",
                         "amount": "0.25", "ts": 1732280000000}, {"_source": "v2_spot_tax", "id": "2"}),
])
def test_private_cash_is_visible_without_assigning_it_to_a_trade(venue, stream, valid, excluded, tmp_path):
    scope = LedgerStore(tmp_path).for_account(venue + "__child", venue)
    rows = [valid, valid.copy(), {**valid, **excluded}]
    if venue == "bitget":
        scope.venue_scope(venue).upsert_records(stream, rows, key_fn=lambda r, i: str(i), ts_fn=lambda r: r["ts"])
    else:
        scope.venue_scope(venue).set_kv("snapshot", {stream: rows})
    trade = {"trade_id": "modeled", "total_rebate_usd": "0.25", "rebate_status": "SETTLED"}
    bundle = annotate(venue, scope, [trade])
    assert trade["rebate_attributions"] == [{"source_basis": "unknown", "amount": "0.25", "currency": "USD"}]
    assert bundle.fee_context["unassigned_rebate_receipts"] == [
        {"recipient_account_id": venue + "__child", "recipient_label": "Child", "source_basis": "unknown",
         "time_ms": 1732280000000, "amount": "0.25", "currency": "USDT",
         **({"source_id": valid["id"], "source_type": "rebate_rewards"} if venue == "bitget" else {})}]


def test_hyperliquid_negative_fee_from_account_fills_verified_without_a_cash_rebate_bill(tmp_path):
    from opentradeledger.adapters.hyperliquid.client import normalize_hyperliquid_closed_trades

    scope = LedgerStore(tmp_path).for_account("hyperliquid", "hyperliquid")
    base = {"coin": "ETH", "sz": "1", "feeToken": "USDC"}
    trades = normalize_hyperliquid_closed_trades([
        {**base, "tid": 1, "oid": 1, "time": 1732280000000, "px": "3000", "dir": "Open Long", "side": "B",
         "closedPnl": "0", "fee": "-0.0123456", "crossed": False},
        {**base, "tid": 2, "oid": 2, "time": 1732280001000, "px": "3004", "dir": "Close Long", "side": "A",
         "closedPnl": "4", "fee": "0.04", "crossed": True},
    ], [])
    bundle = annotate("hyperliquid", scope, trades)
    receipt, = bundle.trades[0]["rebate_attributions"]
    assert receipt == {"source_basis": "receipt", "amount": "0.0123456", "currency": "USD", "valuation": "usd_equivalent",
                       "recipient_account_id": "hyperliquid", "recipient_label": "Child"}


def test_legacy_invalid_bill_does_not_hide_other_wallet_receipts(tmp_path):
    scope = LedgerStore(tmp_path).for_account("okx", "okx")
    valid = {"billId": "1", "type": "173", "ccy": "USDT", "ts": 1732280000000, "balChg": "1.12"}
    scope.venue_scope("okx").set_kv("snapshot", {"fills": [None], "asset_bills": [None, valid]})
    receipt, = annotate("okx", scope, []).fee_context["unassigned_rebate_receipts"]
    assert receipt["amount"] == "1.12"


def test_bitget_funding_and_tax_history_share_one_receipt_per_native_id(tmp_path):
    scope = LedgerStore(tmp_path).for_account("bitget")
    base = {"id": "1", "ts": 1732280000000, "coin": "USDT"}
    tax = {**base, "_source": "v2_spot_tax", "spotTaxType": "Rebate rewards", "amount": "0.1234567891"}
    funding = {**base, "_source": "v3_funding_fin", "type": "rebate_rewards", "amount": "0.12345678"}
    rows = [funding, tax, tax, {**tax, "id": "2"}, {**tax, "id": "3", "coin": "BGB"},
            {**tax, "id": "4"}, {**funding, "id": "4", "amount": "9.00"},
            {**tax, "id": "5"}, {**funding, "id": "5", "ts": base["ts"] + 60000},
            {**tax, "id": ""}, {**tax, "id": "x", "spotTaxType": "Deposit"}]
    scope.venue_scope("bitget").upsert_records("bills", rows, key_fn=lambda r, i: str(i), ts_fn=lambda r: r["ts"])
    receipts = annotate("bitget", scope, []).fee_context["unassigned_rebate_receipts"]
    assert sorted((r["currency"], r["amount"]) for r in receipts) == [
        ("BGB", "0.1234567891"), ("USDT", "0.1234567891"), ("USDT", "0.1234567891")]


def test_fee_offset_is_not_a_separate_cash_receipt(tmp_path):
    scoped = LedgerStore(tmp_path).for_account("mexc")
    trade = {"trade_id": "discount", "rebate_basis": "fee_offset", "total_rebate_usd": 0.42}
    annotate("mexc", scoped, [trade])
    assert not trade.get("rebate_attributions")
