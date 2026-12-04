import httpx
import pytest

from opentradeledger.adapters.compat_creds import GateManualCredentials
from opentradeledger.adapters.gate.client import GateReadOnlyClient
from opentradeledger.adapters.gate.sync import sync_gate_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_790_000_000
CREDS = GateManualCredentials(api_key="test", api_secret="test")
SYMBOL = "00001"


def position(exchange, currency, rate, price):
    return {
        "symbol": SYMBOL, "exchange": exchange, "quote_currency": currency,
        "volume": "2", "avg_cost_price": "100", "last_price": price,
        "position_pnl": "16", "fx_rate": rate, "pnl_rate": ".08",
    }


def stocks(store):
    return build_default_registry().get("gate").build_venue_ledger(store, journals={}, now_s=NOW)


@pytest.mark.asyncio
async def test_official_stock_markets_read_positions_and_restore_only_failed_market(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    queried = []
    fail_kr = False

    def handle(req):
        assert req.method == "GET"
        path = req.url.path.removeprefix("/api/v4")
        if path == "/stock/positions":
            market = req.url.params["exchange"]
            queried.append(market)
            if fail_kr and market == "kr":
                return httpx.Response(403, json={"label": "FORBIDDEN"})
            rows = {
                "hk": [position("hk", "HKD", ".128", "108")],
                "kr": [position("kr", "KRW", ".0007", "108")],
            }.get(market, [])
            if fail_kr and market == "hk":
                rows = []  # successful sell-out must take effect
            return httpx.Response(200, json={"data": {"list": rows}})
        if path == "/wallet/total_balance":
            return httpx.Response(200, json={"total": {"amount": "300"}})
        if path == "/stock/users/assets":
            return httpx.Response(200, json={"data": {"equity": "80", "position_pnl": "3"}})
        if path == "/unified/accounts":
            return httpx.Response(200, json={"balances": {}})
        if path == "/futures/usdt/accounts":
            return httpx.Response(200, json={"total": "0"})
        if path.startswith("/stock/") or path == "/copy_trading/positions":
            assert "exchange" not in req.url.params
            return httpx.Response(200, json={"data": {"list": []}})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GateReadOnlyClient(CREDS, client=http, clock_sec=lambda: NOW)
        first = await sync_gate_venue(client, store, now_s=NOW)
        assert not first.warnings
        assert sorted(queried) == ["hk", "jp", "kr", "us"]
        holdings = stocks(store).stocks.holdings
        assert {(r["symbol"], r["stock_market"]) for r in holdings} == {(SYMBOL, "HK"), (SYMBOL, "KR")}
        fail_kr = True
        second = await sync_gate_venue(client, store, now_s=NOW + 60)
        assert any("kr" in msg.lower() and "stock_positions" in msg for msg in second.warnings)
        assert [r["exchange"] for r in scope.get_kv("live_bundle")["stock_positions"]] == ["kr"]


@pytest.mark.asyncio
async def test_history_uses_official_order_fields_and_paginates_market_currency_fills():
    pages = []
    order = {"order_id": "123", "symbol": SYMBOL, "exchange": "hk", "quote_currency": "HKD",
             "fill_volume": "2", "time_done": NOW, "fx_rate": ".128"}
    empty = {**order, "order_id": "124", "fill_volume": "0"}

    def handle(req):
        params = req.url.params
        assert req.method == "GET" and "exchange" not in params
        assert "page_size" in params and "limit" not in params
        page = int(params["page"])
        pages.append((req.url.path, page))
        if req.url.path.endswith("/history"):
            rows = [empty] if page == 1 else [order]
        else:
            assert params["order_id"] == "123"
            rows = [{"id": page, "deal_id": page, "side": 2, "fee": ".5"}]
        return httpx.Response(200, json={"data": {"list": rows, "total_page": 2}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GateReadOnlyClient(CREDS, client=http)
        orders, deals = await client.fetch_stock_orders_and_deals()
    assert len(orders) == len(deals) == 2
    assert [(row["id"], row["order_id"], row["exchange"], row["quote_currency"]) for row in deals] == [
        (1, "123", "hk", "HKD"), (2, "123", "hk", "HKD"),
    ]
    assert all(row["symbol"] == SYMBOL and row["fx_rate"] == ".128" for row in deals)
    assert [page for _, page in pages] == [1, 2, 1, 2]


def test_stock_market_valuation_and_receipts_do_not_change_wallet_or_confuse_same_symbol(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    live = {"wallet_total": {"total": {"amount": "300"}}, "stock_assets": {"equity": "80", "position_pnl": "3"}}
    scope.set_kv("live_bundle", live)
    previous = stocks(store)
    scope.set_kv("live_bundle", {
        **live, "stock_positions": [
            position("hk", "HKD", ".128", "108"), position("kr", "KRW", ".0007", "108"),
            position("jp", "JPY", "", "108"), position("", "", "", "108"),
        ],
    })
    # A posting has its own settlement denomination. The order link disambiguates the
    # exchange when the posting does not explicitly state it. A bare symbol cannot.
    scope.upsert_records("stock_orders", [
        {"order_id": "17", "symbol": SYMBOL, "exchange": "hk"},
        {"order_id": "19", "symbol": SYMBOL, "exchange": "kr"},
    ], key_fn=lambda r: r["order_id"], ts_fn=lambda r: NOW)
    for row in [
        {"ref_id": "A", "detail": {"order_id": "17"}}, {"ref_id": "B", "detail": {"exchange": "kr"}},
        {"ref_id": "C"}, {"ref_id": "D", "detail": {"order_id": "19"}, "symbol": "99999"},
    ]:
        scope.upsert_records("stock_transaction_legs", [{"type": "buy", "symbol": SYMBOL, "unit_text": "USDT",
            "change": "-13", "time": NOW, **row}], key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    scope.upsert_records("stock_deals", [
        {"id": "1", "fee": "2", "exchange": "hk", "fx_rate": ".128"},
        {"id": "2", "fee": "1000", "exchange": "kr", "fx_rate": ".0007"},
        {"id": "3", "fee": "500", "exchange": "jp", "quote_currency": "JPY"},
        {"id": "4", "fee": "3", "exchange": "hk"},
    ], key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
    current = stocks(store)
    shares = {row.get("stock_market"): row for row in current.stocks.holdings}
    assert shares["HK"]["market_value_usd"] == 27.65
    assert shares["HK"]["pnl_usd"] == 2.05 and shares["HK"]["pnl_pct"] == .08
    assert shares["KR"]["avg_cost_usd"] == .07 and shares["KR"]["current_price_native"] == 108
    assert shares["KR"]["channel_zh"] == "韩股正股" and shares["KR"]["quote_currency"] == "KRW"
    assert shares["JP"]["market_value_usd"] is None and shares["JP"]["market_value_native"] == 216
    assert shares[None]["channel_zh"] == "股票正股" and shares[None]["market_value_usd"] is None
    assert current.stocks.non_perp_fees_usd == .956
    assert current.stocks.non_perp_fee_unconverted == {"JPY": 500, "UNKNOWN": 3}
    assert len(current.stocks.cash_ledger) == 4
    assert sorted(r.get("stock_market", "") for r in current.stocks.cash_ledger) == ["", "", "HK", "KR"]
    assert {r["change"] for r in current.stocks.cash_ledger} == {"-13 USDT"}
    assert current.stocks.equity_usd == previous.stocks.equity_usd == 80
    assert current.stocks.unrealized_pnl_usd == previous.stocks.unrealized_pnl_usd == 3
    for key in ("equity_usd", "net_principal_usd"):
        assert current.exchange_card[key] == previous.exchange_card[key]


def test_old_us_snapshot_and_explicit_instrument_quote_take_precedence(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("live_bundle", {"stock_positions": [
        {"symbol": "AAPL", "amount": "1", "cost_price": "20", "last_price": "21", "profit": "1"},
        {"symbol": "00888", "exchange": "hk", "quote_currency": "USD", "volume": "2",
         "avg_cost_price": "5", "last_price": "7", "position_pnl": "4"},
    ]})
    old, explicit = stocks(store).stocks.holdings
    assert (old["stock_market"], old["quote_currency"], old["market_value_usd"]) == ("US", "USD", 21)
    assert (explicit["stock_market"], explicit["quote_currency"], explicit["market_value_usd"]) == ("HK", "USD", 14)


def test_explicit_market_receipts_survive_replay_without_duplicating_untagged_archive(tmp_path):
    from opentradeledger.adapters.gate.stock_flows import transaction_key

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    row = {"ref_id": "transfer", "symbol": SYMBOL, "type": "stock_transfer_in",
           "change": "2", "unit_text": "Shares", "time": NOW}
    scope.upsert_records("stock_transactions", [row], key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    tagged = [{**row, "detail": {"exchange": market}} for market in ("hk", "kr")]
    for _ in range(2):
        scope.upsert_records("stock_transaction_legs", tagged, key_fn=transaction_key, ts_fn=lambda r: NOW)
    receipts = stocks(store).stocks.cash_ledger
    assert {r["stock_market"] for r in receipts} == {"HK", "KR"}
    assert len({r["flow_id"] for r in receipts}) == len(receipts) == 2


def test_partial_quote_never_creates_zero_pnl_price_or_currency(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    bare = {"symbol": SYMBOL, "exchange": "hk", "volume": "2"}
    positions = [
        {**bare, "avg_cost_price": "12", "fx_rate": "NaN"},
        {**bare, "symbol": "00002", "quote_currency": "KRW", "last_price": "7", "fx_rate": "0"},
        {**bare, "symbol": "00003", "quote_currency": "HKD", "market_value": "0", "position_pnl": 0,
         "fx_rate": ".128"},
    ]
    scope.set_kv("live_bundle", {"stock_positions": positions})
    unknown, last_only, reported_zero = stocks(store).stocks.holdings
    assert unknown["shares"] == 2 and unknown["avg_cost_native"] == 12
    assert unknown["quote_currency"] is None
    for key in ("avg_cost_usd", "market_value_native", "current_price_native", "market_value_usd",
                "current_price_usd", "pnl_native", "pnl_usd", "pnl_pct"):
        assert unknown[key] is None
    assert last_only["market_value_native"] == 14 and last_only["market_value_usd"] is None
    assert last_only["avg_cost_native"] is None and last_only["pnl_native"] is None
    assert reported_zero["pnl_native"] == reported_zero["market_value_usd"] == 0


def test_reported_and_reconstructed_market_values_preserve_legacy_rounding(tmp_path):
    store = LedgerStore(tmp_path)
    base = {"symbol": "ANT", "exchange": "us", "quote_currency": "USD", "volume": "1.37",
            "avg_cost_price": "34.93", "position_pnl": "1.38", "last_price": "35.93"}
    store.venue_scope("gate").set_kv("live_bundle", {"stock_positions": [base, {**base, "market_value": "49.25"}]})
    old, reported = stocks(store).stocks.holdings
    assert old["market_value_usd"] == 49.23 and reported["market_value_usd"] == 49.25


@pytest.mark.asyncio
async def test_stock_rate_limit_retries_business_and_http_responses_and_reports_exhaustion(monkeypatch):
    from unittest.mock import AsyncMock
    from opentradeledger.adapters.gate import client as gate_client

    sleeps = AsyncMock()
    monkeypatch.setattr(gate_client.asyncio, "sleep", sleeps)
    calls = []
    exhaust = False

    def handle(req):
        market = req.url.params["exchange"]
        calls.append(market)
        if market == "jp":
            count = calls.count("jp")
            if count != 3 or exhaust:
                return httpx.Response(429 if count == 2 else 200, json={"label": "TOO_MANY_REQUESTS", "data": None})
        return httpx.Response(200, json={"label": "", "data": {"list": [position(market, "USD", "1", "108")]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GateReadOnlyClient(CREDS, client=http)
        failed, warnings = [], []
        result = await client._stock_positions_by_market(failed, warnings)
        assert not failed and not warnings and len(result) == 4 and calls.count("jp") == 3
        exhaust = True
        result = await client._stock_positions_by_market(failed, warnings)
        assert {row["exchange"] for row in result} == {"hk", "us", "kr"}
        assert failed == ["stock_positions:JP"] and "TOO_MANY_REQUESTS" in warnings[0]
        assert calls.count("jp") == 6
        assert {call.args[0] for call in sleeps.await_args_list} >= {1, 2}


def test_ordinary_stock_fills_show_each_execution_and_only_attach_matched_settlements(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("live_bundle", {"wallet_total": {"total": {"amount": "100"}}})
    order = {"order_id": "47", "symbol": SYMBOL, "exchange": "hk", "quote_currency": "HKD",
             "fill_volume": "3", "fill_price": "10", "side": 2, "time_done": NOW}
    scope.upsert_records("stock_orders", [order], key_fn=lambda r: r["order_id"], ts_fn=lambda r: NOW)
    deals = [{"order_id": 47, "id": i, "deal_id": i, "symbol": SYMBOL, "exchange": "hk",
              "side": 2, "quantity": str(i), "price": "10", "value": str(i * 10), "fee": ".05",
              "fx_rate": ".128", **({"time": NOW - 1} if i == 1 else {})} for i in [1, 2]]
    scope.upsert_records("stock_deals", deals, key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
    executions = stocks(store).stocks.cash_ledger
    assert len(executions) == 2 and len({row["flow_id"] for row in executions}) == 2
    assert [row["change"] for row in executions] == ["+2 00001 / -20 HKD", "+1 00001 / -10 HKD"]
    assert {row["fee_detail"] for row in executions} == {"0.05 HKD"}
    assert [row.get("time_basis") for row in executions] == ["order_done", None]
    assert all(row["stock_market"] == "HK" for row in executions)
    base = {"symbol": SYMBOL, "type": "buy", "detail": {"order_id": "47"}, "time": NOW}
    postings = [
        {**base, "ref_id": "cash", "change": "-3.84", "unit_text": "USDT"},
        {**base, "ref_id": "shares", "change": "3", "unit_text": "Shares"},
        {**base, "ref_id": "tax", "type": "fee", "change": "-.02", "unit_text": "USDT"},
        {**base, "ref_id": "unlinked", "detail": {}, "change": "-1", "unit_text": "HKD"},
    ]
    scope.upsert_records("stock_transaction_legs", postings, key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    rows = stocks(store).stocks.cash_ledger
    assert len(rows) == 4
    notes = [r["settlement_detail"] for r in rows if "settlement_detail" in r]
    assert len(notes) == 1 and set(notes[0].split(" / ")) == {"-3.84 USDT", "3 Shares"}
    assert {"-.02 USDT", "-1 HKD"} <= {row["change"] for row in rows}

    # An incompletely paged order cannot replace an entire settlement. Only
    # the receipt linked to this exact deal may accompany that individual fill.
    scope.upsert_records("stock_orders", [{**order, "fill_volume": "10"}],
                         key_fn=lambda r: r["order_id"], ts_fn=lambda r: NOW)
    scope.upsert_records("stock_transaction_legs", [
        {**base, "ref_id": "per-deal", "change": "-1.28", "unit_text": "USDT",
         "detail": {"order_id": "47", "deal_id": "1"}}], key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    rows = stocks(store).stocks.cash_ledger
    assert len(rows) == 6
    assert [r["settlement_detail"] for r in rows if "settlement_detail" in r] == ["-1.28 USDT"]


def test_won_alias_only_for_gate_korea_across_holdings_deals_and_receipts(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    live = {"stock_positions": [position("kr", "K", ".000757263099705", "108"),
                                position("hk", "K", ".3", "108")]}
    scope.set_kv("live_bundle", live)
    scope.upsert_records("stock_orders", [{"order_id": "22", "exchange": "kr", "quote_currency": "K",
                         "symbol": SYMBOL, "time_done": NOW}], key_fn=lambda r: r["order_id"], ts_fn=lambda r: NOW)
    scope.upsert_records("stock_deals", [{"order_id": "22", "id": 1, "side": 2, "quantity": "3",
                         "value": "300", "fee": "30"}], key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
    scope.upsert_records("stock_transaction_legs", [{"symbol": SYMBOL, "unit_text": "K", "type": "fee",
                         "change": "-12", "time": NOW, "detail": {"order_id": "22"}}],
                         key_fn=lambda r: "kfee", ts_fn=lambda r: NOW)
    book = stocks(store)
    kr, hk = book.stocks.holdings
    assert kr["quote_currency"] == "KRW" and hk["quote_currency"] == "K"
    assert kr["market_value_usd"] == .16
    assert book.stocks.non_perp_fee_unconverted == {"KRW": 30}
    assert {row["change"] for row in book.stocks.cash_ledger} == {"+3 00001 / -300 KRW", "-12 KRW"}
    assert next(row["fee_detail"] for row in book.stocks.cash_ledger if "fee_detail" in row) == "30 KRW"
    assert scope.get_kv("live_bundle")["stock_positions"][0]["quote_currency"] == "K"


def test_dashboard_keeps_the_scope_of_gate_stock_fee_schedules(tmp_path):
    from opentradeledger.core.ledger_service import LedgerService
    from opentradeledger.security.vault import CredentialVault

    store = LedgerStore(tmp_path)
    store.venue_scope("gate").set_kv("live_bundle", {
        "wallet_total": {"total": {"amount": "200"}},
        "stock_positions": [{"exchange": "us", "symbol": "AAPL", "volume": "1", "quote_currency": "USD"}],
        "stock_fee_rates": [{"vip_level": 0, "maker_fee": "0.001", "taker_fee": "0.001"}],
    })
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)
    stocks = service.get_dashboard()["extensions"]["stocks"]
    rate = next(row for row in stocks["venue_fee_rates"] if row["venue_id"] == "gate")
    assert rate["holding_channels"] == ["Korean Equity", "Japanese Equity"]
    assert stocks["holdings"][0]["channel"] not in rate["holding_channels"]
