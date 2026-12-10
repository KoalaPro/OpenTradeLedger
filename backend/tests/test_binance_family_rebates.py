from decimal import Decimal

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault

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
    assert [r["rebate_usd"] for r in payer.copy_statement.rebates] == [0.50]
    assert payer.copy_trading.rebates == []
    assert [r["source_id"] for r in payer.copy_trading.platform["account_activity"]["receipts"]] == ["52"]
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
    assert payer.copy_statement.rebates == []
    assert len(payer.fee_context["unassigned_rebate_receipts"]) == 2
    assert {r["source_id"]: r["trade_id"] for r in payer.copy_trading.platform["account_activity"]["receipts"]} == {"51": "11", "52": ""}


def test_zero_copy_wallet_keeps_cash_and_unlinked_receipts_without_booking_them(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    adapter = build_default_registry().get("binance")
    wallet = {"walletName": "Copy Trading", "activate": True, "balance": "0"}
    scope.set_kv("live_bundle", {"wallet_balances": [wallet]})
    cash = {"cf_key": "c2c_example", "cf_type": "C2C_BUY", "amount": "45.23000000", "asset": "USDT",
            "time_ms": WHEN-60000, "raw": {"orderNumber": "example", "orderStatus": "COMPLETED"}}
    scope.upsert_records("cashflows", [cash, {**cash, "cf_key": "duplicate-key"},
                                       {**cash, "cf_key": "cancelled", "raw": {"orderStatus": "CANCELLED", "orderNumber": "cancelled"}},
                                       {**cash, "cf_key": "older", "time_ms": WHEN-3*86400000,
                                        "raw": {"orderNumber": "older"}}],
                         key_fn=lambda r: r["cf_key"], ts_fn=lambda r: r["time_ms"])
    rebate = {"symbol": "ETHUSDT", "incomeType": "COMMISSION_REBATE", "tranId": "reward-a",
              "tradeId": "90071992547409937", "income": "0.00005678", "asset": "USDT", "time": WHEN}
    transfer = {"symbol": "", "incomeType": "TRANSFER", "tranId": "transfer-b",
                "income": "22.12345678", "asset": "USDT", "time": WHEN+3600000}
    scope.upsert_records("income", [rebate, transfer], key_fn=lambda r: r["tranId"], ts_fn=lambda r: r["time"])

    def build():
        return adapter.build_venue_ledger(store, journals={}, now_s=WHEN/1000+86400)

    bundle = build()
    platform = bundle.copy_trading.platform
    assert platform and platform["equity_usd"] == 0 and platform["invested_usd"] is None
    assert platform["combined_pnl_usd"] is None and not bundle.copy_trading.rebates
    details = platform["account_activity"]
    assert [(r["source_type"], r["source_id"], Decimal(r["amount"])) for r in details["funding"]] == [
        ("TRANSFER", "transfer-b", Decimal("22.12345678")), ("C2C_BUY", "example", Decimal("45.23"))]
    assert len(details["receipts"]) == 1
    row = details["receipts"][0]
    assert (row["symbol"], row["source_id"], row["trade_id"], row["amount"]) == (
        "ETHUSDT", "reward-a", "90071992547409937", "0.00005678")
    assert row["copy_estimate_basis"] == "binance_funding_period"
    assert details["receipt_totals"] == {"USDT": "0.00005678"}
    scope.set_kv("live_bundle", {"wallet_balances": [{**wallet, "activate": False}]})
    other = build()
    assert not other.copy_trading.has_copy_trading
    assert other.daily_components == bundle.daily_components
    assert other.trades == bundle.trades and other.reconcile_streams == bundle.reconcile_streams


def test_family_commission_cannot_create_or_extend_a_settled_copy_period(tmp_path):
    store = LedgerStore(tmp_path)
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry())
    payer = store.venue_scope("binance")
    child = store.venue_scope("binance__child")
    payer.set_kv("account_uid", "100")
    child.set_kv("account_uid", "200")
    payer.set_kv("binance_subaccounts", {"discovery_status": "current", "accounts": [{"uid": "200"}]})
    payer.set_kv("live_bundle", {"wallet_balances": [{"walletName": "Copy Trading", "activate": True, "balance": "0"}]})
    child.set_kv("live_bundle", {"uid": "200"})
    child.upsert_records("fills", [
        dict(symbol="ETHUSDT", id=i, orderId=i, side=side, qty="1", price="100", time=WHEN+i*1000,
             commission="0.12", commissionAsset="USDT", realizedPnl="0")
        for i, side in [(11, "BUY"), (12, "SELL")]
    ], key_fn=lambda r: str(r["id"]), ts_fn=lambda r: r["time"])
    family_credit = dict(incomeType="COMMISSION_REBATE", tranId=71, tradeId="11", symbol="ETHUSDT",
                         asset="USDT", income="0.04", time=WHEN+600000)
    redemption = dict(incomeType="TRANSFER", tranId=72, asset="USDT", income="60", time=WHEN+300000)
    payer.upsert_records("income", [family_credit, redemption], key_fn=lambda r: str(r["tranId"]), ts_fn=lambda r: r["time"])
    payer.upsert_records("cashflows", [
        dict(cf_type="C2C_BUY", cf_key="fund", asset="USDT", amount="100", time_ms=WHEN),
    ], key_fn=lambda r: r["cf_key"], ts_fn=lambda r: r["time_ms"])

    dashboard = service.get_dashboard(force_demo=False)
    assert dashboard["extensions"]["copy_trading"]["platforms"] == []
    trade, = dashboard["trades"]
    assert trade["venue_id"] == "binance__child" and trade["settled_rebate_usd"] == 0.04
    assert trade["rebate_attributions"][0]["recipient_account_id"] == "binance"

    # The actual copy credit precedes redemption. A later family commission must not move that boundary.
    credit = {**family_credit, "tradeId": "91", "tranId": 73, "time": WHEN+60000, "income": "0.20"}
    payer.upsert_records("income", [credit], key_fn=lambda r: "current-key", ts_fn=lambda r: r["time"])
    payer.upsert_records("income", [{**credit, "income": "0.2000"}], key_fn=lambda r: "legacy-key", ts_fn=lambda r: r["time"])
    cp = service.get_dashboard(force_demo=False)["extensions"]["copy_trading"]
    assert [r["amount_usd"] for r in cp["transfers"]] == [60, 100]
    assert [r["rebate_usd"] for r in cp["rebates"]] == [0.20]
    assert cp["total_invested_usd"] == 100 and cp["book_pnl_usd"] == -40
    assert cp["combined_pnl_usd"] == -39.80
