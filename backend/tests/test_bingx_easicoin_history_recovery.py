import time

import httpx
import pytest

from opentradeledger.adapters.bingx.client import BingxReadOnlyClient
from opentradeledger.adapters.compat_creds import EasiCoinCredentials
from opentradeledger.adapters.easicoin.client import EasiCoinReadOnlyClient
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore


def card(venue, store):
    adapter = build_default_registry().get(venue)
    return adapter.build_venue_ledger(store, journals={}, now_s=time.time()).exchange_card


@pytest.mark.asyncio
async def test_bingx_old_deposit_gets_only_previous_closed_minute_and_stays_fixed(tmp_path):
    now = int(time.time())
    event = (now - 8 * 86400) * 1000
    minute = event // 60_000 * 60_000 - 60_000
    flow = {"txId": "d", "insertTime": event, "coin": "ETH", "amount": "0.5", "status": 6}
    state = {"quote": 2400, "candle": False, "requests": 0}

    def handler(req):
        path = req.url.path
        if path.endswith("/his/v1/kline"):
            assert "signature" not in req.url.params and "X-BX-APIKEY" not in req.headers
            assert req.url.params["symbol"] == "ETH-USDT" and req.url.params["interval"] == "1m"
            assert int(req.url.params["startTime"]) == minute
            state["requests"] += 1
            ts = minute if state["candle"] else minute + 60_000
            data = [[ts, "1950", "2100", "1900", "2000", "3", ts + 59_999, "6000"]]
        elif path.endswith("/user/balance"):
            data = [{"asset": "USDT", "equity": "1020"}]
        elif path.endswith("/ticker/price"):
            data = [{"symbol": "ETH-USDT", "price": state["quote"]}]
        elif path.endswith("/deposit/hisrec"):
            data = [flow] if int(req.url.params["startTime"]) <= event <= int(req.url.params["endTime"]) else []
        else:
            data = []
        return httpx.Response(200, json={"code": 0, "data": data})

    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bingx", {"deposits": [flow], "tickers": {"ETH": 2400}})
    assert card("bingx", store)["net_principal_usd"] == 0
    assert card("bingx", store)["net_principal_incomplete"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http, clock_ms=lambda: now * 1000)
        adapter = build_default_registry().get("bingx")
        await adapter.sync_venue(client, store, now_s=now)
        assert card("bingx", store)["net_principal_incomplete"]
        state["candle"] = True
        await adapter.sync_venue(client, store, now_s=now + 3601)
        state["quote"] = 3100
        await adapter.sync_venue(client, store, now_s=now + 7202)
    out = card("bingx", store)
    assert state["requests"] == 2
    assert (out["net_principal_usd"], out["net_pnl_usd"], out["net_principal_incomplete"]) == (1000, 20, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["orders_denied", "closed_cursor", "closed_shape", "empty_with_cursor"])
async def test_easicoin_history_gap_forces_full_repair(tmp_path, mode):
    now = int(time.time())
    old = now - 30 * 86400
    state = {"broken": True}
    closes = [{"order_id": k, "created_at": ts, "symbol": "ETHUSDT", "closed_pnl": "1"}
              for k, ts in [("new", old), ("old", old - 10)]]

    def handler(req):
        path = req.url.path
        if path.endswith("/userid"):
            data = {"userid": "fixture"}
        elif path.endswith("/account/balance"):
            data = {"list": [{"coin": "USDT", "equity": 100}]}
        elif path.endswith("/closed-pnl"):
            if state["broken"] and mode == "closed_shape":
                data = {"wrong": []}
            elif state["broken"] and mode == "empty_with_cursor":
                data = {"list": [], "next_page_cursor": "next", "total": 2}
            elif req.url.params.get("cursor") and (not state["broken"] or mode != "closed_cursor"):
                data = {"list": [closes[1]], "next_page_cursor": ""}
            else:
                data = {"list": [closes[0]], "next_page_cursor": "next"}
        elif path.endswith("/trade/orders") and state["broken"] and mode == "orders_denied":
            return httpx.Response(403, json={"code": 403})
        else:
            data = {"list": []}
        return httpx.Response(200, json={"code": 0, "data": data})

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("easicoin")
    adapter = build_default_registry().get("easicoin")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EasiCoinReadOnlyClient(EasiCoinCredentials("k", "s"), client=http, clock_ms=lambda: now * 1000)
        first = await adapter.sync_venue(client, store, now_s=now)
        assert first.warnings and not scope.get_kv("backfill_completed")
        assert card("easicoin", store)["trade_history_incomplete"]
        state["broken"] = False
        recovered = await adapter.sync_venue(client, store, now_s=now + 60)
        assert not recovered.warnings and scope.get_kv("backfill_completed")
        assert not card("easicoin", store)["trade_history_incomplete"]
        assert scope.count_records("closed_pnl") == 2


def test_easicoin_partial_transfer_does_not_book_missing_withdrawal_as_a_loss(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("easicoin")
    scope.set_kv("live_bundle", {"userid": "fixture", "futures_balances": [{"coin": "USDT", "equity": "920"}],
                                 "_warnings": ["transfers: incomplete page 1"]})
    scope.upsert_records("transfers", [{"id": "d", "type": "deposit", "coin": "USDT", "amount": "1000",
                                        "time": 1750000000, "transfer_status": "1"}],
                         key_fn=lambda row: row["id"], ts_fn=lambda row: row["time"])
    scope.upsert_records("closed_pnl", [{"order_id": "c", "symbol": "ETHUSDT", "closed_size": 1, "side": "Sell",
                                         "avg_entry_price": 100, "avg_exit_price": 120, "closed_pnl": 20,
                                         "created_at": 1750000010}],
                         key_fn=lambda row: row["order_id"], ts_fn=lambda row: row["created_at"])
    got = card("easicoin", store)
    assert got["net_principal_incomplete"]
    assert (got["net_principal_usd"], got["net_pnl_usd"]) == (1000, 20)


@pytest.mark.asyncio
async def test_bingx_capital_row_with_missing_amount_cannot_imply_zero():
    def handler(_):
        return httpx.Response(200, json={"code": 0, "data": [{"coin": "USDT", "status": 6}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http)
        with pytest.raises(RuntimeError, match="Malformed"):
            await client.get_deposits()


@pytest.mark.asyncio
async def test_bingx_repeated_capital_page_keeps_known_flows_and_marks_gap(tmp_path):
    now = int(time.time() * 1000)
    rows = [{"id": str(i), "coin": "USDT", "amount": "2", "insertTime": now - 3600000, "status": 6} for i in range(200)]
    broken = True
    start_times = []

    def handler(req):
        p = req.url.path
        if p.endswith("/deposit/hisrec"):
            q = req.url.params
            start_times.append(int(q["startTime"]))
            offset = int(q["offset"])
            in_window = int(q["startTime"]) <= now - 3600000 <= int(q["endTime"])
            data = rows if in_window and (broken or offset == 0) else []
        elif p.endswith("/user/balance"):
            data = [{"asset": "USDT", "equity": "420"}]
        else:
            data = []
        return httpx.Response(200, json={"code": 0, "data": data})

    adapter = build_default_registry().get("bingx")
    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http, clock_ms=lambda: now)
        out = await adapter.sync_venue(client, store, now_s=now // 1000)
        assert out.warnings and card("bingx", store)["net_principal_incomplete"]
        assert card("bingx", store)["net_principal_usd"] == 400
        broken = False
        start_times.clear()
        out = await adapter.sync_venue(client, store, now_s=now // 1000 + 60)
        assert min(start_times) < now - 200 * 86400000
        assert not out.warnings and not card("bingx", store)["net_principal_incomplete"]


@pytest.mark.asyncio
async def test_easicoin_offline_gap_resumes_from_previous_complete_read(tmp_path):
    from unittest.mock import AsyncMock
    from opentradeledger.adapters.easicoin.sync import sync_easicoin_venue

    last = int(time.time()) - 21 * 86400
    client = AsyncMock()
    client.trade_history_warnings = {}
    client._transfer_warnings = []
    client.fetch_live_overview_bundle.return_value = {"userid": "fixture"}
    for name in ("fetch_closed_pnl", "fetch_trade_fills", "fetch_orders_history", "fetch_transfers"):
        getattr(client, name).return_value = []
    store = LedgerStore(tmp_path)
    await sync_easicoin_venue(client, store, now_s=last)
    await sync_easicoin_venue(client, store, now_s=last + 21 * 86400)
    for name in ("fetch_closed_pnl", "fetch_trade_fills", "fetch_orders_history", "fetch_transfers"):
        assert getattr(client, name).await_args.kwargs["since_sec"] <= last


@pytest.mark.asyncio
async def test_bingx_non_json_candle_leaves_price_pending():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, text="temporarily unavailable"),
    )) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http)
        assert await client.fetch_transfer_close("ETH", 1750000000000) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_rows", [None, []])
@pytest.mark.parametrize(("total", "complete"), [(None, True), (2, False)])
async def test_easicoin_successful_empty_page_echoes_the_requested_cursor(terminal_rows, total, complete):
    calls = []
    now = int(time.time())

    def handler(req):
        cursor = req.url.params.get("cursor")
        calls.append(cursor)
        rows = terminal_rows if cursor else [{"order_id": "first", "symbol": "ETHUSDT", "created_at": now - 60}]
        data = {"list": rows, "next_page_cursor": "next"}
        if total is not None:
            data["total"] = total
        return httpx.Response(200, json={"code": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EasiCoinReadOnlyClient(EasiCoinCredentials("k", "s"), client=http, clock_ms=lambda: now * 1000)
        rows = await client.fetch_closed_pnl(since_sec=now - 365 * 86400)
        assert calls == [None, "next"] and len(rows) == 1
        assert (not client.trade_history_warnings) == complete
