from decimal import Decimal

import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

T = 1796700000
PARENT = "gate"
CHILD = "gate__child"
UID = "101001"
CHILD_UID = "202002"


def put(scope, stream, row, ts):
    scope.upsert_records(stream, [row], key_fn=lambda item: item["id"], ts_fn=lambda item: ts)


def fill(scope, ref, ts, fee, *, close=False, role="taker"):
    put(scope, "futures_trades", dict(id=ref, order_id=ref, contract="ETH_USDT", size=-1 if close else 1,
                                      close_size=-1 if close else 0, price="100", create_time=ts,
                                      fee=fee, role=role), ts)


def receipt(scope, ref, ts, amount, *, cash=True, uid=UID):
    put(scope, "partner_rebates", dict(id=ref, source="FUTURES", commission_asset="USDT",
                                       commission_amount=amount, commission_time=ts, user_id=uid), ts)
    if cash:
        put(scope, "spot_account_book", dict(id="w" + ref, type="pu_rebate", currency="USDT",
                                          change=amount, time=(ts - 3) * 1000), ts)


def seed(tmp_path, *, cash=True, rates=True, family=True):
    store = LedgerStore(tmp_path)
    p, c = store.venue_scope(PARENT), store.venue_scope(CHILD)
    p.set_kv("account_uid", UID)
    c.set_kv("account_uid", CHILD_UID)
    if family:
        p.set_kv("gate_subaccounts", dict(discovery_status="current", discovery_asof_ms=T * 1000,
                                           role_evidence=dict(uid=UID, role="master", time_ms=T * 1000),
                                           accounts=[dict(uid=CHILD_UID, discovered=True)]))
        c.set_kv("gate_subaccounts", dict(role_evidence=dict(uid=CHILD_UID, role="subaccount", time_ms=T * 1000)))
    p.set_kv("account_role", "master")
    c.set_kv("account_role", "subaccount")
    put(p, "spot_account_book", dict(id="copy", type="fct_out", change="-20", currency="USDT",
                                     time=T - 999999), T - 999999)
    if rates:
        for i, (fee, amt) in enumerate([("1.1", ".792"), ("1.3", ".936")]):
            ts = T - (i + 1) * 86400
            fill(p, "anchor" + str(i), ts, fee)
            receipt(p, "ref" + str(i), ts + 7200, amt)
    for i, (fee, amt) in enumerate([(".00071445", ".0005144040"), (".00071265", ".0005131080")]):
        fill(c, "f" + str(i), T + i * 100, fee, close=bool(i))
        receipt(p, "r" + str(i), T + 7200 + i * 100, amt, cash=cash)
    put(c, "futures_closes", dict(id="closed", contract="ETH_USDT", side="long", first_open_time=T, time=T + 100,
                                  accum_size=1, pnl_fee="-.00142710", pnl_pnl=".0102345678",
                                  pnl=".0088074678"), T + 100)
    return store


def build(store, accounts):
    adapter = build_default_registry().get("gate")
    contexts = adapter.prepare_family_rebate_context(store, accounts)
    output = []
    for account in accounts:
        scoped = store.for_account(account, "gate")
        scoped.family_rebate_context = contexts.get(account, {})
        output.append(adapter.build_venue_ledger(scoped, journals={}, now_s=T + 86400))
    return output


def tiny_unknown(bundle):
    return [r for r in bundle.fee_context.get("unassigned_rebate_receipts", [])
            if Decimal(r["amount"]) < Decimal(".001")]


def test_parent_uid_receipts_credit_child_fills_once(tmp_path):
    store = seed(tmp_path)
    parent, child = build(store, [PARENT, CHILD])
    trade, = child.trades
    assert trade["settled_rebate_usd"] == .001027512
    assert trade["entry_leg"]["rebate_usd"] == .000514404
    assert trade["exit_leg"]["rebate_usd"] == .000513108
    assert trade["net_fee_usd"] == .000399588
    assert trade["realized_net_pnl_usd"] == trade["net_pnl_usd"] == .0098349798
    assert sum(Decimal(r["amount"]) for r in trade["rebate_attributions"]) == Decimal(".001027512")
    assert all(r["recipient_account_id"] == PARENT and r["source_basis"] == "matched"
               for r in trade["rebate_attributions"])
    assert parent.copy_trading.rebates == []
    assert tiny_unknown(parent) == []
    # The child's account-level cash includes only its own settlement. Parent wallet owns the credit.
    assert sum(child.daily_pnl.values()) == Decimal(".0088074678")
    assert sum(parent.daily_pnl.values()) == Decimal("-20") + Decimal("1.729027512")


@pytest.mark.parametrize("case", ["no_rate", "wrong_role", "no_cash", "no_family", "same_fee", "same_uid",
                                  "duplicate_receipt", "different_uid", "wrong_cash", "failed_cash"])
def test_unknown_does_not_fund_copy_or_child(tmp_path, case):
    store = seed(tmp_path, cash=case != "no_cash", rates=case != "no_rate", family=case != "no_family")
    p, c = store.venue_scope(PARENT), store.venue_scope(CHILD)
    ids = [PARENT, CHILD]
    for i, (fee, amt) in enumerate([(".00071445", ".0005144040"), (".00071265", ".0005131080")]):
        ts = T + 7200 + i * 100
        if case == "same_fee":
            fill(c, "other" + str(i), T + 300, fee)
        elif case == "wrong_role":
            fill(c, "f" + str(i), T + i * 100, fee, close=bool(i), role="maker")
        elif case == "different_uid":
            receipt(p, "r" + str(i), ts, amt, uid="303003")
        elif case == "duplicate_receipt":
            receipt(p, "duplicate" + str(i), ts, amt, cash=False)
        elif case in ("wrong_cash", "failed_cash"):
            put(p, "spot_account_book", dict(id="wr" + str(i), type="pu_rebate", currency="USDT",
                                            time=(ts - 3) * 1000, change=str(Decimal(amt) + Decimal(".0000000001"))
                                            if case == "wrong_cash" else amt,
                                            status="failed" if case == "failed_cash" else "success"), ts)
    if case == "same_uid":
        ids.append("gate__duplicate")
        store.venue_scope(ids[-1]).set_kv("account_uid", CHILD_UID)
    parent, child, *_ = build(store, ids)
    trade, = child.trades
    assert trade["settled_rebate_usd"] == 0
    assert not trade.get("rebate_attributions")
    assert parent.copy_trading.rebates == []
    assert len(tiny_unknown(parent)) == (0 if case in ("no_cash", "failed_cash") else 2)


@pytest.mark.parametrize("mode", ["linked_collision", "unconnected_sibling", "conflicting_identity", "stale_directory",
                                  "unverified", "missing_role"])
def test_cross_attribution_requires_complete_consistent_family(tmp_path, mode):
    store = seed(tmp_path)
    p, c = store.venue_scope(PARENT), store.venue_scope(CHILD)
    meta = p.get_kv("gate_subaccounts")
    ids = [PARENT, CHILD]
    if mode in ("linked_collision", "unconnected_sibling"):
        meta["accounts"].append(dict(uid="303003", discovered=True, identity_verified=True))
        if mode == "linked_collision":
            ids.append("gate__sibling")
            sibling = store.venue_scope(ids[-1])
            sibling.set_kv("account_uid", "303003")
            for i, fee in enumerate([".00071445", ".00071265"]):
                fill(sibling, str(i), T + i * 100, fee)
    elif mode == "conflicting_identity":
        c.set_kv("live_bundle", {"account_detail": {"user_id": "303003"}})
    elif mode == "unverified":
        meta["accounts"][0]["identity_verified"] = False
    elif mode == "missing_role":
        c.set_kv("gate_subaccounts", {})
    else:
        meta["discovery_status"] = "stale"
    p.set_kv("gate_subaccounts", meta)
    parent, child, *_ = build(store, ids)
    assert child.trades[0]["settled_rebate_usd"] == 0
    assert len(tiny_unknown(parent)) == 2


def test_own_wallet_precedes_parent_candidate_and_source_is_not_booked_twice(tmp_path):
    store = seed(tmp_path)
    c = store.venue_scope(CHILD)
    for i, (fee, amt) in enumerate([("1.6", ".928"), ("1.7", ".986")]):
        ts = T - (i + 3) * 86400
        fill(c, "anchor" + str(i), ts, fee)
        receipt(c, "ref" + str(i), ts + 7200, amt, uid=CHILD_UID)
    for i, fee in enumerate([".00071445", ".00071265"]):
        receipt(c, "local" + str(i), T + 1000 + i * 100, str(Decimal(fee) * Decimal(".58")), uid=CHILD_UID)
    parent, child = build(store, [PARENT, CHILD])
    trade, = child.trades
    assert trade["settled_rebate_usd"] == float(Decimal(".00142710") * Decimal(".58"))
    assert all(r["recipient_account_id"] == CHILD for r in trade["rebate_attributions"])
    assert len(tiny_unknown(parent)) == 2
    assert len(tiny_unknown(child)) == 0


def test_native_credit_keeps_currency_without_adding_usd(tmp_path):
    store = seed(tmp_path)
    before, _ = build(store, [PARENT, CHILD])
    p = store.venue_scope(PARENT)
    put(p, "spot_account_book", dict(id="btc", type="pu_rebate", currency="BTC", change=".001", time=T), T)
    after, _ = build(store, [PARENT, CHILD])
    native, = [r for r in after.fee_context["unassigned_rebate_receipts"] if r["currency"] == "BTC"]
    assert native["source_basis"] == "unknown" and Decimal(native["amount"]) == Decimal(".001")
    assert before.exchange_card["net_pnl_usd"] == after.exchange_card["net_pnl_usd"]
    assert before.daily_pnl == after.daily_pnl


def test_legacy_trade_estimate_has_no_claimed_recipient(tmp_path):
    store = LedgerStore(tmp_path)
    c = store.venue_scope(CHILD)
    c.set_kv("account_uid", CHILD_UID)
    fill(c, "f", T, ".5")
    fill(c, "x", T + 100, ".8", close=True)
    receipt(c, "r", T + 70, ".37", uid=CHILD_UID, cash=False)
    put(c, "futures_closes", dict(id="closed", contract="ETH_USDT", side="long", first_open_time=T,
                                  time=T + 100, accum_size=1, pnl_fee="-1.3", pnl="2.7"), T + 100)
    child, = build(store, [CHILD])
    trade, = child.trades
    assert trade["settled_rebate_usd"] == .37
    assert trade["rebate_attributions"] == [dict(source_basis="unknown", amount="0.37", currency="USDT")]
    assert not child.fee_context.get("unassigned_rebate_receipts")


def test_linked_child_preserves_older_estimate_without_reusing_parent_receipt(tmp_path):
    store = seed(tmp_path)
    c = store.venue_scope(CHILD)
    ts = T - 20 * 86400
    fill(c, "oldopen", ts, ".5")
    fill(c, "oldclose", ts + 100, ".8", close=True)
    receipt(c, "old", ts + 70, ".37", uid=CHILD_UID, cash=False)
    put(c, "futures_closes", dict(id="oldpos", contract="ETH_USDT", side="long", first_open_time=ts,
                                  time=ts + 100, accum_size=1, pnl_fee="-1.3", pnl="2.7"), ts + 100)
    # Some partner archives are visible to multiple keys. This copy cannot fund any other fill.
    receipt(c, "duplicate", T + 7200, ".0005144040", uid=CHILD_UID, cash=False)
    _, child = build(store, [PARENT, CHILD])
    old, recent = sorted(child.trades, key=lambda t: t["close_time_ms"])
    assert old["settled_rebate_usd"] == .37
    assert old["rebate_attributions"] == [dict(source_basis="unknown", amount="0.37", currency="USDT")]
    assert recent["settled_rebate_usd"] == .001027512
