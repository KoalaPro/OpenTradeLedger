import httpx
import pytest

from opentradeledger.adapters.binance.accounting import _build_binance_stock_section
from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.compat_creds import BinanceCredentials, MexcCredentials
from opentradeledger.adapters.easicoin.accounting import _stock_cash_rows
from opentradeledger.adapters.mexc.accounting import _build_mexc_stock_section
from opentradeledger.adapters.mexc.client import MexcReadOnlyClient
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS


T = 1796328000456
META = build_default_registry()


def spot_fill(asset, *, quote="USDT", buyer=True, trade_id=1):
    return {"id": trade_id, "time": T, "orderId": 101, "symbol": asset + quote, "isBuyer": buyer,
            "qty": "0.25", "price": "90.12", "quoteQty": "22.53", "commission": "0.001", "commissionAsset": asset}


@pytest.mark.parametrize("venue,asset", [("binance", "NVDAB"), ("mexc", "NVDAX")])
def test_legacy_fills_survive_liquidation_without_changes_to_portfolio(venue, asset):
    first = spot_fill(asset)
    second = spot_fill(asset, trade_id=2, buyer=False)
    missing_id = {k: v for k, v in first.items() if k != "id"}
    malformed = {**first, "id": 3, "isBuyer": "invalid"}
    foreign = spot_fill("BTC", trade_id=9)
    plain = {"spot_balances": [], "stock_bundle": {}}
    snapshot = {"spot_balances": [], "stock_bundle": {
        "spot_stock_trades": {asset: [first, second, missing_id, foreign, malformed], "BTC": [foreign]},
        "spot_flow_trades": {asset: [first, second]},
    }}
    build = (_build_binance_stock_section if venue == "binance"
             else lambda live, meta: _build_mexc_stock_section(live, [], meta))
    stocks, *financials = build(snapshot, META.get(venue).meta)
    before, *original = build(plain, META.get(venue).meta)
    assert (financials, stocks.holdings, stocks.equity_usd) == (original, before.holdings, before.equity_usd)
    assert [(r["type"], r["change"], r["fee_detail"]) for r in stocks.cash_ledger] == [
        ("Buy", f"+0.25 {asset} / -22.53 USDT", f"0.001 {asset}"),
        ("Sell", f"-0.25 {asset} / +22.53 USDT", f"0.001 {asset}"),
    ]
    assert len({r["flow_id"] for r in stocks.cash_ledger}) == 2


def test_binance_native_equity_fill_ids_and_quote_pair_scope():
    eq = {"executionId": "exec-1", "orderId": "order-1", "executionAt": T, "qty": "1.5",
          "price": "177", "total": "265.5", "quote": "USDC", "symbol": "AAPL", "side": "BUY"}
    cash = _build_binance_stock_section({"stock_bundle": {
        "equity_trades": [eq],
        "equity_flow_trades": [eq, {**eq, "executionId": "exec-2", "side": "SELL"}, {**eq, "executionId": ""}],
        "spot_stock_trades": {"AAPLB": [spot_fill("AAPLB", trade_id=0), spot_fill("AAPLB", trade_id=0, quote="USDC")]},
    }}, META.get("binance").meta)[0].cash_ledger
    assert len({r["flow_id"] for r in cash}) == len(cash) == 4
    assert [r["change"] for r in cash[:2]] == ["+1.5 AAPL / -265.50 USDC", "-1.5 AAPL / +265.50 USDC"]
    assert all(r["time_ms"] == T for r in cash)


@pytest.mark.asyncio
async def test_binance_collects_both_markets_after_last_shares_are_sold():
    requested = {}

    def respond(request):
        pair = request.url.params.get("symbol", "")
        if request.url.path == "/api/v3/myTrades" and pair.startswith("NVDAB"):
            requested[pair] = request.url.params["fromId"]
            row = spot_fill("NVDAB", quote=pair[5:], trade_id=12, buyer=False)
            return httpx.Response(200, json=[row])
        return httpx.Response(200, json=[])

    previous = {"spot_stock_trades": {"NVDAB": []}, "stock_trade_cursors": {"NVDABUSDT": 12},
                "account_uid": "12", "equity_flow_checked_ms": T-1}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials(api_key="k", api_secret="s"), client=http, clock_ms=lambda: T)
        bundle = await client._fetch_stock_bundle([], previous=previous, account_uid="12")
    assert requested == {"NVDABUSDT": "12", "NVDABUSDC": "0"}
    cash = _build_binance_stock_section({"stock_bundle": bundle}, META.get("binance").meta)[0].cash_ledger
    assert len(cash) == 2 and all(r["type"] == "Sell" for r in cash)
    assert bundle["stock_trade_cursors"] == dict.fromkeys(requested, 13)


@pytest.mark.asyncio
async def test_mexc_watches_previous_pair_and_keeps_verified_market_identity():
    pair = "TESTONUSDT"
    called = []

    def respond(request):
        if request.url.path == "/api/v3/myTrades" and request.url.params["symbol"] == pair:
            called.append((request.url.params["symbol"], int(request.url.params["startTime"])))
            return httpx.Response(200, json=[spot_fill("TESTON", trade_id="a9", buyer=False)])
        return httpx.Response(200, json={})

    previous = {"spot_stock_trades": {"TESTON": [], "BTC": []},
                "tokenized_catalog": {"TESTON": {"spot_pair": pair, "underlying": "TEST"},
                                      "BTC": {"name": "stock"}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: T)
        bundle = await client._fetch_stock_bundle([], previous=previous)
    assert called == [(pair, T - 30 * 86400_000 + 1)]
    stocks, *_ = _build_mexc_stock_section({"stock_bundle": bundle}, [], META.get("mexc").meta)
    assert len(stocks.cash_ledger) == 1 and stocks.cash_ledger[0]["type"] == "Sell"
    assert stocks.holdings == [] and bundle["tracked_stock_assets"] == ["TESTON"]


def test_easicoin_stock_bill_requires_verified_listing_and_signed_asset_change(monkeypatch):
    sell = {"token_name": "TESTX", "flow_type": "BALANCE_FLOW_SPOT_SELL", "change": "-1.25",
            "flow_id": "8", "create_time": T}
    bundle = {"spot_stock_bills": [sell, {**sell, "change": "5", "flow_id": "2"},
                                    {**sell, "token_name": "BTC"}, {**sell, "userid": "other"},
                                    {**sell, "flow_type": "BALANCE_FLOW_TRANSFER_IN"}],
              "spot_stock_fills": {"TESTX": [sell]}}
    assert _stock_cash_rows(bundle, META.get("easicoin").meta, "owner") == []
    monkeypatch.setitem(VENUE_STOCK_LISTINGS, "EASICOIN", {"TESTX": ("TEST", "Official fixture")})
    [row] = _stock_cash_rows(bundle, META.get("easicoin").meta, "owner")
    assert (row["type"], row["time_ms"], row["change"]) == ("Sell", T, "-1.25 TESTX")


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["binance", "mexc"])
async def test_first_install_scans_unheld_stock_markets_in_batches(venue, monkeypatch):
    assets = {"AAX": ("AA", "stock"), "BBX": ("BB", "stock"), "CCX": ("CC", "stock")}
    monkeypatch.setitem(VENUE_STOCK_LISTINGS, venue.upper(), assets)
    scans = []

    def respond(request):
        if request.url.path == "/api/v3/myTrades":
            pair = request.url.params["symbol"]
            scans.append(pair)
            rows = [spot_fill("CCX", trade_id=18, buyer=False)] if pair == "CCXUSDT" else []
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        if venue == "binance":
            client = BinanceReadOnlyClient(BinanceCredentials(api_key="k", api_secret="s"), client=http, clock_ms=lambda: T)
            build = lambda bundle: _build_binance_stock_section({"stock_bundle": bundle}, META.get(venue).meta)
        else:
            client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: T)
            build = lambda bundle: _build_mexc_stock_section({"stock_bundle": bundle}, [], META.get(venue).meta)
        first = await client._fetch_stock_bundle([])
        assert set(scans).issuperset({"AAXUSDT", "BBXUSDT"}) and "CCXUSDT" not in scans
        second = await client._fetch_stock_bundle([], previous=first)
    assert second["tracked_stock_assets"] == ["CCX"]
    stocks, *_ = build(second)
    assert not stocks.holdings
    assert [r["change"] for r in stocks.cash_ledger] == ["-0.25 CCX / +22.53 USDT"]


@pytest.mark.asyncio
async def test_binance_equity_second_page_is_display_only():
    rows = [{"symbol": "TEST", "quote": "USDC", "side": "BUY", "orderId": "shared",
             "executionId": f"e{i}", "executionAt": T-1, "qty": "1", "price": "2"} for i in range(101)]

    def respond(request):
        if request.url.path == "/sapi/v1/equity/trade/history" and int(request.url.params["endTime"]) == T:
            return httpx.Response(200, json={"total": 101, "rows": rows[:100] if request.url.params.get("current", "1") == "1" else rows[100:]})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials(api_key="k", api_secret="s"), client=http, clock_ms=lambda: T)
        bundle = await client._fetch_stock_bundle([])
    stocks, *_ = _build_binance_stock_section({"stock_bundle": bundle}, META.get("binance").meta)
    assert len(stocks.cash_ledger) == 101
    assert len(bundle["equity_trades"]) == 100


@pytest.mark.asyncio
async def test_mexc_saturated_window_reads_both_halves(monkeypatch):
    monkeypatch.setitem(VENUE_STOCK_LISTINGS, "MEXC", {"TESTON": ("TEST", "stock")})
    all_fills = [{**spot_fill("TESTON", trade_id=i), "time": T - i} for i in range(1001)]
    intervals = []

    def respond(request):
        if request.url.path == "/api/v3/myTrades":
            l = int(request.url.params["startTime"])
            r = int(request.url.params["endTime"])
            intervals.append((l, r))
            page = [f for f in all_fills if l <= f["time"] <= r][:1000]
            return httpx.Response(200, json=page)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: T)
        bundle = await client._fetch_stock_bundle([])
    assert len(intervals) > 1
    assert len(bundle["spot_flow_trades"]["TESTON"]) == 1001
    assert bundle["stock_trade_checked_ms"]["TESTONUSDT"] == T


@pytest.mark.asyncio
async def test_binance_settled_conversions_and_personal_corporate_actions_follow_native_cursors():
    calls = []
    native = {"underlyingAsset": "AAPL", "underlyingAssetAmount": "3", "tokenizedAsset": "AAPLB",
              "tokenizedAssetAmount": "1", "issuerRequestId": "first", "status": "S",
              "convertType": "MINT", "updatedAt": T}
    action = {"id": 12, "userId": "19", "assetCode": "EQ_AAPL", "eventType": "FORWARD_SPLIT",
              "amount": "2", "dbModifyTime": T}

    def respond(request):
        assert request.method == "GET" and request.url.params["signature"]
        path = request.url.path
        calls.append(path)
        if path.endswith("/tokenized/history"):
            if "lastId" not in request.url.params:
                return httpx.Response(200, json={"rows": [native, {**native, "status": "P", "issuerRequestId": "pending"}],
                                      "hasMore": True, "nextLastId": 123})
            assert request.url.params["lastId"] == "123"
            return httpx.Response(200, json={"rows": [native, {**native, "issuerRequestId": "second", "convertType": "REDEEM"}],
                                             "hasMore": False})
        assert path == "/sapi/v1/equity/corp-action/history"
        if "lastId" not in request.url.params:
            return httpx.Response(200, json={"items": [action], "nextTime": T, "nextId": 12})
        assert request.url.params["lastTime"] == str(T) and request.url.params["lastId"] == "12"
        return httpx.Response(200, json={"items": [action, {**action, "id": 15, "userId": "foreign"},
                                                  {**action, "id": 16, "eventType": "CASH_DIVIDEND", "amount": "0.42"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials(api_key="k", api_secret="s"), client=http, clock_ms=lambda: T)
        warnings = []
        bundle = await client._fetch_equity_receipts(now_ms=T, warnings=warnings)
    assert len(calls) == 4 and warnings == []
    stocks, *financials = _build_binance_stock_section({"uid": 19, "stock_bundle": bundle}, META.get("binance").meta)
    assert [(r["type_zh"], r["change"]) for r in stocks.cash_ledger] == [
        ("股票代币铸造", "+1 AAPLB / -3 AAPL"), ("股票代币赎回", "-1 AAPLB / +3 AAPL"),
        ("拆股", "+2 AAPL"), ("现金分红", "+0.42"),
    ]
    assert len({r["flow_id"] for r in stocks.cash_ledger}) == 4
    assert stocks.holdings == [] and all(v == 0 for v in financials)
