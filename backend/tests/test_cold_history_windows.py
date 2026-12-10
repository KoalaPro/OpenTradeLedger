import httpx
import pytest

from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.compat_creds import BinanceCredentials, BitgetCredentials, GateManualCredentials
from opentradeledger.adapters.gate.client import GateReadOnlyClient


DAY = 86_400_000
NOW = 1_800_000_000_000


@pytest.mark.asyncio
async def test_binance_pay_and_transfer_reach_older_rows_and_dense_pages():
    posted = NOW - 102 * DAY
    pays = [{"transactionId": str(i), "transactionTime": posted + i, "currency": "USDT", "amount": "1"} for i in range(115)]
    transfers = [{"tranId": str(i), "timestamp": posted + i, "status": "CONFIRMED", "amount": "1", "asset": "USDT"} for i in range(106)]

    def respond(request):
        path, p = request.url.path, request.url.params
        if path.endswith("/time"):
            data = {"serverTime": NOW}
        elif path.endswith("/pay/transactions"):
            found = [r for r in pays if int(p.get("startTime", NOW - 90 * DAY)) <= r["transactionTime"] <= int(p.get("endTime", NOW))]
            data = {"code": "000000", "data": list(reversed(found))[:100]}
        elif path.endswith("/asset/transfer"):
            start, end = int(p["startTime"]), int(p["endTime"])
            items = [r for r in transfers if start <= r["timestamp"] <= end and p["type"] == "FUNDING_MAIN"]
            if start < NOW - 180 * DAY:
                return httpx.Response(400, json={"code": -1102, "msg": "history range"})
            offset = (int(p.get("current", 1)) - 1) * 100
            data = {"total": len(items), "rows": items[offset:offset + 100]} if items else {"total": 0}
        else:
            data = []
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials("k", "s"), client=http, clock_ms=lambda: NOW)
        rows = await client.fetch_cashflows(since_sec=(NOW - 365 * DAY) // 1000, do_full=True, include_c2c=False)
    assert {r["cf_key"] for r in rows if r["cf_type"] == "PAY"} == {f"pay_{i}" for i in range(115)}
    assert {r["cf_key"] for r in rows if r["cf_type"] == "INTERNAL_TRANSFER"} == {f"tr_FUNDING_MAIN_{i}" for i in range(106)}


@pytest.mark.asyncio
async def test_gate_finished_orders_after_several_empty_months():
    old_ts = (NOW - 140 * DAY) // 1000
    def respond(request):
        p = request.url.params
        rows = []
        if int(p.get("from", NOW // 1000)) < (NOW - 180 * DAY) // 1000:
            return httpx.Response(400, json={"label": "INVALID_PARAM_VALUE", "message": "from time exceeds 180-day limit"})
        if request.url.path.endswith("/orders_timerange") and int(p["from"]) <= old_ts <= int(p["to"]):
            rows = [{"id": "closed", "status": "finished", "create_time": old_ts},
                    {"id": "open", "status": "open", "create_time": old_ts}]
        return httpx.Response(200, json=rows)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = GateReadOnlyClient(GateManualCredentials("k", "s"), client=http, clock_sec=lambda: NOW // 1000)
        rows = await client.fetch_futures_finished_orders(since_sec=(NOW - 365 * DAY) // 1000)
        assert client.finished_order_warnings == []
    assert [r["id"] for r in rows] == ["closed"]


@pytest.mark.asyncio
async def test_bitget_tax_reaches_positions_after_inactive_weeks():
    stamp = NOW - 90 * DAY
    def respond(request):
        p = request.url.params
        data = [{"id": "receipt", "ts": stamp}] if int(p["startTime"]) <= stamp <= int(p["endTime"]) else []
        return httpx.Response(200, json={"code": "00000", "data": data})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("k", "s", "p"), http_client=http, clock_ms=lambda: NOW)
        rows = await client._fetch_uta_tax_windows(start_ms=NOW - 180 * DAY, end_ms=NOW)
    assert [r["id"] for r in rows] == ["receipt"]


@pytest.mark.asyncio
async def test_bitget_tax_paginates_by_receipt_id_at_identical_time():
    stamp = NOW - DAY
    records = [{"id": str(i), "ts": stamp} for i in range(501)]
    def respond(request):
        p = request.url.params
        matching = records if int(p["startTime"]) <= stamp <= int(p["endTime"]) else []
        offset = int(p["cursor"]) + 1 if "cursor" in p else 0
        return httpx.Response(200, json={"code": "00000", "data": matching[offset:offset + int(p["limit"])]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("k", "s", "p"), http_client=http, clock_ms=lambda: NOW)
        got = await client._fetch_uta_tax_windows(start_ms=stamp-100, end_ms=NOW)
    assert len({row["id"] for row in got}) == 501


@pytest.mark.asyncio
async def test_bitget_financial_history_recovers_valid_tail_of_rejected_window():
    cutoff = NOW - 92 * DAY
    stamp = cutoff + DAY
    def respond(request):
        p = request.url.params
        start, end = int(p["startTime"]), int(p["endTime"])
        if start < cutoff:
            return httpx.Response(400, json={"code": "25200", "msg": "FinancialQueryParam time range illegal"})
        rows = [{"id": "old", "createdTime": stamp}] if start <= stamp <= end else None
        return httpx.Response(200, json={"code": "00000", "data": {"list": rows, "cursor": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("k", "s", "p"), http_client=http, clock_ms=lambda: NOW)
        warnings = []
        rows = await client._fetch_uta_financial_history(
            "/api/v3/account/financial-records", [("category", "USDT-FUTURES")], NOW - 365 * DAY, NOW, warnings,
        )
    assert [row["id"] for row in rows] == ["old"]
    assert warnings == []


@pytest.mark.asyncio
async def test_bitget_short_final_tax_window_contains_old_receipt():
    start = NOW - 7 * DAY - 20_000
    def respond(request):
        params = request.url.params
        low, high = int(params["startTime"]), int(params["endTime"])
        if high-low < 60_000:
            return httpx.Response(400, json={"code": "48001", "msg": "invalid interval"})
        rows = [{"id": "oldest", "ts": start}] if low <= start <= high else []
        return httpx.Response(200, json={"code": "00000", "data": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("k", "s", "p"), http_client=http, clock_ms=lambda: NOW)
        warnings = []
        rows = await client._fetch_uta_tax_windows(start_ms=start, end_ms=NOW, warnings=warnings)
    assert [r["id"] for r in rows] == ["oldest"]
    assert warnings == []
