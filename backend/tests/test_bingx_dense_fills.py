from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import time

import httpx
import pytest

from opentradeledger.adapters.bingx.client import BingxReadOnlyClient
from opentradeledger.adapters.bingx.sync import sync_bingx_venue
from opentradeledger.core.store import LedgerStore

DAY = 86_400_000


def fill(i, ts, *, symbol="BTC-USDT", order_id=None):
    return {"tradeId": str(i), "orderId": str(i if order_id is None else order_id),
            "symbol": symbol, "side": "BUY", "positionSide": "LONG", "qty": "1",
            "price": "100", "fee": "-0.01", "realizedPnl": "0", "time": ts}


class Exchange:
    def __init__(self, rows, *, cap=500, details=False, orders=False):
        self.rows, self.cap, self.details, self.orders = rows, cap, details, orders
        self.paths = Counter()
        self.detail_repeat = False

    def __call__(self, req):
        q, path = req.url.params, req.url.path.split("/")[-1]
        self.paths[path] += 1
        assert req.method == "GET"
        if path == "allFillOrders":
            selection = [r for r in self.rows if int(q["startTs"]) <= r["time"] <= int(q["endTs"])]
            for key in ("orderId", "symbol"):
                if key in q:
                    selection = [r for r in selection if r[key] == q[key]]
            data = {"fill_orders": selection[:min(self.cap, int(q.get("limit", 512)))]}
        elif path == "fillHistory":
            selection = [r for r in self.rows if int(q["startTs"]) < r["time"] <= int(q["endTs"])]
            if not self.details or "lastFillId" in q:
                return httpx.Response(200, json={"code": 100400, "msg": "unavailable"})
            size = int(q["pageSize"])
            start = 0 if self.detail_repeat else (int(q["pageIndex"]) - 1) * size
            # The official detail envelope and field spellings differ from allFillOrders.
            detail_rows = []
            for row in selection[start:start + size]:
                r = dict(row)
                r["filledTime"] = datetime.fromtimestamp(r.pop("time") / 1000, tz=timezone.utc).isoformat()
                r["realisedPNL"] = r.pop("realizedPnl")
                r["commission"] = r.pop("fee")
                detail_rows.append(r)
            data = {"fill_history_orders": detail_rows, "total": len(selection)}
        elif path == "allOrders" and self.orders:
            orders = {(r["orderId"], r["symbol"]) for r in self.rows
                      if int(q["startTime"]) <= r["time"] <= int(q["endTime"])}
            data = {"orders": [{"orderId": oid, "symbol": sym} for oid, sym in sorted(orders)]}
        elif path == "balance":
            data = [{"asset": "USDT", "equity": "100"}] if "/swap/" in req.url.path else {"balances": []}
        else:
            data = []
        return httpx.Response(200, json={"code": 0, "data": data})


async def sync(store, exchange, now):
    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as http:
        client = BingxReadOnlyClient(api_key="x", api_secret="x", clock_ms=lambda: now, client=http)
        out = await sync_bingx_venue(client, store, now_s=now // 1000)
    return out, store.venue_scope("bingx").get_kv("snapshot")


@pytest.mark.asyncio
async def test_legacy_snapshot_backfills_dense_week_after_long_silence(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 80 * DAY
    rows = [fill(i, ts - 1000 * i) for i in range(5100)]
    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bingx", {"fills": rows[:1]})
    exchange = Exchange(rows)
    out, snap = await sync(store, exchange, now)
    assert {r["tradeId"] for r in snap["fills"]} == {str(i) for i in range(5100)}
    assert not out.warnings


@pytest.mark.asyncio
async def test_dense_ms_detail_pagination_restores_orders_hidden_by_global_cap(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - DAY
    rows = [fill(i, ts, symbol="BTC-USDT" if i < 1010 else "ETH-USDT") for i in range(1011)]
    store = LedgerStore(tmp_path)
    out, snap = await sync(store, Exchange(rows, cap=512, details=True), now)
    assert {r["tradeId"] for r in snap["fills"]} == {str(i) for i in range(1011)}
    assert not out.warnings
    eth, = [r for r in snap["fills"] if r["symbol"] == "ETH-USDT"]
    assert eth.get("time", eth.get("filledTm")) and eth["realizedPnl"] == "0"


@pytest.mark.asyncio
async def test_incomplete_ms_preserves_rows_warns_and_retries_outside_overlap(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - DAY
    rows = [fill(i, ts) for i in range(513)] + [fill(700, ts - 1), fill(701, ts + 1)]
    store = LedgerStore(tmp_path)
    exchange = Exchange(rows, cap=512)
    out, snap = await sync(store, exchange, now)
    assert len(snap["fills"]) == 514
    assert any("incomplete" in w.lower() and str(ts) in w for w in out.warnings)
    exchange.details = True
    out, snap = await sync(store, exchange, now + 4 * DAY)
    assert {r["tradeId"] for r in snap["fills"]} == {r["tradeId"] for r in rows}
    assert not out.warnings


@pytest.mark.asyncio
async def test_repeated_detail_page_preserves_partial_and_warns(tmp_path: Path):
    now = int(time.time() * 1000)
    rows = [fill(i, now - 60000) for i in range(1200)]
    exchange = Exchange(rows, details=True)
    exchange.detail_repeat = True
    out, snap = await sync(LedgerStore(tmp_path), exchange, now)
    assert 500 <= len(snap["fills"]) < 1200
    assert any("incomplete" in w.lower() for w in out.warnings)
    assert exchange.paths["fillHistory"] <= 8


@pytest.mark.asyncio
async def test_order_history_recovers_old_hidden_symbol_and_warns_about_coverage(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 20 * DAY
    rows = [fill(i, ts, order_id=1) for i in range(499)]
    rows += [fill(499, ts, order_id=2), fill(500, ts, order_id=2), fill(501, ts, symbol="ETH-USDT", order_id=3)]
    exchange = Exchange(rows, orders=True)
    out, snap = await sync(LedgerStore(tmp_path), exchange, now)
    assert {r["tradeId"] for r in snap["fills"]} == {str(i) for i in range(502)}
    # Order time and fill time can differ. The order list alone cannot certify this millisecond.
    assert any("incomplete" in w.lower() for w in out.warnings)


@pytest.mark.asyncio
async def test_official_aggregate_and_itemized_shapes_merge_without_doubling_fees(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 60000
    rows = [fill(i, ts, order_id=1) for i in range(513)]
    exchange = Exchange(rows, cap=512, details=True)
    anonymous = {"orderId": "1", "filledTm": datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(),
                 "symbol": "BTC-USDT", "volume": "1.0", "price": "100.0", "commission": "-0.010"}

    def reply(req):
        result = exchange(req)
        if req.url.path.endswith("/allFillOrders"):
            page = result.json()["data"]["fill_orders"]
            return httpx.Response(200, json={"code": 0, "data": {"fill_orders": [anonymous] * len(page)}})
        return result

    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bingx", {"fills": [anonymous]})
    out, snap = await sync(store, reply, now)
    assert len(snap["fills"]) == 513
    assert {r.get("tradeId") for r in snap["fills"]} == {str(i) for i in range(513)}
    assert not out.warnings


@pytest.mark.asyncio
async def test_anonymous_same_order_fills_survive_sqlite_and_decimal_spellings(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 60_000
    store = LedgerStore(tmp_path)
    rows = [fill(1, ts, order_id=77) for _ in range(3)]
    for r in rows:
        del r["tradeId"]
    exchange = Exchange(rows)
    _, snap = await sync(store, exchange, now)
    assert len(snap["fills"]) == 3
    for r in rows:
        r.update(qty="1.00000", price="1e2", fee="-.010000")
    _, snap = await sync(store, exchange, now + 3000)
    assert len(snap["fills"]) == 3


@pytest.mark.asyncio
async def test_rate_failure_then_empty_cannot_clear_known_unresolved_gap(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - DAY
    rows = [fill(i, ts) for i in range(513)]
    exchange = Exchange(rows)
    store = LedgerStore(tmp_path)
    await sync(store, exchange, now)

    def limited(req):
        if req.url.path.endswith("/allFillOrders"):
            return httpx.Response(429, json={"msg": "too many requests"})
        return exchange(req)

    out, _ = await sync(store, limited, now + 3 * DAY)
    assert out.warnings
    exchange.rows.clear()
    out, snap = await sync(store, exchange, now + 4 * DAY)
    assert any(str(ts) in w for w in out.warnings)
    assert len(snap["fills"]) == 500


@pytest.mark.asyncio
async def test_documented_legacy_route_rejecting_limit_still_returns_fills(tmp_path: Path):
    now = int(time.time() * 1000)
    exchange = Exchange([fill(1, now - 3600)])

    def strict(req):
        if req.url.path.endswith("/allFillOrders") and "limit" in req.url.params:
            return httpx.Response(200, json={"code": 100400, "msg": "unknown parameter limit"})
        return exchange(req)

    out, snap = await sync(LedgerStore(tmp_path), strict, now)
    assert [r["tradeId"] for r in snap["fills"]] == ["1"]
    assert not out.warnings


@pytest.mark.asyncio
async def test_detail_without_total_echoing_legacy_cap_is_ambiguous(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 60_000
    rows = [fill(i, ts, order_id=1) for i in range(513)]
    exchange = Exchange(rows, cap=500)

    def truncating(req):
        if req.url.path.endswith("/fillHistory"):
            return httpx.Response(200, json={"code": 0, "data": {"fill_orders": rows[:500]}})
        return exchange(req)

    out, snap = await sync(LedgerStore(tmp_path), truncating, now)
    assert len(snap["fills"]) == 500
    assert any("incomplete" in w.lower() for w in out.warnings)


@pytest.mark.asyncio
async def test_exclusive_start_does_not_drop_fill_after_saturated_millisecond(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 3600
    rows = [fill(i, ts, order_id=1) for i in range(513)] + [fill(800, ts - 1), fill(900, ts + 1)]
    exchange = Exchange(rows, details=True)

    def exclusive(req):
        if req.url.path.endswith("/allFillOrders"):
            p = dict(req.url.params)
            p["startTs"] = str(int(p["startTs"]) + 1)
            req = httpx.Request("GET", req.url.copy_with(params=p))
        return exchange(req)

    out, snap = await sync(LedgerStore(tmp_path), exclusive, now)
    assert {r["tradeId"] for r in snap["fills"]} == {r["tradeId"] for r in rows}
    assert not out.warnings


@pytest.mark.asyncio
async def test_transient_venue_rate_limit_resumes_dense_window(tmp_path: Path):
    now = int(time.time() * 1000)
    rows = [fill(i, now - 10000 - i) for i in range(1100)]
    exchange = Exchange(rows)
    throttled = False

    def limited_once(req):
        nonlocal throttled
        if req.url.path.endswith("/allFillOrders") and exchange.paths["allFillOrders"] == 1 and not throttled:
            throttled = True
            return httpx.Response(200, json={"code": 100410, "msg": "frequency limit exceeded"})
        return exchange(req)

    out, snap = await sync(LedgerStore(tmp_path), limited_once, now)
    assert {r["tradeId"] for r in snap["fills"]} == {r["tradeId"] for r in rows}
    assert not out.warnings


@pytest.mark.asyncio
async def test_detail_page_smaller_than_requested_follows_reported_total(tmp_path: Path):
    now = int(time.time() * 1000)
    ts = now - 60000
    rows = [fill(i, ts, order_id=1) for i in range(620)]
    exchange = Exchange(rows, details=True)

    def smaller_pages(req):
        if req.url.path.endswith("/fillHistory"):
            p = dict(req.url.params)
            p["pageSize"] = "300"
            req = httpx.Request("GET", req.url.copy_with(params=p))
        return exchange(req)

    out, snap = await sync(LedgerStore(tmp_path), smaller_pages, now)
    assert {r["tradeId"] for r in snap["fills"]} == {str(i) for i in range(620)}
    assert not out.warnings
