import httpx
import pytest

from opentradeledger.adapters.compat_creds import GateManualCredentials
from opentradeledger.adapters.gate.client import GateReadOnlyClient


@pytest.mark.asyncio
async def test_spot_history_reaches_older_activity_and_reads_dense_windows():
    day = 86400
    now = 200 * day
    old_time = now - 125 * day
    recent = [{"id": str(i), "time": now * 1000, "change": "1"} for i in range(107)]
    older = {"id": "first", "time": old_time * 1000, "change": "3"}

    def respond(request):
        params = request.url.params
        start, end = int(params["from"]), int(params["to"])
        rows = [r for r in [older, *recent] if start <= r["time"] // 1000 <= end]
        offset = (int(params["page"]) - 1) * 100
        return httpx.Response(200, json=rows[offset:offset + 100])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = GateReadOnlyClient(GateManualCredentials("mock", "mock"), client=http, clock_sec=lambda: now)
        rows = await client.fetch_spot_account_book(since_sec=old_time - day, max_pages=1)
    assert len(rows) == 108
    assert not client.spot_book_warnings


@pytest.mark.asyncio
async def test_nonadvancing_gate_page_preserves_evidence_and_marks_history_incomplete():
    page = [{"id": str(i), "time": i * 1000} for i in range(100)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page))) as http:
        client = GateReadOnlyClient(GateManualCredentials("mock", "mock"), client=http, clock_sec=lambda: 1000)
        rows = await client.fetch_spot_account_book(since_sec=1)
    assert len(rows) == 100
    assert client.spot_book_warnings


@pytest.mark.asyncio
async def test_upgrade_rechecks_spot_history_even_if_old_incremental_scan_was_marked_done(tmp_path):
    from unittest.mock import AsyncMock
    from opentradeledger.adapters.gate.sync import sync_gate_venue
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("backfill_completed", True)
    scope.set_kv("spot_window_backfill_v2", True)
    now = 2000000000
    old = {"id": "older-buy", "time": (now - 100 * 86400) * 1000, "currency": "USDT", "change": "12", "type": "c2c_in"}
    client = AsyncMock(spec=GateReadOnlyClient)
    client.fetch_live_overview_bundle.return_value = {"wallet_total": {"total": {"amount": "12"}}}
    client.fetch_contract_specs.return_value = {}
    client.fetch_futures_closes.return_value = client.fetch_futures_trades.return_value = []
    client.fetch_futures_finished_orders.return_value = client.fetch_partner_rebates.return_value = []
    client.fetch_stock_orders_and_deals.return_value = ([], [])
    client.fetch_stock_transactions.return_value = []
    client.fetch_spot_account_book.side_effect = lambda *, since_sec, max_pages: [old] if since_sec <= old["time"] // 1000 else []
    client.spot_book_warnings = []
    await sync_gate_venue(client, store, now_s=now)
    assert [r["id"] for r in scope.load_records("spot_account_book")] == ["older-buy"]
    assert scope.get_kv("spot_window_backfill_v3") is True
    await sync_gate_venue(client, store, now_s=now + 300)
    assert client.fetch_spot_account_book.call_args.kwargs["since_sec"] == now + 300 - 7 * 86400
    # A long offline interval must not create a gap between two successful reads.
    await sync_gate_venue(client, store, now_s=now + 45 * 86400)
    assert client.fetch_spot_account_book.call_args.kwargs["since_sec"] <= now + 300


@pytest.mark.asyncio
async def test_upgrade_values_archived_gate_transfer_at_last_closed_minute(tmp_path):
    from unittest.mock import AsyncMock
    from opentradeledger.adapters.gate.sync import sync_gate_venue
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    now = 1_740_000_000
    stamped = now - 120_000
    previous = stamped // 60 * 60 - 60
    scope.upsert_records("spot_account_book", [
        {"id": "sample", "currency": "ETH", "time": stamped, "change": ".1", "type": "deposit"},
    ], key_fn=lambda row: row["id"], ts_fn=lambda row: row["time"])
    scope.set_kv("spot_window_backfill_v3", True)
    scope.set_kv("backfill_completed", True)
    requests = []

    def candles(req):
        assert req.url.path == "/api/v4/spot/candlesticks" and "KEY" not in req.headers
        assert req.url.params["from"] == str(previous) and req.url.params["currency_pair"] == "ETH_USDT"
        requests.append(req)
        return httpx.Response(200, json=[[str(previous), "30", "2000", "2400", "1900", "2100", "3", "true"]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(candles)) as http:
        client = GateReadOnlyClient(GateManualCredentials("mock", "mock"), client=http)
        for method in ("fetch_futures_closes", "fetch_futures_trades", "fetch_futures_finished_orders",
                       "fetch_partner_rebates", "fetch_spot_account_book", "fetch_stock_transactions"):
            setattr(client, method, AsyncMock(return_value=[]))
        client.fetch_stock_orders_and_deals = AsyncMock(return_value=([], []))
        client.fetch_contract_specs = AsyncMock(return_value={})
        client.fetch_live_overview_bundle = AsyncMock(return_value={
            "wallet_total": {"total": {"amount": "400"}}, "spot_stock_bundle": {"tickers": {"ETH": "3000"}}})
        for at in (now, now + 60):
            await sync_gate_venue(client, store, now_s=at)
            card = build_default_registry().get("gate").build_venue_ledger(store, journals={}, now_s=at).exchange_card
            assert card["net_principal_usd"] == 200
            assert not card["net_principal_incomplete"]
        assert len(requests) == 1
