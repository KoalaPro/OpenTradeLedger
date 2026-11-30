import json
from decimal import Decimal

import httpx
import pytest

from opentradeledger.adapters.hyperliquid.client import HyperliquidReadOnlyClient, normalize_hyperliquid_closed_trades
from opentradeledger.adapters.kucoin.client import KucoinReadOnlyClient
from opentradeledger.core.store import LedgerStore


@pytest.mark.asyncio
async def test_hyperliquid_shared_hash_across_assets_times_and_replay(tmp_path):
    zero_hash = "0x" + "0" * 64
    base = 1_790_000_000_000
    supplied = [
        {"time": base + dt, "hash": zero_hash, "delta": {"coin": coin, "usdc": value}}
        for coin, dt, value in [("BTC", 10000, "1.25"), ("ETH", 10000, "-0.50"), ("BTC", 20000, "0.50")]
    ]
    wallet = "0x" + "1" * 40

    def handler(request):
        assert json.loads(request.content)["type"] == "userFunding"
        return httpx.Response(200, json=supplied + [supplied[0]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = HyperliquidReadOnlyClient(wallet_address=wallet, client=transport)
        rows = await client.get_user_funding()
    assert rows == supplied
    store = LedgerStore(tmp_path)
    for saved in (rows[:1], rows, rows):
        snap = store.upsert_plugin_snapshot("hyperliquid", {"funding_history": saved})
    assert snap["funding_history"] == supplied

    fills = [
        {"tid": idx * 2 + leg + 1, "oid": idx * 2 + leg + 1, "coin": coin, "px": "100",
         "sz": "1", "fee": "0", "closedPnl": "0", "time": base + leg * 30000,
         "dir": ("Open Long", "Close Long")[leg], "side": ("B", "A")[leg]}
        for idx, coin in enumerate(("BTC", "ETH")) for leg in (0, 1)
    ]
    trades = normalize_hyperliquid_closed_trades(fills, rows)
    assert sorted(Decimal(str(t["funding_pnl_usd"])) for t in trades) == [Decimal("-0.50"), Decimal("1.75")]


@pytest.mark.asyncio
async def test_kucoin_fills_include_latest_and_cross_empty_seven_day_window():
    day = 86_400_000
    now = 1_790_000_000_000
    start = now - 17 * day
    timestamps = [start, now - 36 * 3_600_000, now - 3_600_000, now]
    windows = []

    def handler(request):
        p = request.url.params
        lo = int(p["startAt"])
        hi = int(p.get("endAt", lo + day))
        assert 0 <= hi - lo <= 7 * day
        windows.append((lo, hi))
        items = [{"tradeId": str(t), "createdAt": t} for t in timestamps if lo <= t <= hi]
        return httpx.Response(200, json={"code": "200000", "data": {"items": items, "totalPage": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = KucoinReadOnlyClient(api_key="qa", api_secret="qa", passphrase="qa", client=transport, clock_ms=lambda: now)
        rows = await client.get_futures_fills(since_ms=start)
    assert sorted(int(r["tradeId"]) for r in rows) == timestamps
    windows.sort()
    assert windows[0][0] == start and windows[-1][1] == now
    assert all(right[0] == left[1] + 1 for left, right in zip(windows, windows[1:]))


@pytest.mark.asyncio
async def test_funding_page_resume_keeps_all_markets_at_boundary():
    rows = [
        {"time": 1_790_000_000_000 + i // 300, "hash": "0x0",
         "delta": {"coin": f"MARKET{i % 300}", "usdc": "1"}}
        for i in range(850)
    ]

    def handler(request):
        start = json.loads(request.content)["startTime"]
        return httpx.Response(200, json=[r for r in rows if r["time"] >= start][:500])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = HyperliquidReadOnlyClient(wallet_address="0x" + "1" * 40, client=transport)
        continuation, warnings = [], []
        first = await client.get_user_funding(max_pages=1, continuation_out=continuation, warnings_out=warnings)
        assert continuation == [rows[499]["time"]] and warnings
        rest = await client.get_user_funding(since_ms=continuation[0])
    assert {(r["time"], r["delta"]["coin"]) for r in first + rest} == {(r["time"], r["delta"]["coin"]) for r in rows}


@pytest.mark.asyncio
async def test_kucoin_dense_fill_window_splits_until_all_pages_are_read():
    now = 1_790_000_000_000
    rows = [{"tradeId": str(i), "createdAt": now - i} for i in range(350)]
    requests = []

    def handler(request):
        q = request.url.params
        start, end, page = int(q["startAt"]), int(q["endAt"]), int(q["currentPage"])
        requests.append((start, end))
        selected = [row for row in rows if start <= row["createdAt"] <= end]
        data = {"items": selected[(page - 1) * 100:page * 100], "totalPage": (len(selected) + 99) // 100}
        return httpx.Response(200, json={"code": "200000", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = KucoinReadOnlyClient(api_key="qa", api_secret="qa", passphrase="qa", client=transport, clock_ms=lambda: now)
        warnings = []
        received = await client.get_futures_fills(since_ms=now - 349, max_pages=2, warnings_out=warnings)
    assert {r["tradeId"] for r in received} == {r["tradeId"] for r in rows}
    assert len(received) == len(rows) and len(set(requests)) > 1 and not warnings


@pytest.mark.asyncio
async def test_legacy_history_retries_and_switches_back_to_incremental(tmp_path):
    from unittest.mock import AsyncMock

    from opentradeledger.adapters.hyperliquid.sync import sync_hyperliquid_venue
    from opentradeledger.adapters.kucoin.sync import sync_kucoin_venue

    store = LedgerStore(tmp_path)
    old = 1_790_000_000_000
    store.venue_scope("hyperliquid").set_kv("snapshot", {"_last_sync_ms": old})
    hl = AsyncMock()
    hl.fetch_full_snapshot.side_effect = [
        {"_funding_resume_ms": old - 1}, {"_funding_resume_ms": None}, {"_funding_resume_ms": None},
    ]
    for _ in range(3):
        await sync_hyperliquid_venue(hl, store, now_s=old // 1000)
    first, second, third = [c.kwargs for c in hl.fetch_full_snapshot.await_args_list]
    assert first == {"since_ms": 0}
    assert second["funding_since_ms"] == old - 1 and second["since_ms"] > 0
    assert third["since_ms"] > 0 and "funding_since_ms" not in third

    store.venue_scope("kucoin").set_kv("snapshot", {"_last_sync_ms": old})
    kc = AsyncMock()
    kc.fetch_full_snapshot.side_effect = [
        {"_failed_fields": ["fills"], "warnings": ["fills: offline"]}, {"fills": []}, {"fills": []},
    ]
    for _ in range(3):
        await sync_kucoin_venue(kc, store, now_s=old // 1000)
    first, second, third = [c.kwargs for c in kc.fetch_full_snapshot.await_args_list]
    assert first == second == {"since_ms": 0} and third["since_ms"] > 0


@pytest.mark.asyncio
async def test_hyperliquid_429_retries_same_page_once(monkeypatch):
    from unittest.mock import AsyncMock
    import asyncio
    from opentradeledger.adapters.hyperliquid.client import HyperliquidApiError

    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    statuses = iter([429, 200, 429, 429])
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(next(statuses), headers={"Retry-After": "3"}, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = HyperliquidReadOnlyClient(wallet_address="0x" + "1" * 40, client=transport)
        assert await client.get_user_funding(since_ms=1000) == []
        with pytest.raises(HyperliquidApiError, match="HTTP 429"):
            await client.get_user_funding(since_ms=2000)
    assert requests[0] == requests[1] and requests[2] == requests[3]
    assert [args.args for args in wait.await_args_list] == [(3,), (3,)]
