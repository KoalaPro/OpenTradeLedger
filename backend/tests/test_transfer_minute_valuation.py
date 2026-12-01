"""Identical archived transfers must keep the same USD basis across market moves."""

from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.binance.sync import sync_binance_venue
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.adapters.okx.client import OkxReadOnlyClient
from opentradeledger.adapters.okx.sync import sync_okx_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

FLOW_MS = 1_700_000_000_000
CANDLE_MS = FLOW_MS // 60_000 * 60_000 - 60_000
NOW_S = FLOW_MS // 1000 + 86_400


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["binance", "okx"])
async def test_upgrade_prices_archived_flow_after_retry_and_pins_only_a_closed_minute(tmp_path, venue):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope(venue)
    state = {"live": "2000", "good": False, "requests": 0}

    def respond(request):
        state["requests"] += 1
        assert request.method == "GET" and not any("api-key" in k.lower() or "access-key" in k.lower() for k in request.headers)
        q = request.url.params
        if venue == "binance":
            assert request.url.path == "/api/v3/klines" and q["symbol"] == "ETHUSDT"
            assert int(q["startTime"]) == CANDLE_MS and int(q["endTime"]) == CANDLE_MS + 59_999
            assert q["interval"] == "1m"
            candle_start = CANDLE_MS if state["good"] else CANDLE_MS + 60_000
            payload = [[candle_start, "1500", "1700", "1400", "1600", "1", candle_start + 59_999]]
        else:
            assert request.url.path == "/api/v5/market/history-candles" and q["instId"] == "ETH-USDT"
            assert CANDLE_MS < int(q["after"]) <= CANDLE_MS + 60_000 and q["bar"] == "1m"
            payload = {"code": "0", "data": [[str(CANDLE_MS), "1500", "1700", "1400", "1600", "1", "1", "1",
                                              "1" if state["good"] else "0"]]}
        return httpx.Response(200, json=payload)

    def card():
        return build_default_registry().get(venue).build_venue_ledger(
            store, journals={}, now_s=NOW_S,
        ).exchange_card

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        if venue == "binance":
            scope.upsert_records("cashflows", [
                {"cf_key": "sample", "cf_type": "DEPOSIT", "amount": "0.1", "asset": "ETH", "time_ms": FLOW_MS},
            ], key_fn=lambda r: r["cf_key"], ts_fn=lambda r: r["time_ms"])
            client = BinanceReadOnlyClient(BinanceCredentials("test", "test"), client=http)
            client.fetch_live_overview_bundle = AsyncMock(side_effect=lambda: {
                "uid": "sample", "wallet_balances": [{"walletName": "Spot", "balance": "400"}],
                "spot_tickers": {"ETH": state["live"]},
            })
            client.fetch_um_income = AsyncMock(return_value=[])
            client.fetch_cashflows = AsyncMock(return_value=[])
            client.fetch_c2c_history = AsyncMock(return_value=([], []))
            client.fetch_bnb_daily_prices = AsyncMock(return_value={})
            sync = sync_binance_venue
        else:
            store.upsert_plugin_snapshot("okx", {"deposits": [
                {"ts": str(FLOW_MS), "ccy": "ETH", "amt": "0.1", "state": "2", "depId": "sample"},
            ]})
            client = OkxReadOnlyClient(api_key="test", api_secret="test", passphrase="test", client=http)
            client.fetch_full_snapshot = AsyncMock(side_effect=lambda **kw: {
                "balances": [{"totalEq": "400", "details": []}], "funding": [], "tickers": {"ETH": state["live"]},
            })
            sync = sync_okx_venue

        await sync(client, store, now_s=NOW_S)
        assert card()["net_principal_incomplete"] and card()["net_principal_usd"] == 0
        state["good"] = True
        await sync(client, store, now_s=NOW_S + 3601)
        assert card()["net_principal_incomplete"] is False
        assert card()["net_principal_usd"] == 160
        state["live"] = "3000"
        await sync(client, store, now_s=NOW_S + 7201)
        assert card()["net_principal_usd"] == 160
        assert state["requests"] == 2


@pytest.mark.asyncio
async def test_candle_retries_have_bounded_work_and_never_revalue_a_saved_basis(tmp_path):
    from decimal import Decimal
    from opentradeledger.adapters.transfer_valuation import PRICE_KEY, transfer_usd, update_transfer_prices

    scope = LedgerStore(tmp_path).venue_scope("okx")
    points = [("ETH", FLOW_MS - i * 60_000) for i in range(16)]
    points.extend([("ETH", FLOW_MS + 1), ("USD", 0), ("ETH", 0)])
    attempts = []

    async def missing(coin, opened):
        attempts.append(opened)
        return None

    await update_transfer_prices(scope, points, missing, NOW_S)
    assert len(attempts) == 12
    await update_transfer_prices(scope, points, missing, NOW_S + 1)
    assert len(attempts) == len(set(attempts)) == 16
    await update_transfer_prices(scope, points, missing, NOW_S + 2)
    assert len(attempts) == 16

    async def price(coin, opened):
        return "2400"

    await update_transfer_prices(scope, points, price, NOW_S + 3600)
    await update_transfer_prices(scope, points, price, NOW_S + 3601)
    saved = scope.get_kv(PRICE_KEY)
    assert len(saved) == 16
    assert transfer_usd("ETH", Decimal("0.1"), FLOW_MS / 1000, saved) == 240
    assert transfer_usd("USD", Decimal("0.1"), 0, saved) == Decimal("0.1")
    assert transfer_usd("ETH", Decimal("0.1"), None, saved) is None
    await update_transfer_prices(scope, points, missing, NOW_S + 7200)
    assert len(attempts) == 16
