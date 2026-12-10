import pytest
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore
from test_native_position_costs import BASE, add_position


def add_partner_rebate(scope, receipt_id, amount, delay, source_uid):
    row = {"id": receipt_id, "commission_amount": amount, "commission_asset": "USDT",
           "commission_time": BASE // 1000 + delay, "source": "FUTURES"}
    if source_uid is not None:
        row["user_id"] = source_uid
    scope.upsert_records("partner_rebates", [row], key_fn=lambda item: item["id"],
                         ts_fn=lambda item: item["commission_time"])


def ledger(scoped_store):
    return build_default_registry().get("gate").build_venue_ledger(
        scoped_store, journals={}, now_s=BASE // 1000 + 86_400,
    )


def test_partner_commissions_from_other_uid_do_not_fund_this_trade_or_copy_pool(tmp_path):
    store = LedgerStore(tmp_path)
    for account, uid, expected in [("gate", "22401", 0), ("gate__second", "22402", 0.04)]:
        scoped = store.for_account(account, "gate")
        scope = scoped.venue_scope("gate")
        scope.set_kv("account_uid", uid)
        add_position(scoped, "gate", [(0, 1, 100, "open", None), (1000, -1, 110, "close", 10)])
        add_partner_rebate(scope, "matched", ".04", 70, 22402)
        if account == "gate":
            # This larger commission cannot match a fill even by amount.
            add_partner_rebate(scope, "unmatched", "2", 80, 22402)
            scope.upsert_records("spot_account_book", [{
                "id": "copy", "type": "fct_out", "change": "-5", "currency": "USDT", "time": BASE // 1000,
            }], key_fn=lambda item: item["id"], ts_fn=lambda item: item["time"])
        bundle = ledger(scoped)
        trade, = bundle.trades
        assert trade["settled_rebate_usd"] == expected
        assert bundle.copy_trading.rebates == []
        assert scope.count_records("partner_rebates") == (2 if account == "gate" else 1)


@pytest.mark.parametrize(("live", "source_uid", "expected"), [
    ({"account_detail": {"user_id": 22401}}, 22402, 0),
    ({"unified": {"user_id": 22401}}, 22402, 0),
    ({"futures_account": {"user": 22401}}, 22402, 0),
    ({"account_detail": {"user_id": 22401}}, None, .04),
    ({}, 22402, .04),
])
def test_historical_gate_rebates_use_available_account_identity(tmp_path, live, source_uid, expected):
    scoped = LedgerStore(tmp_path).for_account("gate__old", "gate")
    scope = scoped.venue_scope("gate")
    scope.set_kv("live_bundle", live)
    add_position(scoped, "gate", [(0, 1, 100, "open", None), (1000, -1, 110, "close", 10)])
    add_partner_rebate(scope, "one", ".04", 70, source_uid)
    trade, = ledger(scoped).trades
    assert trade["settled_rebate_usd"] == expected


def test_unmatched_gate_trade_does_not_report_a_settled_rebate(tmp_path):
    scoped = LedgerStore(tmp_path).for_account("gate")
    add_position(scoped, "gate", [(0, 1, 100, "open", None), (1000, -1, 110, "close", 10)])
    trade, = ledger(scoped).trades
    assert trade["rebate_status"] == "NONE"
    assert trade["entry_leg"]["rebate_status"] == trade["exit_leg"]["rebate_status"] == "NONE"
    assert [e.get("rebate_status") for e in trade["position_events"]] == ["NONE", "NONE"]
