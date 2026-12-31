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


def test_wallet_evidence_identifies_trade_leg_and_actual_credit_time(tmp_path):
    _, child = build(seed(tmp_path), [PARENT, CHILD])
    trade, = child.trades
    assert [(r.get("leg"), r.get("time_ms")) for r in trade["rebate_attributions"]] == [
        ("entry", (T + 7200 - 3) * 1000),
        ("exit", (T + 7300 - 3) * 1000),
    ]


@pytest.mark.parametrize(("amount", "collision", "expected"), [
    (".0206031756", False, ".0206031756"),
    (".0206031757", False, "0"),  # Rounding up is not Gate's reported amount.
    (".0206031755", False, "0"),  # A whole reporting unit too little.
    (".02060317563", False, "0"),  # A non-exact amount beyond report precision.
    (".0206031756", True, "0"),
])
def test_reported_commission_precision_preserves_receipt_evidence(tmp_path, amount, collision, expected):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope(PARENT)
    scope.set_kv("account_uid", UID)
    for i, fee in enumerate(["1.4", "1.6"]):
        ts = T - (i + 1) * 86400
        fill(scope, "anchor" + str(i), ts, fee, role="maker")
        receipt(scope, "anchor" + str(i), ts + 3600, str(Decimal(fee) * Decimal(".64")))
    fill(scope, "open", T, ".032192462", role="maker")  # 64% gives .02060317568
    if collision:
        fill(scope, "collision", T + 1, ".032192462", role="maker")
    receipt(scope, "one", T + 3600, amount)
    adapter = build_default_registry().get("gate")
    ctx = adapter.prepare_family_rebate_context(store, [PARENT])[PARENT]
    if Decimal(expected):
        match = ctx["paired"]["open"]
        assert match["rebate_usd"] == Decimal(expected)
        assert match["ratio"] == Decimal(".64")
        assert match["attribution"]["time_ms"] == (T + 3597) * 1000
        assert not ctx["unassigned_rebate_receipts"]
    else:
        assert "open" not in ctx["paired"] and "collision" not in ctx["paired"]
        unknown, = ctx["unassigned_rebate_receipts"]
        assert Decimal(unknown["amount"]) == Decimal(amount)


@pytest.mark.parametrize("case", ["equal_receipts", "different_receipts", "different_orders", "missing_wallet",
                                  "different_product", "split_position", "extra_candidate"])
def test_gate_matches_only_complete_order_rebate_groups(tmp_path, case):
    store = LedgerStore(tmp_path)
    p = store.venue_scope(PARENT)
    p.set_kv("account_uid", UID)
    for i, (fee, amount) in enumerate([("1.1", ".66"), ("1.2", ".72"), ("1.3", ".91"), ("1.4", ".98")]):
        ts = T - (i + 1) * 86400
        fill(p, "anchor" + str(i), ts, fee)
        receipt(p, "anchor" + str(i), ts + 600, amount)
    for i in range(2):
        ts = T + i
        ref = "f" + str(i)
        order = ref if case == "different_orders" else "one-order"
        put(p, "futures_trades", dict(id=ref, order_id=order, contract="ETH_USDT", size=1, close_size=0,
                                      price="100", create_time=ts, fee=".5", role="taker"), ts)
    if case == "extra_candidate":
        fill(p, "third", T, ".5")
    put(p, "futures_trades", dict(id="close", order_id="close", contract="ETH_USDT", size=-2, close_size=-2,
                                 price="100", create_time=T + 100, fee="0", role="taker"), T + 100)
    put(p, "futures_closes", dict(id="pos", contract="ETH_USDT", side="long",
                                  first_open_time=T + int(case == "split_position"), time=T + 100,
                                  accum_size=2, pnl_fee="-1", pnl="1"), T + 100)
    amounts = [".30", ".35" if case == "different_receipts" else ".30"]
    for i, amount in enumerate(amounts):
        ts = T + 3600 + i * int(case == "different_receipts")
        receipt(p, "reb" + str(i), ts, amount, cash=case != "missing_wallet" or i == 0)
        if case == "different_product" and i == 1:
            put(p, "partner_rebates", dict(id="reb1", user_id=UID, source="SPOT",
                                          commission_asset="USDT", commission_amount=amount, commission_time=ts), ts)
    bundle, = build(store, [PARENT])
    trade, = bundle.trades
    verified = case in {"equal_receipts", "different_receipts"}
    receipts = trade.get("rebate_attributions", [])
    assert trade["settled_rebate_usd"] == (float(sum(map(Decimal, amounts))) if verified else 0)
    assert len(receipts) == (2 if verified else 0)
    if verified:
        assert all(r["source_basis"] == "order_matched" and r["order_id"] == "one-order" and r["leg"] == "entry"
                   for r in receipts)
        assert sorted(Decimal(r["amount"]) for r in receipts) == sorted(map(Decimal, amounts))
        assert [r["time_ms"] for r in receipts] == [
            (T + 3597) * 1000, (T + 3597 + int(case == "different_receipts")) * 1000]
        assert trade["entry_leg"]["rebate_usd"] == trade["settled_rebate_usd"]
        events = [e for e in trade["position_events"] if e["order_id"] == "one-order"]
        assert len(events) == 2
        assert all(e.get("rebate_usd") is None and e.get("net_fee_usd") is None for e in events)
    assert len(bundle.fee_context["unassigned_rebate_receipts"]) == (0 if verified else 1 if case == "missing_wallet" else 2)


def test_grouped_exit_receipts_reconcile_to_one_batch_and_wallet_day(tmp_path):
    store = LedgerStore(tmp_path)
    p = store.venue_scope(PARENT)
    p.set_kv("account_uid", UID)
    for i, (fee, amount) in enumerate([("1.2", ".72"), ("1.4", ".84")]):
        ts = T - (i + 1) * 86400
        fill(p, str(i), ts, fee)
        receipt(p, "anchor" + str(i), ts + 600, amount)
    for ref, order, size, close_size, ts, fee in [
        ("open", "open", 3, 0, T, "0"),
        ("exit1", "partial", -1, -1, T + 10, ".5"),
        ("exit2", "partial", -1, -1, T + 11, ".5"),
        ("final", "final", -1, -1, T + 12, "0"),
    ]:
        put(p, "futures_trades", dict(id=ref, order_id=order, contract="ETH_USDT", size=size, close_size=close_size,
                                      price="100", create_time=ts, fee=fee, role="taker"), ts)
    put(p, "futures_closes", dict(id="pos", contract="ETH_USDT", side="long", first_open_time=T,
                                  time=T + 12, accum_size=3, pnl_fee="-1", pnl="2"), T + 12)
    before, = build(store, [PARENT])
    for i in range(2):
        receipt(p, "r" + str(i), T + 3600, ".30")
    after, = build(store, [PARENT])
    trade, = after.trades
    assert trade["settled_rebate_usd"] == trade["exit_leg"]["rebate_usd"] == .6
    assert [(b["order_id"], b["rebate_usd"]) for b in trade["exit_batches"]] == [("partial", .6), ("final", 0)]
    assert {r["leg"] for r in trade["rebate_attributions"]} == {"exit"}
    assert sum(after.daily_pnl.values()) - sum(before.daily_pnl.values()) == Decimal(".6")
    assert sum(trade["rebates_by_day"].values()) == .6
    assert after.fee_context["unassigned_rebate_receipts"] == []


@pytest.mark.parametrize("variant", ["verified", "no_anchor", "different_batch", "different_role",
                                     "different_order", "competing_fill", "later_anchor", "no_wallet"])
def test_split_order_needs_prior_independent_rate_and_unique_sibling(tmp_path, variant):
    store = seed(tmp_path)
    payer, child = store.venue_scope(PARENT), store.venue_scope(CHILD)
    ts = T + 86400 * 2
    if variant != "no_anchor":
        prior = ts + 86400 if variant == "later_anchor" else T - 86400 * 5
        fill(payer, "rare", prior, ".31415925", role="maker" if variant == "different_role" else "taker")
        receipt(payer, "rare", prior + 3600, "0.23624775600")
    for key, fee in [("tiny", ".00081315"), ("rest", ".05230425")]:
        order = key if variant == "different_order" else "entry"
        put(child, "futures_trades", dict(id=key, order_id=order, contract="ETH_USDT", size=1, close_size=0,
                                         create_time=ts, fee=fee, price="110", role="taker"), ts)
    receipt(payer, "tiny", ts + 7200, "0.0005854680")
    receipt(payer, "rest", ts + 7200 + (1 if variant == "different_batch" else 0), "0.03933279600",
            cash=variant != "no_wallet")
    if variant == "competing_fill":
        fill(child, "other", ts + 1, ".05230425")
    adapter = build_default_registry().get("gate")
    contexts = adapter.prepare_family_rebate_context(store, [PARENT, CHILD])
    assert contexts == adapter.prepare_family_rebate_context(store, [CHILD, PARENT])
    pairs = contexts[CHILD]["paired"]
    assert "tiny" in pairs
    assert ("rest" in pairs) == (variant == "verified")
    if variant == "verified":
        assert pairs["rest"]["attribution"]["match_method"] == "split_order"
        assert sum(pairs[k]["rebate_usd"] for k in ("tiny", "rest")) == Decimal("0.03991826400")
    unassigned = contexts[PARENT]["unassigned_rebate_receipts"]
    assert sum(Decimal(r["amount"]) == Decimal("0.03933279600") for r in unassigned) == (
        0 if variant in {"verified", "no_wallet"} else 1)


def test_duplicate_storage_keys_for_one_gate_wallet_id_do_not_repeat_cash(tmp_path):
    store = seed(tmp_path)
    parent = store.venue_scope(PARENT)
    previous, child = build(store, [PARENT, CHILD])
    row = next(r for r in parent.load_records("spot_account_book") if r.get("id") == "wr0")
    parent.upsert_records("spot_account_book", [row], key_fn=lambda _: "archived-copy", ts_fn=lambda r: T + 7200)
    current, replay = build(store, [PARENT, CHILD])
    assert previous.fee_context["_rebate_cash"] == current.fee_context["_rebate_cash"]
    assert child.trades == replay.trades


def test_gate_conflicting_wallet_id_does_not_support_either_amount(tmp_path):
    store = seed(tmp_path)
    parent = store.venue_scope(PARENT)
    row = next(r for r in parent.load_records("spot_account_book") if r.get("id") == "wr0")
    parent.upsert_records("spot_account_book", [{**row, "change": "3"}],
                          key_fn=lambda _: "different-version", ts_fn=lambda r: T + 7200)
    context = build_default_registry().get("gate").prepare_family_rebate_context(store, [PARENT, CHILD])
    assert context[PARENT]["conflicts"]
    assert "f0" not in context[CHILD]["paired"]
    assert all(r["amount"] not in (Decimal("3"), Decimal(row["change"])) for r in context[PARENT]["cash"])


def test_gate_other_products_reconcile_wallet_but_cannot_credit_futures(tmp_path):
    from opentradeledger.core.rebate_audit import audit_rebates

    store = seed(tmp_path)
    parent = store.venue_scope(PARENT)
    before, source = build(store, [PARENT, CHILD])
    for i, product in enumerate(["SPOT", "STOCKS"]):
        ts = T + 9000 + i * 60
        put(parent, "partner_rebates", dict(id=product, user_id=UID, source=product, commission_asset="USDT",
                                            commission_amount=".15", commission_time=ts), ts)
        put(parent, "spot_account_book", dict(id=product, type="pu_rebate", currency="USDT",
                                             change=".15", time=ts), ts)
    payer, after = build(store, [PARENT, CHILD])
    assert source.trades == after.trades
    assert payer.fee_context["_rebate_cash"]["USDT"] == before.fee_context["_rebate_cash"]["USDT"] + Decimal(".30")
    adapter = build_default_registry().get("gate")
    after.venue_id = CHILD
    row, = audit_rebates([(adapter, payer), (adapter, after)], PARENT)
    amount, = row["amounts"]
    assert amount["other_products"] == "0.3" and amount["unassigned"] == "0" and not amount["review"]


def test_child_grouped_equal_fills_attribute_to_child_and_reconcile_parent_audit(tmp_path):
    from opentradeledger.core.rebate_audit import audit_rebates

    store = seed(tmp_path)
    p, c = store.venue_scope(PARENT), store.venue_scope(CHILD)
    ts = T + 86400 * 2
    put(c, "futures_trades", dict(id="en", order_id="en", contract="BTC_USDT", size=-10, close_size=0,
                                  price="50000", create_time=ts, fee="0", role="maker"), ts)
    for i in range(3):
        put(c, "futures_trades", dict(id=f"ex{i}", order_id="exit-order", contract="BTC_USDT", size=2 if i < 2 else 6,
                                      close_size=2 if i < 2 else 6, price="49000", create_time=ts + 60,
                                      fee=".01" if i < 2 else ".03", role="taker"), ts + 60)
    put(c, "futures_closes", dict(id="pos2", contract="BTC_USDT", side="short", first_open_time=ts,
                                  time=ts + 60, accum_size=10, pnl_fee="-.05", pnl="1.95"), ts + 60)
    for i, amt in enumerate([".0072", ".0072", ".0216"]):
        receipt(p, f"gr{i}", ts + 7200, amt)

    parent, child = build(store, [PARENT, CHILD])
    trade = next(t for t in child.trades if t["symbol"] == "BTC_USDT")
    assert trade["settled_rebate_usd"] == pytest.approx(0.036)
    assert trade["exit_leg"]["rebate_usd"] == pytest.approx(0.036)
    assert len(trade["rebate_attributions"]) == 3
    assert all(r["recipient_account_id"] == PARENT and r["recipient_label"] == "Gate 主账户"
               for r in trade["rebate_attributions"])
    assert sum(1 for r in trade["rebate_attributions"] if r["source_basis"] == "order_matched") == 2

    adapter = build_default_registry().get("gate")
    child.venue_id = CHILD
    row, = audit_rebates([(adapter, parent), (adapter, child)], PARENT)
    amount, = row["amounts"]
    assert amount["unassigned"] == "0" and amount["outside_closed"] == "1.728" and not amount["review"]


def test_child_single_fill_corroborated_after_prior_own_and_split_proof(tmp_path):
    store = seed(tmp_path)
    p, c = store.venue_scope(PARENT), store.venue_scope(CHILD)
    # 1st proof: own-account unique anchor at 75.2%
    prior = T - 86400 * 5
    fill(p, "own752", prior, ".31415925", role="taker")
    receipt(p, "own752", prior + 3600, "0.2362477560")
    # 2nd proof: earlier child split-order fill at 75.2%
    split_ts = T + 86400 * 2
    for key, fee in [("tiny72", ".00081315"), ("rest752", ".05230425")]:
        put(c, "futures_trades", dict(id=key, order_id="split-ord", contract="ETH_USDT", size=1, close_size=0,
                                      create_time=split_ts, fee=fee, price="110", role="taker"), split_ts)
    receipt(p, "tiny72", split_ts + 7200, "0.0005854680")
    receipt(p, "rest752", split_ts + 7200, "0.0393327960")
    # Later standalone child fill at 75.2%
    later_ts = T + 86400 * 3
    put(c, "futures_trades", dict(id="solo752", order_id="solo-ord", contract="ETH_USDT", size=-1, close_size=-1,
                                  create_time=later_ts, fee=".0780225", price="115", role="taker"), later_ts)
    receipt(p, "solo752", later_ts + 7200, "0.0586729200")

    adapter = build_default_registry().get("gate")
    contexts = adapter.prepare_family_rebate_context(store, [PARENT, CHILD])
    assert "solo752" in contexts[CHILD]["paired"]
    assert contexts[CHILD]["paired"]["solo752"]["rebate_usd"] == Decimal("0.0586729200")
    assert contexts[CHILD]["paired"]["solo752"]["attribution"]["match_method"] == "corroborated_rate"
    assert not any(Decimal(r["amount"]) == Decimal("0.0586729200") for r in contexts[PARENT]["unassigned_rebate_receipts"])


def test_gate_stock_token_and_equity_rebates_match_wallet_once(tmp_path):
    store = LedgerStore(tmp_path)
    p = store.venue_scope(PARENT)
    p.set_kv("account_uid", UID)
    p.set_kv("live_bundle", {
        "unified": {"balances": {
            "QQQG": {"equity": "0.015", "available": "0.015", "funding": "0"},
            "USDT": {"equity": "100", "available": "100", "funding": "0"},
        }},
        "spot_stock_bundle": {"tickers": {"QQQG": {"last": "660"}}, "trades": {}},
    })
    fill_ts = T
    put(p, "stock_token_fills", dict(
        id="f1", currency_pair="QQQG_USDT", side="buy", amount="0.015", price="660",
        fee="0.0000147", fee_currency="QQQG", create_time=fill_ts,
    ), fill_ts)
    # Matching SPOT wallet rebate + duplicate commission_time=0 partner row (must count only once)
    reb_ts = T + 7800
    put(p, "partner_rebates", dict(id="pr_zero", source="SPOT", commission_asset="USDT",
                                   commission_amount="0.0044800000", commission_time=0, user_id=UID), 0)
    put(p, "partner_rebates", dict(id="pr_spot", source="SPOT", commission_asset="USDT",
                                   commission_amount="0.0044800000", commission_time=reb_ts, user_id=UID), reb_ts)
    put(p, "spot_account_book", dict(id="w_spot", type="pu_rebate", currency="USDT",
                                     change="0.0044800000", time=(reb_ts - 2) * 1000), reb_ts)
    # Recent fill within 4h window without rebate yet -> PENDING
    pending_ts = T + 86400 - 1800
    put(p, "stock_token_fills", dict(
        id="f2", currency_pair="QQQG_USDT", side="buy", amount="0.010", price="665",
        fee="0.0000098", fee_currency="QQQG", create_time=pending_ts,
    ), pending_ts)
    # Ordinary stock deal + STOCKS rebate (50%)
    deal_ts = T - 86400
    put(p, "stock_deals", dict(
        id="d1", deal_id="d1", order_id="o1", symbol="ANT", side="1", quantity="1", price="70",
        value="70", fee="0.06835843", quote_currency="USD", time=deal_ts * 1000,
    ), deal_ts)
    put(p, "stock_orders", dict(id="o1", symbol="ANT", side="1", time_done=deal_ts * 1000, fill_volume="1"), deal_ts)
    put(p, "partner_rebates", dict(id="pr_stk", source="STOCKS", commission_asset="USDT",
                                   commission_amount="0.0341792150", commission_time=deal_ts + 3600, user_id=UID), deal_ts + 3600)
    put(p, "spot_account_book", dict(id="w_stk", type="pu_rebate", currency="USDT",
                                     change="0.0341792150", time=(deal_ts + 3598) * 1000), deal_ts + 3600)

    bundle, = build(store, [PARENT])
    st = bundle.stocks
    assert st.stock_rebates_usd == pytest.approx(0.038659, abs=1e-6)
    assert st.stock_rebate_count == 2
    qqq = next(h for h in st.holdings if h["symbol"] == "QQQG")
    assert qqq["rebate_usd"] == pytest.approx(0.00448)
    assert qqq["rebate_count"] == 1
    flows = {r["flow_id"]: r for r in st.cash_ledger}
    f1_row = next(r for r in flows.values() if r["symbol"] == "QQQG" and r.get("rebate_status") == "SETTLED")
    f2_row = next(r for r in flows.values() if r["symbol"] == "QQQG" and r.get("rebate_status") == "PENDING")
    ant_row = next(r for r in flows.values() if r["symbol"] == "ANT" and r.get("rebate_status") == "SETTLED")
    assert f1_row["rebate_usd"] == pytest.approx(0.00448)
    assert f1_row["price_detail"] == "660.00 USDT"
    assert f2_row["rebate_status"] == "PENDING"
    assert ant_row["rebate_usd"] == pytest.approx(0.034179) and ant_row["rebate_pct"] == 50.0
    assert ant_row["price_detail"] == "70.00 USD"


def test_gate_stock_token_rebates_group_hourly_payout_spanning_over_10_seconds(tmp_path):
    store = LedgerStore(tmp_path)
    p = store.venue_scope(PARENT)
    p.set_kv("account_uid", UID)
    p.set_kv("live_bundle", {
        "unified": {"balances": {
            "QQQG": {"equity": "0.0147", "available": "0.0147", "funding": "0"},
            "GOOGLG": {"equity": "0.0139", "available": "0.0139", "funding": "0"},
            "KOG": {"equity": "0.063", "available": "0.063", "funding": "0"},
            "USDT": {"equity": "100", "available": "100", "funding": "0"},
        }},
        "spot_stock_bundle": {"tickers": {"QQQG": {"last": "678.36"}, "GOOGLG": {"last": "285.85"}, "KOG": {"last": "94.35"}}, "trades": {}},
    })
    fill_ts = T
    for fid, pair, amt, px, fee, fccy in (
        ("630480", "QQQG_USDT", "0.0147", "678.36", "0.000014406", "QQQG"),
        ("459616", "GOOGLG_USDT", "0.0139", "285.85", "0.000013622", "GOOGLG"),
        ("108585", "KOG_USDT", "0.063", "94.35", "0.00006174", "KOG"),
    ):
        put(p, "stock_token_fills", dict(
            id=fid, currency_pair=pair, side="buy", amount=amt, price=px,
            fee=fee, fee_currency=fccy, create_time=fill_ts,
        ), fill_ts)

    # Gate hourly payout run spans 16 seconds (02:10:19 and 02:10:35)
    reb_ts = T + 7811
    for rid, amt, offset_s in (
        ("r1", "0.0045122811", 0),
        ("r2", "0.0017979250", 0),
        ("r3", "0.0026896826", 16),
    ):
        ts_r = reb_ts + offset_s
        put(p, "partner_rebates", dict(id=rid, source="SPOT", commission_asset="USDT",
                                       commission_amount=amt, commission_time=ts_r, user_id=UID), ts_r)
        put(p, "spot_account_book", dict(id=f"w_{rid}", type="pu_rebate", currency="USDT",
                                         change=amt, time=(ts_r - 2) * 1000), ts_r)

    bundle, = build(store, [PARENT])
    st = bundle.stocks
    assert st.stock_rebate_count == 3
    assert st.stock_rebates_usd == pytest.approx(0.0089998887, abs=1e-6)
    by_sym = {r["symbol"]: r for r in st.cash_ledger if r.get("rebate_status") == "SETTLED"}
    assert set(by_sym) == {"QQQG", "GOOGLG", "KOG"}
    assert by_sym["QQQG"]["rebate_usd"] == pytest.approx(0.004512, abs=1e-6)
    assert by_sym["GOOGLG"]["rebate_usd"] == pytest.approx(0.001798, abs=1e-6)
    assert by_sym["KOG"]["rebate_usd"] == pytest.approx(0.002690, abs=1e-6)
