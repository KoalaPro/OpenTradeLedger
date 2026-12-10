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
    assert cp_summary["book_pnl_usd"] == 5
    assert cp_summary["combined_pnl_usd"] is None
