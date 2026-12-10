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
                  ts=1760000000000 + i, _source="v3_funding_fin") for i, (key, group, kind, amount, coin) in enumerate(rows)]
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
    statement = bundle.copy_statement
    assert statement.invested_usd == 142.75 and statement.active_equity_usd == 0
    assert statement.platform["status"] == "SETTLED"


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
    # Net funding in the original statement is negative after a profitable full redemption.
    assert cp_summary["platforms"] == [] and cp_summary["transfers"] == []
    assert cp_summary["total_invested_usd"] == cp_summary["combined_pnl_usd"] == 0
    assert {row["id"] for row in scope.load_records("spot_account_book")} == {"fct_out", "fct_in"}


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
    by_venue = {p["venue_id"]: p for p in cp["platforms"]}
    assert by_venue["gate"]["invested_usd"] == 10 and by_venue["bitget"]["invested_usd"] == 5
    assert cp["rebates"] == [] and cp["rebate_total_usd"] == 0
    assert {r["id"] for r in gate.load_records("spot_account_book")} == {"g1", "g2"}
    assert {r["id"] for r in bitget.load_records("bills")} == {"b1", "b2"}


def test_gate_statement_counts_own_unmatched_partner_commissions_from_first_transfer(tmp_path):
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
    assert cp["platforms"][0]["invested_usd"] == 1
    assert [row["rebate_usd"] for row in cp["rebates"]] == [0.03, 0.01]
    assert cp["rebate_total_usd"] == 0.04 and cp["combined_pnl_usd"] == -0.96


def test_binance_copy_statement_reconstructs_capital_from_local_unmatched_rebates(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    scope.set_kv("live_bundle", {"wallet_balances": [{"walletName": "Copy Trading", "activate": True, "balance": "0"}]})
    start = 1760000000000
    scope.upsert_records("cashflows", [
        {"cf_key": "initial", "cf_type": "DEPOSIT", "asset": "USDT", "amount": "120", "time_ms": start},
    ], key_fn=lambda r: r["cf_key"], ts_fn=lambda r: r["time_ms"])
    scope.upsert_records("income", [
        {"tranId": "credit", "incomeType": "COMMISSION_REBATE", "asset": "USDT", "symbol": "ETHUSDT",
         "time": start + 60000, "income": "0.125"},
        {"tranId": "redeem", "incomeType": "TRANSFER", "asset": "USDT", "time": start + 120000, "income": "98.75"},
    ], key_fn=lambda r: r["tranId"], ts_fn=lambda r: r["time"])
    cp = LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()["extensions"]["copy_trading"]
    assert cp["total_invested_usd"] == 120 and cp["book_pnl_usd"] == -21.25
    assert [row["amount_usd"] for row in cp["transfers"]] == [98.75, 120]
    assert [row["rebate_usd"] for row in cp["rebates"]] == [0.125]
    assert cp["platforms"][0]["status"] == "SETTLED"
