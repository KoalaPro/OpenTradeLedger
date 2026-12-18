"""Gate reports coin amounts in equity. Earn and spot can describe the same units."""
import httpx
import pytest

from opentradeledger.adapters.compat_creds import GateManualCredentials
from opentradeledger.adapters.gate.client import GateReadOnlyClient
from opentradeledger.adapters.gate.sync import sync_gate_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_790_000_000
FILL = {"id": "42", "currency_pair": "QQQG_USDT", "side": "buy", "amount": ".02",
        "price": "400", "create_time": NOW - 60}


def ledger(store):
    return build_default_registry().get("gate").build_venue_ledger(store, journals={}, now_s=NOW)


def snapshot(funded):
    def balance(amount, funding):
        return {"equity": amount, "funding": funding, "available": str(float(amount) - float(funding)), "freeze": "0"}
    balances = {"USDT": balance("80", "30"), "GT": balance("2", "2" if funded else "0"),
                "QQQG": balance(".02", ".02" if funded else "0")}
    return {
        "wallet_total": {"total": {"amount": "100"}, "details": {"finance": {"amount": "50" if funded else "30"}}},
        "unified": {"mode": "multi_currency", "unified_account_total_equity": "100", "balances": balances},
        "spot_accounts": [{"currency": a, "available": b["available"], "locked": "0"} for a, b in balances.items()],
        "spot_stock_bundle": {"tickers": {"GT": "5", "QQQG": "500"}, "trades": {"QQQG": [FILL]}},
    }


@pytest.mark.asyncio
async def test_earn_subscription_redemption_reads_quotes_and_keeps_one_valuation(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    requested = []
    def handle(req):
        path = req.url.path.removeprefix("/api/v4")
        assert req.method == "GET"
        if path == "/spot/tickers":
            assert "KEY" not in req.headers
            pair = req.url.params.get("currency_pair")
            requested.append(pair)
            return httpx.Response(200, json=[{"currency_pair": f"{a}_USDT", "last": p}
                for a, p in live["spot_stock_bundle"]["tickers"].items() if not pair or pair == f"{a}_USDT"])
        if path == "/spot/my_trades":
            if "currency_pair" in req.url.params:
                assert req.url.params["currency_pair"] == "QQQG_USDT"
            return httpx.Response(200, json=[FILL] if "currency_pair" in req.url.params else [])
        if path.startswith("/stock/") or path == "/copy_trading/positions":
            return httpx.Response(200, json={"data": {"list": []}})
        return httpx.Response(200, json={
            "/wallet/total_balance": live["wallet_total"], "/unified/accounts": live["unified"],
            "/spot/accounts": live["spot_accounts"], "/futures/usdt/accounts": {"total": "80"},
        }.get(path, []))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GateReadOnlyClient(GateManualCredentials(api_key="test", api_secret="test"), client=http, clock_sec=lambda: NOW)
        for i, funded in enumerate((False, True, False)):
            live = snapshot(funded)
            if i == 1:
                live["wallet_total"].pop("total")
            requested.clear()
            outcome = await sync_gate_venue(client, store, now_s=NOW + 60*i)
            assert requested and outcome.equity_usd == 100
            result = ledger(store)
            assert result.exchange_card["equity_usd"] == 100
            assert result.exchange_card["futures_equity_usd"] == 50
            assert [(r["asset"], r["qty"], r["market_value_usd"]) for r in result.spot_holdings] == [("GT", 2, 10)]
            assert sum(r["market_value_usd"] for r in result.spot_wallet_balances) == 90
            assert result.stocks.equity_usd == 10
            (stock,) = result.stocks.holdings
            assert (stock["symbol"], stock["shares"], stock["avg_cost_usd"], stock["pnl_usd"]) == ("QQQG", .02, 400, 2)
            assert next(r for r in result.reconcile_streams if r["key"] == "earn")["amount_usd"] == 30
            assert len(scope.load_records("stock_token_fills")) == 1


def test_partial_funding_locked_dust_and_archived_cost(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    live = snapshot(True)
    live["unified"]["balances"].update({
        "QQQG": {"available": ".0000001", "funding": ".0199999", "equity": ".02"},
        "GT": {"available": "0.5", "locked": "0.5", "funding": "1", "equity_usd": "10"},
        "ESP": {"available": "0", "funding": "0.6", "equity": ".6"},
        "BTC": {"available": "1", "equity": "-1", "total_liab": "2"},
    })
    scope.upsert_records("stock_token_fills", [FILL], key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
    live["spot_stock_bundle"] = {"tickers": {"QQQG": "500", "ESP": ".001"}, "trades": {}}
    scope.set_kv("live_bundle", live)
    result = ledger(store)
    (stock,) = result.stocks.holdings
    assert (stock["shares"], stock["avg_cost_usd"], stock["market_value_usd"]) == (.02, 400, 10)
    assert {r["asset"] for r in result.spot_wallet_balances} == {"USDT", "GT", "ESP"}
    assert sum(r["qty"] for r in result.spot_wallet_balances if r["asset"] == "GT") == 2
    assert next(r for r in result.spot_wallet_balances if r["asset"] == "ESP")["market_value_usd"] == pytest.approx(.0006)
    del live["spot_stock_bundle"]["tickers"]["QQQG"]
    scope.set_kv("live_bundle", live)
    (stock,) = ledger(store).stocks.holdings
    assert stock["shares"] == .02 and stock["market_value_usd"] is None and stock["pnl_usd"] is None


def test_classic_spot_and_unified_are_never_added(tmp_path):
    store = LedgerStore(tmp_path)
    live = snapshot(False)
    live["unified"] = {"mode": "classic", "balances": {}}
    store.venue_scope("gate").set_kv("live_bundle", live)
    result = ledger(store)
    assert result.stocks.equity_usd == 10
    assert [(r["asset"], r["qty"]) for r in result.spot_holdings] == [("GT", 2)]


@pytest.mark.asyncio
async def test_separate_lending_balance_uses_total_once_and_clears_after_redemption(tmp_path):
    store = LedgerStore(tmp_path)
    seen = []
    def handle(req):
        assert req.method == "GET"
        path = req.url.path.removeprefix("/api/v4")
        if path == "/earn/uni/lends":
            seen.append(req.url.params.get("page"))
            return httpx.Response(200, json=[
                {"currency": "GT", "amount": "1.5", "lent_amount": "1", "frozen_amount": ".5"},
                {"currency": "QQQG", "amount": ".02", "current_amount": ".01", "lent_amount": ".01"},
            ])
        if path.startswith("/stock/") or path == "/copy_trading/positions":
            return httpx.Response(200, json={"data": {"list": []}})
        return httpx.Response(200, json={
            "/wallet/total_balance": {"total": {"amount": "20"}, "details": {"finance": {"amount": "17.5" if saving else "0"}}},
            "/unified/accounts": {"mode": "classic", "balances": {}},
            "/spot/accounts": [{"currency": "GT", "available": ".5" if saving else "2"},
                               {"currency": "QQQG", "available": "0" if saving else ".02"}],
            "/spot/tickers": [{"currency_pair": "GT_USDT", "last": "5"}, {"currency_pair": "QQQG_USDT", "last": "500"}],
            "/futures/usdt/accounts": {"total": "0"},
        }.get(path, []))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GateReadOnlyClient(GateManualCredentials(api_key="test", api_secret="test"), client=http)
        for saving in (True, False):
            live = await client.fetch_live_overview_bundle()
            store.venue_scope("gate").set_kv("live_bundle", live)
            result = ledger(store)
            assert result.stocks.equity_usd == 10
            assert [(r["asset"], r["qty"]) for r in result.spot_holdings] == [("GT", 2)]
            assert next(r for r in result.reconcile_streams if r["key"] == "earn")["amount_usd"] == 0
            assert result.exchange_card["equity_usd"] == 20
        assert seen == ["1"]
