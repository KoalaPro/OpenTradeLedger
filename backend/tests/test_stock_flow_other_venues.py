"""Private spot fills, including sold-out symbols, through sync, persistence and the ledger."""
from __future__ import annotations

import json
from copy import deepcopy
from importlib import import_module
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bingx.client import BingxReadOnlyClient
from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
from opentradeledger.adapters.htx.client import HtxReadOnlyClient
from opentradeledger.adapters.hyperliquid.client import hyperliquid_stock_pairs
from opentradeledger.adapters.kucoin.client import KucoinReadOnlyClient
from opentradeledger.adapters.okx.client import OkxReadOnlyClient
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_790_000_000_000


def reply(venue, path, q):
    if venue == "okx":
        if path == "/api/v5/account/balance":
            return {"code": "0", "data": [{"totalEq": "0", "details": []}]}
        if path != "/api/v5/trade/fills-history" or q.get("instType") != "SPOT":
            return {"code": "0", "data": []}
        fill = {"instType": "SPOT", "instId": "XNVDA-USDT", "tradeId": "3", "billId": "4", "fillTime": NOW,
                "side": "sell", "fillSz": "2", "fillPx": "101", "fee": "-0.02", "feeCcy": "USDT"}
        return {"code": "0", "data": [fill, {**fill, "instType": "SWAP", "billId": "12"}, {**fill, "instId": "FAKE-USDT"}]}
    if venue == "bybit":
        assert path == "/v5/execution/list" and q["category"] == "spot"
        fill = {"symbol": "NVDAXUSDT", "execId": "3", "execTime": NOW, "side": "Sell", "execType": "Trade",
                "execQty": "2", "execValue": "202", "execPrice": "101", "execFee": ".02", "feeCurrency": "USDT"}
        return {"retCode": 0, "result": {"category": "spot", "list": [fill, {**fill, "symbol": "FAKEXUSDT"},
                                                                   {**fill, "execType": "Funding", "execId": "19"}]}}
    if venue == "kucoin":
        if path == "/api/v1/hf/accounts/ledgers":
            assert q["bizType"] == "TRADE_EXCHANGE"
            data = [{"context": '{"symbol":"NVDAX-USDT"}'}, {"context": '{"symbol":"FAKEX-USDT"}'}]
        else:
            assert path == "/api/v1/hf/fills" and q["symbol"] == "NVDAX-USDT"
            fill = {"symbol": "NVDAX-USDT", "tradeId": 3, "id": 4, "createdAt": NOW, "side": "sell",
                    "tradeType": "TRADE", "size": "2", "funds": "202", "fee": ".02", "feeCurrency": "USDT"}
            data = {"items": [fill, {**fill, "tradeType": "MARGIN_TRADE", "id": 19}], "lastId": 4}
        return {"code": "200000", "data": data}
    if venue == "bingx":
        if path.endswith("/openOrders"):
            data = {"orders": []}
        elif path.endswith("/historyOrders"):
            data = {"orders": [{"symbol": "NVDAX-USDT"}, {"symbol": "FAKEX-USDT"}], "total": 2}
        else:
            assert path.endswith("/myTrades") and q["symbol"] == "NVDAX-USDT"
            fill = {"symbol": "NVDAX-USDT", "id": 4, "isBuyer": False, "time": NOW, "qty": "2",
                    "quoteQty": "202", "commission": ".02", "commissionAsset": "USDT"}
            data = {"fills": [fill, {**fill, "symbol": "FAKEX-USDT"}, {**fill, "isBuyer": None, "id": 18}]}
        return {"code": 0, "data": data}
    if path.endswith("/openOrders"):
        rows = []
    elif path == "/v1/order/history":
        rows = [{"symbol": "nvdausdt"}, {"symbol": "fakeusdt"}]
    else:
        assert path == "/v1/order/matchresults" and q["symbol"] == "nvdausdt"
        fill = {"symbol": "nvdausdt", "source": "spot-web", "id": 4, "type": "sell-limit", "created-at": NOW,
                "filled-amount": "2", "price": "101", "filled-fees": ".02", "fee-currency": "usdt"}
        rows = [fill, {**fill, "source": "margin-api", "id": 22}]
    return {"status": "ok", "data": rows}


def ledger(store, venue):
    return build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=NOW // 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "client_type", "symbol"), [
    ("okx", OkxReadOnlyClient, "XNVDA"), ("bybit", BybitReadOnlyClient, "NVDAX"),
    ("kucoin", KucoinReadOnlyClient, "NVDAX"), ("bingx", BingxReadOnlyClient, "NVDAX"),
    ("htx", HtxReadOnlyClient, "NVDA"),
])
async def test_sold_out_stock_fills_reach_ledger_without_changing_principal_or_contracts(tmp_path, venue, client_type, symbol):
    stock_routes = []
    def serve(request):
        assert request.method == "GET"
        stock_routes.append(request.url.path)
        return httpx.Response(200, json=reply(venue, request.url.path, request.url.params))

    store = LedgerStore(tmp_path)
    sync = getattr(import_module(f"opentradeledger.adapters.{venue}.sync"), f"sync_{venue}_venue")
    snapshot = {"warnings": [], "spot_accounts": [], "spot_balances": [], "balances": [], "wallet": {},
                "positions": [], "fills": [], "futures_overview": {}, "swap_balances": [], "swap_accounts": []}
    store.upsert_plugin_snapshot(venue, snapshot)
    before = ledger(store, venue)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        kwargs = {"api_key": "local", "api_secret": "local", "client": http}
        if venue in {"okx", "kucoin"}:
            kwargs["passphrase"] = "local"
        if venue != "okx":
            kwargs["clock_ms"] = lambda: NOW
        if venue == "bybit":
            kwargs["max_windows"] = 1
        client = client_type(**kwargs)
        if venue != "okx":
            client.fetch_full_snapshot = AsyncMock(side_effect=lambda **_: deepcopy(snapshot))
        for tick in (0, 1):
            outcome = await sync(client, store, now_s=NOW // 1000 + tick)
            assert not any(w.startswith("stock_fills:") for w in outcome.warnings)
    assert stock_routes
    after = ledger(store, venue)
    [flow] = after.stocks.cash_ledger
    assert (flow["time_ms"], flow["type"], flow["symbol"], flow["change"], flow["fee_detail"]) == (
        NOW, "Sell", symbol, f"-2 {symbol} / +202.00 USDT", "0.02 USDT")
    assert after.stocks.holdings == before.stocks.holdings == []
    assert after.trades == before.trades == []
    assert after.exchange_card["net_principal_usd"] == before.exchange_card["net_principal_usd"]


@pytest.mark.asyncio
async def test_okx_partial_pages_commit_and_retry_from_prior_success(tmp_path):
    store = LedgerStore(tmp_path)
    from opentradeledger.adapters.okx.sync import sync_okx_venue
    fail = True
    calls = []
    def serve(request):
        if request.url.path != "/api/v5/trade/fills-history" or request.url.params.get("instType") != "SPOT":
            return httpx.Response(200, json=reply("okx", request.url.path, request.url.params))
        after = request.url.params.get("after")
        calls.append(after)
        if after == "11" and fail:
            return httpx.Response(503)
        number = "11" if not after else "10"
        fill = {"instType": "SPOT", "instId": "XNVDA-USDT", "billId": number, "ts": NOW,
                "side": "buy", "fillSz": "1", "fillPx": "101"}
        return httpx.Response(200, json={"code": "0", "data": [] if after == "10" else [fill]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        client = OkxReadOnlyClient(api_key="test", api_secret="test", passphrase="test", client=http, page_limit=1)
        result = await sync_okx_venue(client, store, now_s=NOW // 1000)
        assert any(w.startswith("stock_fills:") for w in result.warnings)
        assert store.venue_scope("okx").get_kv("snapshot")["_stock_fills_checked_ms"] == 0
        assert len(ledger(store, "okx").stocks.cash_ledger) == 1
        fail = False
        await sync_okx_venue(client, store, now_s=NOW // 1000 + 1)
    assert calls == [None, "11", None, "11", "10"]
    flows = ledger(store, "okx").stocks.cash_ledger
    assert len({r["flow_id"] for r in flows}) == len(flows) == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_hyperliquid_spot_history_uses_mainnet_token_and_actual_market_index(tmp_path, legacy):
    store = LedgerStore(tmp_path)
    universe = [{"tokens": [847, 0], "name": "@802", "index": 802},
                {"tokens": [918, 0], "name": "@999", "index": 999}]
    metadata = {"universe": universe, "tokens": [
        {"index": 847, "name": "QQQX"}, {"index": 918, "name": "QQQX"}, {"index": 0, "name": "USDC"}]}
    fill = {"coin": "@802", "tid": 1, "time": NOW, "side": "B", "px": "500", "sz": "1",
            "fee": ".002", "feeToken": "USDC", "dir": "Buy"}
    snap = {"spot": {"balances": []}, "fills": [fill, {**fill, "tid": 2, "coin": "@999"},
            {**fill, "tid": 3, "coin": "xyz:QQQX", "dir": "Open Long"}]}
    if legacy:
        snap["spot_markets"] = {"847": {"pair": "@802", "asset": "QQQX", "quote_asset": "USDC"},
                                "918": {"pair": "@999", "asset": "QQQX", "quote_asset": "USDC"}}
    else:
        snap["stock_pairs"] = hyperliquid_stock_pairs(metadata)
    store.upsert_plugin_snapshot("hyperliquid", snap)
    [row] = ledger(store, "hyperliquid").stocks.cash_ledger
    assert (row["symbol"], row["type"], row["change"]) == ("QQQX", "Buy", "+1 QQQX / -500.00 USDC")


@pytest.mark.asyncio
async def test_hyperliquid_delisted_market_keeps_fill_without_balance_or_price(tmp_path):
    from opentradeledger.adapters.hyperliquid.client import HyperliquidReadOnlyClient
    from opentradeledger.adapters.hyperliquid.sync import sync_hyperliquid_venue

    meta = {"tokens": [{"index": 847, "name": "QQQX"}, {"index": 0, "name": "USDC"}],
            "universe": [{"tokens": [847, 0], "name": "@802", "index": 802}]}
    def serve(request):
        kind = json.loads(request.content)["type"]
        return httpx.Response(200, json={
            "clearinghouseState": {"marginSummary": {"accountValue": "20"}},
            "spotClearinghouseState": {"balances": []}, "spotMetaAndAssetCtxs": [meta, []],
            "allMids": {}, "userFills": [{"coin": "@802", "time": NOW, "tid": 372, "side": "A",
                                          "px": "500", "sz": "1", "dir": "Sell"}],
        }.get(kind, []))

    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        client = HyperliquidReadOnlyClient(wallet_address="0x" + "1" * 40, client=http)
        await sync_hyperliquid_venue(client, store, now_s=NOW // 1000)
        meta["universe"].clear()
        await sync_hyperliquid_venue(client, store, now_s=NOW // 1000 + 10)
    history = ledger(store, "hyperliquid")
    assert not history.stocks.holdings
    assert [row["change"] for row in history.stocks.cash_ledger] == ["-1 QQQX / +500.00 USDC"]


@pytest.mark.asyncio
@pytest.mark.parametrize("single_millisecond", [False, True])
async def test_bingx_discovers_sold_out_equities_across_saturated_order_windows(single_millisecond):
    from opentradeledger.adapters.stock_fill_sync import read_stock_fills

    start = NOW - 3
    if single_millisecond:
        times = [start + 1] * 10_001 + [start, NOW]
    else:
        times = [start + 1] * 5001 + [start + 2] * 5000 + [start, NOW]
    orders = [{"symbol": "BTC-USDT", "time": ts, "orderId": i} for i, ts in enumerate(times, 1)]
    orders[0]["symbol"], orders[-1]["symbol"], orders[-2]["symbol"] = "AAPLX-USDT", "NVDAX-USDT", "SPYX-USDT"
    queried = set()
    def serve(request):
        q = request.url.params
        if request.url.path.endswith("/openOrders"):
            result = {"orders": []}
        elif request.url.path.endswith("/historyOrders"):
            lo, hi = int(q["startTime"]), int(q["endTime"])
            queried.add((lo, hi))
            selected = [r for r in orders if lo <= r["time"] <= hi]
            page = int(q["pageIndex"])
            result = {"orders": selected[(page-1)*100:page*100], "total": len(selected)}
        else:
            assert request.url.path.endswith("/myTrades")
            result = {"fills": [{"symbol": q["symbol"], "id": 9, "time": start + 1, "isBuyer": False,
                                 "qty": "1", "price": "100"}]}
        return httpx.Response(200, json={"code": 0, "data": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        client = BingxReadOnlyClient(api_key="sample", api_secret="sample", client=http, clock_ms=lambda: NOW)
        snapshot = {}
        complete = await read_stock_fills(client, snapshot, start)
    assert {(start, start+1), (start+2, NOW)} <= queried
    assert {row["symbol"] for row in snapshot["stock_fills"]} == {"AAPLX", "NVDAX", "SPYX"}
    assert complete is not single_millisecond
    if single_millisecond:
        assert str(start + 1) in snapshot["warnings"][0]
