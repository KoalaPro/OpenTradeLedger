import asyncio
import hashlib
import hmac
import itertools
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.binance.client import BinanceApiError, BinanceReadOnlyClient
from opentradeledger.adapters.compat_creds import BinanceCredentials, GateManualCredentials
from opentradeledger.adapters.gate.client import GateApiHttpError, GateReadOnlyClient


@pytest.fixture(autouse=True)
def no_backoff_wait(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())


@pytest.fixture
def exchange(monkeypatch):
    """Use the production client constructors, replacing only their network transport."""
    async_client = httpx.AsyncClient

    def create(venue, outcomes, **hosts):
        requests = []
        sequence = iter(outcomes)

        def handle(request):
            requests.append(request)
            outcome = next(sequence)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(
            transport=httpx.MockTransport(handle), **kw,
        ))
        clock = itertools.count(1_700_000_000)
        if venue == "binance":
            client = BinanceReadOnlyClient(BinanceCredentials("key", "secret", **hosts), clock_ms=clock.__next__)
        else:
            client = GateReadOnlyClient(GateManualCredentials("key", "secret", **hosts), clock_sec=clock.__next__)
        return client, requests

    return create


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "path", "hosts", "expected_hosts"), [
    ("binance", "/papi/v1/account", {}, ["papi.binance.com"] * 3),
    ("binance", "/fapi/v2/account", {}, ["fapi.binance.com"] * 3),
    ("binance", "/api/v3/account", {}, ["api.binance.com", "api1.binance.com", "api3.binance.com"]),
    ("binance", "/api/v3/account", {"base_url": "https://spot.test"}, ["spot.test"] * 3),
    ("gate", "/wallet/total_balance", {"base_url": "https://gate.test"}, ["gate.test"] * 3),
])
async def test_signed_get_recovers_with_fresh_signatures_and_configured_hosts(exchange, venue, path, hosts, expected_hosts):
    client, requests = exchange(venue, [
        httpx.ConnectTimeout("handshake"), httpx.RemoteProtocolError("closed"), httpx.Response(200, json={"ok": True}),
    ], **hosts)
    try:
        assert await client.raw_get(path, [("asset", "USD T")]) == {"ok": True}
    finally:
        await client.aclose()
    assert [r.url.host for r in requests] == expected_hosts
    for i, request in enumerate(requests):
        assert request.method == "GET" and request.extensions["timeout"]["connect"] == 10
        ts = str(1_700_000_000 + i)
        if venue == "binance":
            query, sig = request.url.query.rsplit(b"&signature=", 1)
            assert request.url.params.get_list("timestamp") == [ts]
            assert request.url.params["recvWindow"] == "10000" and request.headers["X-MBX-APIKEY"] == "key"
            assert hmac.digest(b"secret", query, "sha256").hex() == sig.decode()
        else:
            assert request.headers["Timestamp"] == ts and request.headers["KEY"] == "key"
            payload = "\n".join(("GET", "/api/v4" + path, "asset=USD+T", hashlib.sha512(b"").hexdigest(), ts))
            assert hmac.digest(b"secret", payload.encode(), "sha512").hex() == request.headers["SIGN"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "path", "error"), [
    ("binance", "/papi/v1/account", BinanceApiError), ("gate", "/spot/accounts", httpx.ReadTimeout),
])
async def test_exhausted_read_returns_last_error_after_three_attempts(exchange, venue, path, error):
    client, requests = exchange(venue, [httpx.ConnectError("down"), httpx.ReadError("reset"), httpx.ReadTimeout("slow")])
    try:
        with pytest.raises(error, match="slow") as caught:
            await client.raw_get(path)
    finally:
        await client.aclose()
    assert len(requests) == 3
    if venue == "binance":
        assert caught.value.status_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "path", "error"), [
    ("binance", "/api/v3/account", BinanceApiError), ("gate", "/spot/accounts", GateApiHttpError),
])
@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_http_errors_preserve_status_without_transport_retry(exchange, venue, path, error, status):
    client, requests = exchange(venue, [httpx.Response(status, json={"msg": "rejected"})])
    try:
        with pytest.raises(error) as caught:
            await client.raw_get(path)
    finally:
        await client.aclose()
    assert caught.value.status_code == status and len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "path"), [("binance", "/fapi/v2/account"), ("gate", "/spot/accounts")])
async def test_cancellation_propagates_on_first_attempt(exchange, venue, path):
    client, requests = exchange(venue, [asyncio.CancelledError()])
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.raw_get(path)
    finally:
        await client.aclose()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_gate_stock_page_transport_and_rate_limit_share_one_budget(exchange):
    client, requests = exchange("gate", [
        httpx.ReadError("reset"), httpx.Response(429, json={"label": "TOO_MANY_REQUESTS"}),
        httpx.RemoteProtocolError("peer disconnected"),
    ])
    try:
        with pytest.raises(httpx.RemoteProtocolError):
            await client._stock_position_page("US")
    finally:
        await client.aclose()
    assert len(requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("time_status", [200, 503])
async def test_signed_queries_share_clock_probe_and_refresh_after_expiry(monkeypatch, time_status):
    from types import SimpleNamespace
    from opentradeledger.adapters.binance import transport as binance

    now = 100.0
    monkeypatch.setattr(binance, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now))
    release_probe = asyncio.Event()
    probes = []
    timestamps = []

    async def respond(request):
        if request.url.path == "/api/v3/time":
            probes.append(now)
            await release_probe.wait()
            return httpx.Response(time_status, json={"serverTime": int(now * 1000) + 750})
        timestamps.append(int(request.url.params["timestamp"]))
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials("key", "secret"), client=http)
        tasks = [asyncio.create_task(client.raw_get("/papi/v1/account")) for _ in range(4)]
        asyncio.get_running_loop().call_soon(release_probe.set)
        await asyncio.gather(*tasks)
        await client.raw_get("/papi/v1/account")
        assert probes == [100.0]
        assert timestamps == [100750 if time_status == 200 else 100000] * 5
        now += 60 if time_status == 200 else 5
        time_status = 200
        await client.raw_get("/papi/v1/account")
        assert probes == [100.0, now]
        assert timestamps[-1] == int(now * 1000) + 750
