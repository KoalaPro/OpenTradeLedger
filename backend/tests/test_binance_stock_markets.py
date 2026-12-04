import httpx
import pytest

from opentradeledger.adapters.binance.accounting import _build_binance_stock_section
from opentradeledger.adapters.binance.client import BinanceReadOnlyClient, binance_stock_catalog
from opentradeledger.adapters.binance.hk_stocks import DAY, HK, fetch_hk_equities
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.adapters.registry import build_default_registry

NOW = 1796328000456
META = build_default_registry().get("binance").meta
FILL = {"symbol": "00700", "executionId": "exec-1", "orderId": "o1", "executionAt": NOW - 3000,
        "side": "BUY", "quote": "USDC", "qty": "100", "price": "320", "total": "32000",
        "fee": "57", "fillFxRate": "8"}
MINT = {"id": 7382910000000000000, "underlyingSymbol": "00700", "tokenizedAsset": "TENCENTB",
        "underlyingAssetAmount": "10", "tokenizedAssetAmount": "10", "fee": "0.10", "netAmount": "9.90",
        "convertType": "MINT", "status": "S", "updatedAt": NOW - 2000, "createdAt": NOW - 2500}
QUOTE = {"symbol": "00700", "bidPrice": "328", "askPrice": "329"}
RATE = {"currency": "HKD", "quoteAsset": "USDC", "fxRate": "8"}


@pytest.mark.asyncio
async def test_live_sources_auth_market_currencies_and_conversion_cursor():
    calls = []
    second = {**MINT, "id": MINT["id"] - 1, "status": "F"}
    catalog = [{"assetCode": "HKTESTB", "underlyingEquitySymbol": "03968", "assetName": "HK stock token"}]
    with_balance = [{"asset": "HKTESTB", "free": "2", "locked": "1"}]

    def respond(req):
        path, p = req.url.path, req.url.params
        if path.startswith(HK):
            assert req.method == "GET" and req.headers["X-MBX-APIKEY"] == "key"
            assert ("signature" in p) == (path.endswith("/history"))
            calls.append((path, dict(p)))
        if path == HK + "/trade/history":
            rows = [FILL] if int(p["startTime"]) <= FILL["executionAt"] <= int(p["endTime"]) else []
            return httpx.Response(200, json={"rows": rows, "total": len(rows)})
        if path == HK + "/tokenized/history":
            assert p["limit"] == "100" and "lastId" not in p
            if int(p["endTime"]) < MINT["updatedAt"]:
                result = {"rows": [], "hasMore": False}
            elif "fromId" in p:
                assert p["fromId"] == str(MINT["id"])
                result = {"rows": [second], "hasMore": False}
            else:
                result = {"rows": [MINT], "hasMore": True, "nextLastId": MINT["id"]}
            return httpx.Response(200, json=result)
        if path == HK + "/market/quote":
            assert p["symbol"] == "00700"
            return httpx.Response(200, json=[QUOTE])
        if path == HK + "/fx/rate":
            assert "timestamp" in p
            return httpx.Response(200, json=[RATE])
        if path == HK + "/market/tokenized-assets":
            return httpx.Response(200, json=catalog)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials(api_key="key", api_secret="secret"), client=http, clock_ms=lambda: NOW)
        bundle = await client._fetch_stock_bundle(with_balance, account_uid="1")
    assert all(any(path == HK + endpoint for path, _ in calls) for endpoint in (
        "/trade/history", "/tokenized/history", "/market/quote", "/fx/rate", "/market/tokenized-assets"))
    by_asset = binance_stock_catalog(bundle["tokenized_assets"])
    assert {key: (item["stock_market"], item["underlying"]) for key, item in by_asset.items()} == {
        "HKTESTB": ("HK", "03968"), "TENCENTB": ("HK", "00700")}
    # Identical ticker and execution ID on the other equity namespace.
    bundle["equity_flow_trades"] = [{**FILL, "price": "20", "total": "2000"}]
    stocks, spot_value, extra_equity, net_pnl = _build_binance_stock_section({
        "stock_bundle": bundle, "wallet_balances": [{"walletName": "Funding", "balance": "4250"}],
        "spot_balances": with_balance, "spot_tickers": {"HKTESTB": "10"},
    }, META)
    shares, token = stocks.holdings
    assert (shares["symbol"], shares["shares"], shares["stock_market"], shares["position_source"]) == ("00700", 90, "HK", "reconstructed")
    assert (shares["avg_cost_native"], shares["avg_cost_usd"], shares["current_price_native"], shares["current_price_usd"]) == (320, 40, 328, 41)
    assert (shares["market_value_usd"], shares["pnl_usd"], shares["pnl_pct"]) == (3690, 90, 2.5)
    assert (token["symbol"], token["stock_market"], token["shares"], token["market_value_usd"]) == ("HKTESTB", "HK", 3, 30)
    assert token["avg_cost_usd"] is None and token["pnl_usd"] is None
    assert (spot_value, extra_equity, net_pnl, stocks.equity_usd) == (30, 0, 0, 3720)
    flows = {r["type"] + r["stock_market"]: r for r in stocks.cash_ledger}
    hk = flows["BuyHK"]
    assert (hk["change"], hk["fee_detail"], hk["settlement_currency"], hk["settlement_fx_rate"]) == (
        "+100 00700 / -32000 HKD", "57 HKD", "USDC", "8")
    assert flows["BuyUS"]["flow_id"] != hk["flow_id"] and flows["BuyUS"]["change"].endswith("2000.00 USDC")
    assert flows["MintHK"]["change"] == "+9.9 TENCENTB / -10 00700"
    assert flows["MintHK"]["fee_detail"] == "0.1 TENCENTB" and len(stocks.cash_ledger) == 3


@pytest.mark.asyncio
async def test_failed_history_does_not_infer_open_shares_or_advance_checkpoint():
    old = {**FILL, "executionId": "old", "executionAt": NOW - 45 * DAY}
    previous = {"checked_ms": NOW - 200, "trades": [old], "conversions": []}
    calls = []
    async def read(path, params=(), **kwargs):
        calls.append(path)
        if path.endswith("/trade/history"):
            return {"rows": [FILL], "total": 1}
        if path.endswith("/tokenized/history"):
            return {"rows": [MINT], "hasMore": True, "nextLastId": MINT["id"]}
        pytest.fail("Partial activity must not be used to fetch position quotes")
    warnings = []
    bundle = await fetch_hk_equities(read, NOW, previous, warnings)
    assert bundle["checked_ms"] == NOW - 200 and not bundle["history_complete"]
    assert len(bundle["trades"]) == 2 and len(bundle["conversions"]) == 1 and warnings
    stocks = _build_binance_stock_section({"stock_bundle": {"hk_equity": bundle}}, META)[0]
    assert not stocks.holdings and len(stocks.cash_ledger) == 3


def test_redeemed_shares_without_cost_or_fx_and_no_duplicate_valuation():
    redeem = {**MINT, "convertType": "REDEEM", "netAmount": None}
    full = {"trades": [], "conversions": [redeem], "history_complete": True, "quotes": {"00700": QUOTE}, "fx": []}
    stocks, *financial = _build_binance_stock_section({"stock_bundle": {"hk_equity": full}}, META)
    [held] = stocks.holdings
    assert held["shares"] == 10 and held["current_price_native"] == 328
    assert all(held[k] is None for k in ["avg_cost_native", "avg_cost_usd", "market_value_usd", "current_price_usd", "pnl_usd"])
    assert stocks.cash_ledger[0]["change"] == "-10.1 TENCENTB / +10 00700"
    assert all(v == 0 for v in financial)
    full.update(trades=[{**FILL, "side": "SELL", "executionAt": NOW}])
    assert not _build_binance_stock_section({"stock_bundle": {"hk_equity": full}}, META)[0].holdings


def test_verified_legacy_hk_directory_and_successful_wallet_convert_only():
    old = {"assetCode": "NEWHKB", "assetName": "Stock (bStocks) - HK 00700", "underlyingEquitySymbol": "00700"}
    catalog = binance_stock_catalog([old, {**old, "assetCode": "OTHERB", "underlyingEquitySymbol": "TEST"}])
    assert catalog["NEWHKB"]["stock_market"] == "HK" and "stock_market" not in catalog["OTHERB"]
    raw = {"orderId": "12", "orderStatus": "SUCCESS", "createTime": NOW, "fromAsset": "BNB",
           "fromAmount": "2", "toAsset": "NEWHKB", "toAmount": "4"}
    receipts = [raw, raw, {**raw, "orderStatus": "PROCESS", "orderId": "13"},
                {**raw, "orderId": "14", "fromAsset": "NEWHKB", "toAsset": "USDC"}]
    stocks, *financial = _build_binance_stock_section(
        {"stock_bundle": {"tokenized_assets": [old]}}, META,
        [{"cf_type": "CONVERT", "raw": row} for row in receipts])
    assert [(r["stock_market"], r["change"]) for r in stocks.cash_ledger] == [
        ("HK", "+4 NEWHKB / -2 BNB"), ("HK", "-2 NEWHKB / +4.00 USDC")]
    assert len(stocks.holdings) == 0 and all(v == 0 for v in financial)


def test_native_values_without_fx_and_ambiguous_share_movements():
    hk = {"trades": [FILL], "history_complete": True, "quotes": {"00700": QUOTE}}
    live = {"uid": "19", "stock_bundle": {"hk_equity": hk}}
    [row] = _build_binance_stock_section(live, META)[0].holdings
    assert (row["market_value_native"], row["pnl_native"], row["market_value_usd"], row["pnl_usd"]) == (32800, 800, None, None)
    action = {"userId": "19", "assetCode": "EQ_00700", "eventType": "FORWARD_SPLIT", "amount": "100"}
    live["stock_bundle"]["corporate_actions"] = [action]
    assert not _build_binance_stock_section(live, META)[0].holdings
    live["stock_bundle"]["corporate_actions"] = [{**action, "eventType": "CASH_DIVIDEND"}]
    assert _build_binance_stock_section(live, META)[0].holdings == [row]


@pytest.mark.asyncio
async def test_new_hk_spot_fill_discovered_from_successful_conversion_when_directory_unavailable():
    token = "NEWLISTB"
    receipt = {**MINT, "tokenizedAsset": token, "convertType": "REDEEM"}
    spot = {"symbol": token + "USDT", "isBuyer": False, "id": 7, "time": NOW, "qty": "3",
            "price": "20", "quoteQty": "60", "commission": "0.06", "commissionAsset": "USDT"}
    def respond(req):
        path, p = req.url.path, req.url.params
        if path == HK + "/trade/history":
            return httpx.Response(200, json={"total": 0, "rows": []})
        if path == HK + "/tokenized/history":
            batch = [receipt] if int(p["startTime"]) <= receipt["updatedAt"] <= int(p["endTime"]) else []
            return httpx.Response(200, json={"rows": batch, "hasMore": False})
        if path == HK + "/market/tokenized-assets":
            return httpx.Response(400, json={"code": -2015, "msg": "unavailable"})
        if path == "/api/v3/myTrades" and p.get("symbol") == token + "USDT":
            return httpx.Response(200, json=[spot])
        return httpx.Response(200, json=[])
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials(api_key="a", api_secret="b"), client=http, clock_ms=lambda: NOW)
        previous = {"account_uid": "someone-else", "hk_equity": {"trades": [FILL], "checked_ms": NOW}}
        snap = await client._fetch_stock_bundle([{"asset": token, "free": "1"}], previous=previous, account_uid="mine")
    assert not snap["hk_equity"]["trades"]
    stocks = _build_binance_stock_section({"stock_bundle": snap}, META)[0]
    [sell] = [row for row in stocks.cash_ledger if row["type"] == "Sell"]
    assert (sell["stock_market"], sell["symbol"], sell["change"], sell["fee_detail"]) == (
        "HK", token, "-3 NEWLISTB / +60.00 USDT", "0.06 USDT")


@pytest.mark.asyncio
async def test_equity_pages_replay_without_duplicating_old_positions():
    all_rows = [{**FILL, "executionId": str(i), "qty": "1", "total": "320"} for i in range(101)]
    before = {**FILL, "executionId": "older", "qty": "20", "executionAt": NOW - 3 * DAY}
    previous = {"checked_ms": NOW - 10, "trades": [before], "conversions": []}
    pages = []
    async def read(path, params=(), **kwargs):
        if path == HK + "/trade/history":
            p = dict(params)["current"]
            pages.append(p)
            return {"rows": all_rows[(p - 1) * 100:p * 100], "page": p, "total": 101}
        if path == HK + "/tokenized/history":
            return {"rows": [], "hasMore": False}
        return []
    first = await fetch_hk_equities(read, NOW, previous, [])
    second = await fetch_hk_equities(read, NOW + 1000, first, [])
    assert pages == [1, 2, 1, 2] and len(second["trades"]) == 102 and second["history_complete"]
    stocks = _build_binance_stock_section({"stock_bundle": {"hk_equity": second}}, META)[0]
    assert stocks.holdings[0]["shares"] == 121 and len(stocks.cash_ledger) == 102


def test_hk_fees_deduplicate_and_stay_separate_from_funding_equity(tmp_path):
    from opentradeledger.adapters.binance.accounting import build_binance_venue_ledger
    from opentradeledger.core.store import LedgerStore

    no_fx = {**FILL, "executionId": "exec-2", "fillFxRate": None, "fee": "11.25"}
    hk = {"trades": [FILL, no_fx], "conversions": [MINT], "history_complete": True,
          "quotes": {"00700": QUOTE}, "fx": [RATE]}
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    live = {"uid": "1", "wallet_balances": [{"walletName": "Funding", "balance": "10000"}]}
    scope.set_kv("live_bundle", live)
    before = build_binance_venue_ledger(store, META, journals={}, now_s=NOW / 1000)
    live["stock_bundle"] = {"hk_equity": hk}
    scope.set_kv("live_bundle", live)
    after = build_binance_venue_ledger(store, META, journals={}, now_s=NOW / 1000)
    assert after.stocks.equity_usd == 190 * 41
    assert after.exchange_card["equity_usd"] == before.exchange_card["equity_usd"] == 10000
    assert after.exchange_card["net_principal_usd"] == before.exchange_card["net_principal_usd"]
    assert after.stocks.non_perp_fees_usd == 7.125
    assert after.stocks.non_perp_fee_unconverted == {"HKD": 11.25, "TENCENTB": 0.1}
    # Duplicate executions/conversions in an imported bundle cannot repeat a charge.
    hk["trades"].append(FILL)
    hk["conversions"].append(MINT)
    repeat = _build_binance_stock_section(live, META)[0]
    assert repeat.non_perp_fees_usd == 7.125 and repeat.non_perp_fee_unconverted == after.stocks.non_perp_fee_unconverted
    assert len(repeat.cash_ledger) == 3 and repeat.equity_usd == after.stocks.equity_usd
