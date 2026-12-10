from decimal import Decimal

import pytest

from opentradeledger.adapters.okx.client import normalize_okx_closed_trades
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore
from test_okx_contract_fees import INST, START, END, snapshot


def test_okx_embedded_credit_and_pending_cash_have_separate_totals():
    snap = snapshot(entry_fee="20")
    trade, = normalize_okx_closed_trades(snap["positions_history"], snap["fills"], rebate_ratio=.1,
                                          instruments=snap["instruments"])
    assert trade["settled_rebate_usd"] == 20
    assert trade["pending_rebate_usd"] == pytest.approx(5.05)
    assert trade["realized_net_pnl_usd"] == 969.5
    assert trade["net_pnl_usd"] == 974.55 and trade["rebate_status"] == "PENDING"
    assert trade["entry_leg"]["rebate_status"] == "SETTLED"
    assert trade["exit_leg"]["rebate_status"] == "PENDING"


def bb(order="exit", start=START):
    return dict(symbol="BTCUSDT", orderId=order, side="Sell", qty="1", closedSize="1", avgEntryPrice="100",
                avgExitPrice="110", openFee=".4", closeFee=".6", closedPnl="9", createdTime=start, updatedTime=start + 1000)


@pytest.mark.parametrize(("rate", "status"), [(0, "NONE"), (.3, "PENDING")])
def test_bybit_estimate_not_settled_or_realized(tmp_path, rate, status):
    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bybit", {"closed_pnl": [bb()], "observed_rebate_ratio": rate})
    adapter = build_default_registry().get("bybit")
    bundle = adapter.build_venue_ledger(store.for_account("bybit", "bybit"), journals={}, now_s=END // 1000)
    trade, = bundle.trades
    assert trade["settled_rebate_usd"] == 0 and trade["pending_rebate_usd"] == rate
    assert trade["realized_net_pnl_usd"] == 9
    assert [trade[key]["rebate_status"] for key in ("entry_leg", "exit_leg")] == [status, status]
    assert trade["rebate_status"] == status
    assert sum(bundle.daily_pnl.values()) == Decimal(9)
    assert bundle.exchange_card["net_pnl_usd"] == 9


@pytest.mark.parametrize("linked", [False, True])
def test_bybit_overlapping_claims_use_native_order_or_stay_in_wallet(tmp_path, linked):
    store = LedgerStore(tmp_path)
    log = dict(id="refund", type="REBATE", currency="USDT", symbol="BTCUSDT", transactionTime=END + 3000, change=".32")
    if linked:
        log["orderId"] = "second"
    snap = dict(tx_logs=[log, dict(log)], closed_pnl=[bb(), bb("second", END)])
    store.upsert_plugin_snapshot("bybit", snap)
    bundle = build_default_registry().get("bybit").build_venue_ledger(store.for_account("bybit","bybit"),
                                                                        journals={}, now_s=END//1000)
    later, earlier = bundle.trades
    assert earlier["settled_rebate_usd"] == 0
    assert later["settled_rebate_usd"] == (.32 if linked else 0)
    assert later["entry_leg"]["rebate_status"] == "NONE"
    assert later["exit_leg"]["settled_rebate_usd"] == (.32 if linked else 0)
    assert sum(bundle.daily_pnl.values()) == Decimal("18.32")


def test_okx_time_only_bill_is_unassigned_when_both_positions_are_eligible():
    snap = snapshot()
    p, = snap["positions_history"]
    later = {**p, "posId":"later", "cTime": END + 1000, "uTime": END + 2000}
    bill = dict(instId=INST, billId="refund", subType="rebate", balChg="2", ccy="USDT", ts=END + 2500)
    trades = normalize_okx_closed_trades([p,later],snap["fills"],bills=[bill],instruments=snap["instruments"])
    assert [t["settled_rebate_usd"] for t in trades] == [0,0]


@pytest.mark.parametrize("linked", [False, True])
def test_bybit_public_receipt_has_one_home_when_windows_overlap(tmp_path, linked):
    from opentradeledger.core.rebate_evidence import annotate_rebate_recipients
    store = LedgerStore(tmp_path)
    scoped = store.for_account("bybit__demo", "bybit")
    log = dict(id="cash", type="REBATE", symbol="BTCUSDT", currency="USDT", change=".375", transactionTime=END + 3000)
    if linked:
        log["orderId"] = "second"
    scoped.venue_scope("bybit").set_kv("snapshot", dict(closed_pnl=[bb(), bb("second", END)], tx_logs=[log, dict(log)]))
    bundle = build_default_registry().get("bybit").build_venue_ledger(scoped, journals={}, now_s=END // 1000)
    annotate_rebate_recipients("bybit", "bybit__demo", "Test", bundle, scoped)
    matched = [r for t in bundle.trades for r in t.get("rebate_attributions", [])]
    unknown = bundle.fee_context.get("unassigned_rebate_receipts", [])
    receipt, = matched + unknown
    assert len(matched) == int(linked)
    assert receipt["recipient_account_id"] == "bybit__demo"
    assert Decimal(receipt["amount"]) == Decimal(".375") and receipt["time_ms"] == END + 3000
    if linked:
        assert receipt["order_id"] == "second" and receipt["leg"] == "exit"


def test_okx_conflicting_trading_bill_is_neither_realized_nor_doubled(tmp_path):
    store = LedgerStore(tmp_path)
    snap = snapshot()
    bill = dict(instId=INST, billId="disputed", subType="commission_rebate", ts=END + 1, ccy="USDT", balChg=".3")
    snap["bills"] = [bill, {**bill, "balChg": ".4"}]
    store.upsert_plugin_snapshot("okx", snap)
    bundle = build_default_registry().get("okx").build_venue_ledger(store.for_account("okx", "okx"),
                                                                    journals={}, now_s=END // 1000)
    trade, = bundle.trades
    assert trade["settled_rebate_usd"] == 0
    assert sum(bundle.daily_pnl.values()) == Decimal("929.5")
