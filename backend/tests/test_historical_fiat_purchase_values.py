"""Historical fiat orders retain their evidenced USD value across wallet refreshes."""

import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


ORDER_SEC = 1_750_000_000
NOW_SEC = ORDER_SEC + 10 * 86_400


def card(store, venue):
    bundle = build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=NOW_SEC)
    return bundle.exchange_card


def buy_row(venue, asset, amount):
    if venue == "binance":
        return {"cf_type": "C2C_BUY", "time_ms": ORDER_SEC * 1000, "asset": asset, "amount": amount}
    if venue == "gate":
        return {"currency": asset, "type": "c2c_om", "change": amount, "time": ORDER_SEC}
    return {"ccy": asset, "balChg": amount, "type": "117", "ts": str(ORDER_SEC * 1000)}


def write_venue(store, venue, rows, *, tickers=None, backfilled=True):
    scope = store.venue_scope(venue)
    tickers = tickers or {}
    if venue == "okx":
        snapshot = {"balances": [{"totalEq": "0", "details": []}], "asset_bills": rows, "tickers": tickers}
        if backfilled is not None:
            snapshot["_funding_history_backfilled"] = backfilled
        scope.set_kv("snapshot", snapshot)
        return
    if venue == "binance":
        live = {"uid": "sample", "wallet_balances": [{"walletName": "Spot", "balance": "0"}], "spot_tickers": tickers}
        if backfilled is not None:
            live["_c2c_history_backfilled"] = backfilled
        scope.set_kv("live_bundle", live)
        collection = "cashflows"
    else:
        scope.set_kv("live_bundle", {"spot_stock_bundle": {"tickers": tickers}})
        if backfilled is not None:
            scope.set_kv("spot_window_backfill_v3", backfilled)
        collection = "spot_account_book"
    scope.upsert_records(collection, rows, key_fn=lambda row, i: str(i), ts_fn=lambda row: ORDER_SEC)


def test_binance_uses_settled_usd_consideration_after_price_changes(tmp_path):
    store = LedgerStore(tmp_path)
    row = {**buy_row("binance", "BTC", "0.01"), "fiat_price": "600", "raw": {"fiat": "USD", "totalPrice": "600"}}
    for prices in ({"BTC": "60000"}, {"BTC": "90000"}, {}):
        write_venue(store, "binance", [row], tickers=prices)
        item = card(store, "binance")
        assert (item["fiat_buy_usd"], item["net_principal_usd"]) == (600, 600)
        assert item["fiat_buy_incomplete"] is item["net_principal_incomplete"] is False


def test_binance_uses_order_unit_price_or_completed_daily_bnb_price(tmp_path):
    store = LedgerStore(tmp_path)
    rows = [
        {**buy_row("binance", "BTC", "0.01"), "raw": {"fiat": "USD", "unitPrice": "58000"}},
        {**buy_row("binance", "BNB", "2"), "raw": {"fiat": "EUR", "totalPrice": "1234"}},
    ]
    store.venue_scope("binance").set_kv("bnb_prices", {"2025-06-15": "405", "LIVE": "999"})
    write_venue(store, "binance", rows, tickers={"BTC": "99999"})
    item = card(store, "binance")
    assert (item["fiat_buy_usd"], item["net_principal_usd"], item["fiat_buy_incomplete"]) == (1390, 1390, False)


@pytest.mark.parametrize("venue", ["binance", "gate", "okx"])
@pytest.mark.parametrize("known", [True, False])
def test_missing_historical_price_preserves_only_known_purchases(tmp_path, venue, known):
    store = LedgerStore(tmp_path)
    rows = [buy_row(venue, "BTC", "0.01")]
    if venue == "binance":
        rows[0].update({"fiat_price": "4000", "raw": {"fiat": "CNY", "totalPrice": "4000"}})
    if known:
        rows.append(buy_row(venue, "USDT", "125"))
    for prices in ({"BTC": "60000"}, {"BTC": "90000"}, {}):
        write_venue(store, venue, rows, tickers=prices)
        item = card(store, venue)
        assert item["fiat_buy_usd"] == (125 if known else None)
        assert item["net_principal_usd"] == (125 if known else 0)
        assert item["fiat_buy_incomplete"] is item["net_principal_incomplete"] is True


@pytest.mark.parametrize("venue", ["binance", "gate", "okx"])
@pytest.mark.parametrize("backfilled", [None, False, True])
def test_backfill_controls_zero_vs_unknown_and_keeps_partial_purchases(tmp_path, venue, backfilled):
    store = LedgerStore(tmp_path)
    write_venue(store, venue, [], backfilled=backfilled)
    item = card(store, venue)
    assert item["fiat_buy_usd"] == (0 if backfilled else None)
    assert item["fiat_buy_incomplete"] is item["net_principal_incomplete"] is (not backfilled)
    write_venue(store, venue, [buy_row(venue, "USDC", "25")], backfilled=backfilled)
    item = card(store, venue)
    assert item["fiat_buy_usd"] == 25
    assert item["fiat_buy_incomplete"] is (not backfilled)


def test_unpriced_bnb_buy_ignores_unrelated_day_and_live_price(tmp_path):
    store = LedgerStore(tmp_path)
    store.venue_scope("binance").set_kv("bnb_prices", {"2025-06-16": "405", "LIVE": "999"})
    write_venue(store, "binance", [buy_row("binance", "BNB", "1")])
    item = card(store, "binance")
    assert item["fiat_buy_usd"] is None
    assert item["net_principal_incomplete"] is True


def test_unpriced_bnb_deposit_has_no_assumed_dollar_principal(tmp_path):
    store = LedgerStore(tmp_path)
    write_venue(store, "binance", [{**buy_row("binance", "BNB", "2"), "cf_type": "DEPOSIT"}])
    item = card(store, "binance")
    assert (item["fiat_buy_usd"], item["net_principal_usd"]) == (0, 0)
    assert item["fiat_buy_incomplete"] is False
    assert item["net_principal_incomplete"] is True


def test_unclassified_gate_credit_does_not_count_as_confirmed_refund_or_buy(tmp_path):
    store = LedgerStore(tmp_path)
    rows = [
        buy_row("gate", "USDT", "100"),
        {"currency": "USDT", "change": "-25", "type": "unknown", "code": "3501", "time": ORDER_SEC},
        {"currency": "USDT", "change": "25", "type": "unknown", "code": "3503", "time": ORDER_SEC},
    ]
    write_venue(store, "gate", rows)
    item = card(store, "gate")
    assert item["net_principal_unclassified_credits"] == [
        {"date": "2025-06-15", "amount": "25", "asset": "USDT", "code": "3503"},
    ]
    assert (item["fiat_buy_usd"], item["net_principal_usd"]) == (100, 75)
    assert item["fiat_buy_incomplete"] is False
    assert item["net_principal_incomplete"] is True


def test_gate_coded_p2p_book_handles_buys_sales_and_cancellations(tmp_path):
    store = LedgerStore(tmp_path)
    rows = [
        {"currency": "USDT", "change": change, "code": code, "time": ORDER_SEC}
        for change, code in [("75", "305"), ("-15", "303"), ("5", "315")]
    ]
    rows.append({**buy_row("gate", "USDT", "15"), "code": "304"})
    write_venue(store, "gate", rows)
    item = card(store, "gate")
    assert (item["fiat_buy_usd"], item["net_principal_usd"]) == (80, 65)
    assert item["fiat_buy_incomplete"] is item["net_principal_incomplete"] is False


@pytest.mark.parametrize("venue", ["binance", "gate", "okx"])
def test_unpriced_sale_only_marks_net_principal_incomplete(tmp_path, venue):
    store = LedgerStore(tmp_path)
    sale = buy_row(venue, "BTC", "-0.01")
    if venue == "binance":
        sale.update({"cf_type": "C2C_SELL", "amount": "0.01"})
    write_venue(store, venue, [buy_row(venue, "USDT", "100"), sale], tickers={"BTC": "80000"})
    item = card(store, venue)
    assert (item["fiat_buy_usd"], item["net_principal_usd"]) == (100, 100)
    assert item["fiat_buy_incomplete"] is False
    assert item["net_principal_incomplete"] is True


def test_transfer_of_deposit_and_profit_conserves_portfolio_principal(tmp_path):
    store = LedgerStore(tmp_path)
    write_venue(store, "binance", [
        buy_row("binance", "USDT", "100"),
        {"cf_type": "WITHDRAW", "time_ms": ORDER_SEC * 1000, "asset": "USDT", "amount": "120"},
    ])
    store.upsert_plugin_snapshot("okx", {
        "balances": [{"totalEq": "120", "details": []}],
        "deposits": [{"ccy": "USDT", "amt": "120", "state": "2"}],
        "_funding_history_backfilled": True,
    })
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry())
    dash = service.get_dashboard()
    sender = next(x for x in dash["exchanges"] if x["venue_id"] == "binance")
    assert (sender["net_principal_usd"], sender["net_pnl_usd"]) == (-20, 20)
    summary = dash["summary"]
    assert (summary["fiat_buy_usd"], summary["net_principal_usd"], summary["whole_net_pnl_usd"]) == (100, 100, 20)


@pytest.mark.parametrize("venue", ["gate", "okx"])
@pytest.mark.parametrize(("withdrawal", "cash", "net"), [("100", "20", 0), ("120", "0", -20)])
def test_known_zero_and_negative_net_flows_preserve_earned_equity(tmp_path, venue, withdrawal, cash, net):
    store = LedgerStore(tmp_path)
    if venue == "gate":
        write_venue(store, venue, [buy_row(venue, "USDT", "100"), {
            "currency": "USDT", "change": "-" + withdrawal, "type": "withdraw", "time": ORDER_SEC,
        }])
        store.venue_scope(venue).set_kv("live_bundle", {"wallet_total": {"total": {"amount": cash}}})
    else:
        store.upsert_plugin_snapshot(venue, {
            "balances": [{"totalEq": cash, "details": []}], "_funding_history_backfilled": True,
            "asset_bills": [buy_row(venue, "USDT", "100")],
            "withdrawals": [{"ccy": "USDT", "amt": withdrawal, "state": "2"}],
        })
    item = card(store, venue)
    assert (item["fiat_buy_usd"], item["net_principal_usd"], item["net_pnl_usd"]) == (100, net, 20)
