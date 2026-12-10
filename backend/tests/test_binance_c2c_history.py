"""Signed Binance C2C requests and durable recovery, using synthetic orders only."""

from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.binance.sync import sync_binance_venue
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.core.store import LedgerStore

DAY = 86_400_000
NOW = 1_790_000_000_000
PATH = "/sapi/v1/c2c/orderMatch/listUserOrderHistory"


def order(number, timestamp, side="BUY", status="COMPLETED"):
    return {
        "orderNumber": str(number), "createTime": timestamp, "tradeType": side,
        "orderStatus": status, "asset": "USDT", "amount": "10.00",
        "fiat": "USD", "totalPrice": "10.00",
    }


class Exchange:
    def __init__(self, rows):
        self.rows = rows
        self.now = NOW
        self.failure = None
        self.requests = []

    def respond(self, request):
        if request.url.path == "/sapi/v1/pay/transactions":
            return httpx.Response(200, json={"code": "000000", "data": []})
        if request.url.path == "/sapi/v1/asset/transfer":
            return httpx.Response(200, json={"total": 0, "rows": []})
        if request.url.path != PATH:
            return httpx.Response(200, json=[])
        params = request.url.params
        start, end = int(params["startTimestamp"]), int(params["endTimestamp"])
        side, page = params["tradeType"], int(params.get("page", 1))
        self.requests.append((side, start, end, page))
        matches = [row for row in self.rows if row["tradeType"] == side and start <= row["createTime"] <= end]
        size = int(params["rows"])
        data = matches[(page - 1) * size:page * size]
        response = {"code": "000000", "success": True, "total": len(matches), "data": data}
        if self.failure and matches:
            response = self.failure(response, page, matches)
        return httpx.Response(200, json=response)

    async def sync(self, root, *, full=False):
        # Start a fresh client and reopen the database on every run, like the scheduler.
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.respond)) as http:
            client = BinanceReadOnlyClient(BinanceCredentials("fixture", "fixture"), client=http, clock_ms=lambda: self.now)
            client.fetch_live_overview_bundle = AsyncMock(return_value={"wallet_balances": [{"walletName": "Spot", "balance": "10"}]})
            client.fetch_um_income = AsyncMock(return_value=[])
            client.fetch_bnb_daily_prices = AsyncMock(return_value={})
            return await sync_binance_venue(client, LedgerStore(root), now_s=self.now // 1000, force_full=full)


def coverage(scope):
    return scope.get_kv("live_bundle").get("_c2c_history_backfilled")


@pytest.mark.asyncio
async def test_dense_history_inclusive_endpoints_and_idempotent_orders(tmp_path):
    oldest = NOW - 180 * DAY
    rows = [order(i, NOW - 40 * DAY) for i in range(105)]
    rows.extend([order("oldest", oldest), order("left", oldest + 29 * DAY),
                 order("right", oldest + 29 * DAY + 1), order("now", NOW, "SELL"),
                 order("cancelled", NOW - 40 * DAY, status="CANCELLED")])
    exchange = Exchange(rows)
    scope = LedgerStore(tmp_path).venue_scope("binance")
    for full in (False, True):
        result = await exchange.sync(tmp_path, full=full)
        saved = scope.load_records("cashflows")
        assert {item["cf_key"] for item in saved} == {"c2c_" + r["orderNumber"] for r in rows[:-1]}
        assert len(saved) == 109
        assert not result.warnings and coverage(scope) is True
        assert min(q[1] for q in exchange.requests) == oldest
        assert all(end - start < 30 * DAY for _, start, end, _ in exchange.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["business", "code", "shape", "cycle", "premature_end", "identity", "transport", "amount", "status"])
async def test_unproved_history_is_partial_and_retried_by_ordinary_sync(tmp_path, fault):
    rows = [order(i, NOW - 40 * DAY) for i in range(105)]
    exchange = Exchange(rows)
    def fail(response, page, matches):
        if fault == "transport":
            raise httpx.RemoteProtocolError("interrupted C2C page")
        if fault == "business":
            return {**response, "success": False, "code": "000002", "data": []}
        if fault == "code":
            return {**response, "code": "000002"}
        if fault == "shape":
            return {"data": []}
        invalid_field = {"identity": {"orderNumber": ""}, "amount": {"amount": "NaN"}, "status": {"orderStatus": "?"}}
        if fault in invalid_field and page == 1:
            return {**response, "data": [{**matches[0], **invalid_field[fault]}, *response["data"][1:]]}
        if page == 2 and fault in ("cycle", "premature_end"):
            return {**response, "data": matches[:100] if fault == "cycle" else []}
        return response
    exchange.failure = fail
    result = await exchange.sync(tmp_path)
    scope = LedgerStore(tmp_path).venue_scope("binance")
    assert any("C2C" in w for w in result.warnings)
    assert coverage(scope) is False and scope.get_kv("copy_cf_v1") is False
    if fault in ("cycle", "premature_end"):
        assert scope.count_records("cashflows") == 100

    exchange.failure = None
    exchange.now += 601_000
    result = await exchange.sync(tmp_path)
    assert scope.count_records("cashflows") == 105
    assert coverage(scope) is True and scope.get_kv("copy_cf_v1")
    assert not result.warnings


@pytest.mark.asyncio
async def test_old_markers_do_not_skip_verification_or_delete_prior_rows(tmp_path):
    scope = LedgerStore(tmp_path).venue_scope("binance")
    scope.set_kv("backfill_completed", True)
    scope.set_kv("copy_cf_v1", True)
    scope.set_kv("cashflow_sync_sec", NOW // 1000 - 1)
    scope.set_kv("live_bundle", {"uid": "synthetic"})
    old = {"cf_key": "c2c_old", "cf_type": "C2C_BUY", "amount": "50", "time_ms": NOW - 300 * DAY}
    scope.upsert_records("cashflows", [old], key_fn=lambda row, i: row["cf_key"], ts_fn=lambda row: row["time_ms"])
    exchange = Exchange([order("recovered", NOW - 60 * DAY)])
    await exchange.sync(tmp_path)
    assert {r["cf_key"] for r in scope.load_records("cashflows")} == {"c2c_old", "c2c_recovered"}
    assert coverage(scope) is True

    exchange.now += 601_000
    exchange.rows.append(order("new", exchange.now, "SELL"))
    exchange.failure = lambda *_: {"code": "000000", "success": False, "data": []}
    result = await exchange.sync(tmp_path)
    assert coverage(scope) is False and result.warnings
    assert scope.count_records("cashflows") == 2

    exchange.failure = None
    exchange.rows.append(order("late", NOW - 30 * DAY))
    await exchange.sync(tmp_path)
    assert {r["cf_key"] for r in scope.load_records("cashflows")} == {"c2c_old", "c2c_recovered", "c2c_new", "c2c_late"}
    assert coverage(scope) is True


@pytest.mark.asyncio
async def test_ordinary_sync_bridges_long_scheduler_downtime(tmp_path):
    exchange = Exchange([])
    await exchange.sync(tmp_path)
    exchange.now += 25 * DAY
    exchange.rows = [order("during_pause", NOW + DAY)]
    await exchange.sync(tmp_path)
    scope = LedgerStore(tmp_path).venue_scope("binance")
    assert [r["cf_key"] for r in scope.load_records("cashflows")] == ["c2c_during_pause"]
    assert coverage(scope) is True


@pytest.mark.asyncio
async def test_partial_reread_preserves_saved_order_and_adds_new_confirmed_rows(tmp_path):
    exchange = Exchange([order("known", NOW)])
    await exchange.sync(tmp_path)
    scope = LedgerStore(tmp_path).venue_scope("binance")
    known, = scope.load_records("cashflows")
    exchange.now += 601_000
    exchange.rows[0]["amount"] = "9.99"
    exchange.rows.extend(order(i, NOW) for i in range(100))
    exchange.failure = lambda response, page, _: {**response, "success": page == 1}
    result = await exchange.sync(tmp_path)
    saved = scope.load_records("cashflows")
    assert result.warnings and coverage(scope) is False and len(saved) == 100
    assert next(row for row in saved if row["cf_key"] == known["cf_key"]) == known
