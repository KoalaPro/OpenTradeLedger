from decimal import Decimal

import pytest

from opentradeledger.adapters.base import VenueLedgerBundle
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.rebate_audit import audit_rebates

REGISTRY = build_default_registry()


def entry(venue, trades, cash, account=None, **context):
    bundle = VenueLedgerBundle(account or venue, {}, trades, [], [], [])
    bundle.fee_context.update(_rebate_cash=cash, **context)
    return REGISTRY.get(venue), bundle


@pytest.mark.parametrize("venue", ["gate", "binance", "okx", "bybit"])
def test_receiving_wallet_conserves_partial_fills_and_open_cash_before_filters(venue):
    def trade(amount):
        return dict(rebate_attributions=[dict(recipient_account_id=venue, source_basis="receipt",
                                               amount=amount, currency="USDT")])
    wallet = entry(venue, [], {"USDT": "1", "BNB": ".00000001"},
                   unassigned_rebate_receipts=[dict(currency="USDT", amount=".3"),
                                               dict(currency="BNB", amount=".00000001")])
    trades = [trade(".25"), trade(".45")]
    if venue == "gate":
        wallet[1].fee_context["_linked_cash"] = {"USDT": Decimal(".7")}
        trades.pop()
    trader = entry(venue, trades, {}, account=venue + "__other")
    full = audit_rebates([wallet, trader], venue)
    assert full == audit_rebates([trader, wallet], "all")[1:]
    bnb, usdt = full[0]["amounts"]
    assert bnb["unassigned"] == "0.00000001" and usdt["unassigned"] == "0.3"
    assert usdt["outside_closed"] == ("0.45" if venue == "gate" else "0")
    assert not usdt["review"]
    assert sum(Decimal(usdt[k]) for k in ("linked", "outside_closed", "allocated", "unassigned")) == 1


@pytest.mark.parametrize("venue", ["bitget", "easicoin", "kucoin", "htx", "bingx"])
def test_pool_receipts_do_not_reappear_as_available_cash(venue):
    asset = "USD" if venue == "bitget" else "USDT"
    trade = dict(account_allocated_rebate_usd=.475, total_rebate_usd=.575,
                 rebate_attributions=[dict(source_basis="receipt", valuation="usd_equivalent", currency="USD",
                                            amount=".1", recipient_account_id=venue)])
    ledger = entry(venue, [trade], {asset: ".5"}, unassigned_rebate_receipts=[dict(amount=".5", currency=asset)])
    amount, = audit_rebates([ledger], "all")[0]["amounts"]
    assert amount["allocated"] == "0.475" and amount["linked"] == "0"
    assert amount["unassigned"] == "0.025" and not amount["review"]
    trade["account_allocated_rebate_usd"] = .51
    amount, = audit_rebates([ledger], "all")[0]["amounts"]
    assert amount["excess"] == "0.01" and amount["review"]


@pytest.mark.parametrize("venue", ["mexc", "hyperliquid", "bybit", "binance"])
def test_fee_credits_offsets_and_estimates_never_create_wallet_payments(venue):
    trades = [dict(rebate_basis="fee_offset", total_rebate_usd=1),
              dict(pending_rebate_usd=1, rebate_attributions=[dict(source_basis="unknown", amount="1")]),
              dict(rebate_attributions=[dict(source_basis="receipt", amount=".1", currency="USDT",
                                              recipient_account_id=venue, fill_fee=True)])]
    row, = audit_rebates([entry(venue, trades, {})], "all")
    assert row["amounts"] == [] and row["review_count"] == 0


def test_imbalanced_rates_only_warn_and_never_create_a_second_credit():
    trade = dict(entry_leg=dict(role="TAKER", gross_fee_usd=1, rebate_usd=.008),
                 exit_leg=dict(role="TAKER", gross_fee_usd=1, rebate_usd=.72),
                 rebate_attributions=[dict(source_basis="matched", recipient_account_id="gate",
                                            amount=".728", currency="USDT")])
    ledger = entry("gate", [trade], {"USDT": ".728"})
    first = audit_rebates([ledger], "all")
    assert audit_rebates([ledger], "all") == first
    assert trade["rebate_review"] == "leg_gap" and first[0]["review_count"] == 1
    assert first[0]["amounts"][0]["linked"] == "0.728"
    assert trade["entry_leg"]["rebate_usd"] == .008
