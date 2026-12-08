from decimal import Decimal

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

WHEN = 1760000000000


def test_exact_family_fill_reports_actual_payee_and_unlinked_cash_is_not_copy(tmp_path):
    store = LedgerStore(tmp_path)
    parent = store.venue_scope("binance")
    acct = "binance__child"
    child = store.venue_scope(acct)
    parent.set_kv("account_uid", "100")
    child.set_kv("account_uid", "200")
    parent.set_kv("binance_subaccounts", {"discovery_status": "current", "accounts": [{"uid": "200"}]})
    parent.set_kv("live_bundle", {"wallet_balances": [{"walletName": "Copy Trading", "activate": True, "balance": "10"}]})
    rows = [
        dict(symbol="ETHUSDT", id=i, orderId=i, side=side, qty="1", price="100", time=WHEN+i*1000,
             commission="0.12", commissionAsset="USDT", realizedPnl="0")
        for i, side in [(11, "BUY"), (12, "SELL")]
    ]
    child.upsert_records("fills", rows, key_fn=lambda r: str(r["id"]), ts_fn=lambda r: r["time"])
    cash = dict(incomeType="COMMISSION_REBATE", symbol="ETHUSDT", tradeId="11", income="0.0420123",
                time=WHEN+120000, asset="USDT", tranId=51)
    ambiguous = {**cash, "tradeId": "", "info": "12", "tranId": 52, "income": "0.50"}
    parent.upsert_records("income", [cash, ambiguous], key_fn=lambda r: str(r["tranId"]), ts_fn=lambda r: r["time"])

    def build():
        adapter = build_default_registry().get("binance")
        contexts = adapter.prepare_family_rebate_context(store, ["binance", acct])
        out = []
        for account in ("binance", acct):
            sc = store.for_account(account, "binance")
            sc.family_rebate_context = contexts.get(account, {})
            out.append(adapter.build_venue_ledger(sc, journals={}, now_s=WHEN/1000+86400))
        return out

    payer, trader = build()
    trade, = trader.trades
    assert trade["settled_rebate_usd"] == .0420123
    assert trade["rebate_attributions"] == [
        {"recipient_account_id": "binance", "source_basis": "receipt", "amount": "0.0420123", "currency": "USDT"}]
    assert trader.exchange_card["net_pnl_usd"] == -.24
    assert payer.copy_trading.rebates == []
    receipt, = payer.fee_context["unassigned_rebate_receipts"]
    assert receipt["recipient_account_id"] == "binance" and Decimal(receipt["amount"]) == Decimal(".50")
    # Overlapping historical windows can retain an equivalent row under an older storage key.
    parent.upsert_records("income", [{**cash, "income": "0.042012300"}],
                          key_fn=lambda r: "legacy-copy-of-51", ts_fn=lambda r: r["time"])
    payer, trader = build()
    assert trader.trades[0]["settled_rebate_usd"] == .0420123
    assert len(trader.trades[0]["rebate_attributions"]) == 1
    # Once multiple family accounts own the same exchange fill, its credited wallet is still known.
    parent.upsert_records("fills", rows, key_fn=lambda r: str(r["id"]), ts_fn=lambda r: r["time"])
    payer, trader = build()
    assert all(t["settled_rebate_usd"] == 0 for bundle in [payer, trader] for t in bundle.trades)
    assert len(payer.fee_context["unassigned_rebate_receipts"]) == 2
