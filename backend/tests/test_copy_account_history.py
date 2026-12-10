from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


def test_bitget_preserves_only_native_copy_postings(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bitget")
    rows = [
        ("a", "trace", "", "-42.75", "USDT"),
        ("b", "trace", "", "0.01876543", "USDT"),
        ("c", "strategy", "", "-100", "USDT"),
        ("d", "transfer", "transfer_in", "42.75", "USDT"),
        ("e", "trace", "", "0.002", "BTC"),
    ]
    bills = [dict(id=key, groupType=group, type=kind, amount=amount, coin=coin,
                  ts=1760000000000, _source="v3_funding_fin") for key, group, kind, amount, coin in rows]
    for _ in range(2):
        scope.upsert_records("bills", bills, key_fn=lambda row: row["id"], ts_fn=lambda row: row["ts"])
    bundle = build_default_registry().get("bitget").build_venue_ledger(store, journals={}, now_s=1760001000)
    copy = bundle.copy_trading
    assert sorted((row["native_amount"], row["currency"]) for row in copy.transfers) == [
        ("-42.75", "USDT"), ("0.002", "BTC"), ("0.01876543", "USDT")]
    assert copy.platform["invested_usd"] is None
    assert copy.platform["combined_pnl_usd"] is None
    assert copy.platform["rebate_usd"] is None
    assert not copy.rebates


def test_gate_fully_redeemed_history_remains_visible(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("live_bundle", {"wallet_total": {"details": {"quant": {"amount": "0"}}}})
    rows = [dict(id=kind, type=kind, currency="USDT", change=amount, time=1760000000+i)
            for i, (kind, amount) in enumerate([("fct_out", "-100"), ("fct_in", "105")])]
    scope.upsert_records("spot_account_book", rows, key_fn=lambda row: row["id"], ts_fn=lambda row: row["time"])
    cp = build_default_registry().get("gate").build_venue_ledger(store, journals={}, now_s=1760001000).copy_trading
    assert cp.has_copy_trading and len(cp.transfers) == 2
    assert cp.invested_usd == 100 and cp.book_pnl_usd == 5
    cp_summary = LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()["extensions"]["copy_trading"]
    assert cp_summary["platforms"][0]["rebate_usd"] is None
    assert cp_summary["rebate_total_usd"] is None
    assert {(r["source_id"], r["source_type"], r["native_amount"]) for r in cp_summary["transfers"]} == {
        ("fct_out", "fct_out", "-100"), ("fct_in", "fct_in", "105")}
    assert all(r["time_ms"] > 0 for r in cp_summary["transfers"])
    assert cp_summary["platforms"][0]["redeemed_usd"] == 105
    assert cp_summary["book_pnl_usd"] == 5
    assert cp_summary["combined_pnl_usd"] is None


def test_cash_receipts_stay_with_each_copy_account_and_out_of_copy_profit(tmp_path):
    store = LedgerStore(tmp_path)
    gate = store.venue_scope("gate")
    when = 1760000000000
    gate.set_kv("live_bundle", {"wallet_total": {"details": {"quant": {"amount": "0"}}}})
    gate.upsert_records("spot_account_book", [
        dict(id="g1", type="fct_out", currency="USDT", change="-10", time=when),
        dict(id="g2", type="pu_rebate", currency="USDT", change="0.00000051", time=when+100),
    ], key_fn=lambda r: r["id"], ts_fn=lambda r: r["time"])
    bitget = store.venue_scope("bitget")
    bitget.upsert_records("bills", [
        dict(id="b1", groupType="trace", type="", coin="USDT", amount="-5", ts=when, _source="v3_funding_fin"),
        dict(id="b2", groupType="rewards", type="rebate_rewards", coin="BTC", amount="0.00000007",
             ts=when+100, _source="v3_funding_fin"),
    ], key_fn=lambda r: r["id"], ts_fn=lambda r: r["ts"])
    cp = LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()["extensions"]["copy_trading"]
    by_venue = {p["venue_id"]: p["account_activity"] for p in cp["platforms"]}
    assert {v: a["receipt_totals"] for v, a in by_venue.items()} == {
        "gate": {"USDT": "0.00000051"}, "bitget": {"BTC": "0.00000007"}}
    assert {v: [r["source_id"] for r in a["receipts"]] for v, a in by_venue.items()} == {"gate": ["g2"], "bitget": ["b2"]}
    assert cp["rebates"] == [] and cp["rebate_total_usd"] is None


def test_estimated_gate_copy_rebates_need_a_matched_futures_report_inside_the_pool_period(tmp_path):
    store = LedgerStore(tmp_path)
    sc = store.venue_scope("gate")
    sc.set_kv("account_uid", "100")
    sc.set_kv("live_bundle", {"wallet_total": {"details": {"quant": {"amount": "0"}}}})
    t = 1760000000
    rows = [dict(id="in", type="fct_out", time=t, change="-10"), dict(id="out", type="fct_in", time=t+600, change="9")]
    receipts = [(t+60, "0.01000", "100", "FUTURES"), (t+90, "0.02000", "200", "FUTURES"),
                (t+720, "0.03000", "100", "FUTURES"), (t+120, "0.04000", "100", "")]
    for sec, amount, uid, product in receipts:
        rows.append(dict(id=amount, type="pu_rebate", time=sec, change=amount))
    sc.upsert_records("spot_account_book", [{**r, "currency": "USDT"} for r in rows],
                      key_fn=lambda r: r["id"], ts_fn=lambda r: r["time"])
    sc.upsert_records("partner_rebates", [
        dict(user_id=uid, source=product, commission_amount=amount, commission_asset="USDT", commission_time=sec)
        for sec, amount, uid, product in receipts], key_fn=lambda r: r["commission_amount"], ts_fn=lambda r: r["commission_time"])
    cp = LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()["extensions"]["copy_trading"]
    assert cp["platforms"][0]["net_with_estimated_rebates_usd"] == -0.99
    assert cp["estimated_rebate_totals"] == {"USDT": "0.01000"}
    activity = cp["platforms"][0]["account_activity"]
    assert [(r["source_id"], r["copy_estimate_basis"]) for r in activity["receipts"] if r.get("copy_estimate_basis")] == [
        ("0.01000", "gate_pool_period")]
    assert cp["rebate_total_usd"] is None and cp["combined_pnl_usd"] is None
