import httpx
import pytest

from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.compat_creds import BitgetCredentials, MexcCredentials
from opentradeledger.adapters.mexc.client import MexcReadOnlyClient
from opentradeledger.adapters.registry import BitgetAdapter, MexcAdapter
from opentradeledger.security.vault import ExchangeCredentialRecord


@pytest.mark.asyncio
async def test_bitget_uta_uid_without_inferred_parent(monkeypatch):
    def respond(request):
        if request.url.path == "/api/v2/spot/account/info":
            return httpx.Response(400, json={"code": "40085", "msg": "Unsupported for UTA"})
        data = {
            "/api/v3/account/assets": {"accountEquity": "10"},
            "/api/v3/account/settings": {"uid": "314159", "accountMode": "unified"},
        }[request.url.path]
        return httpx.Response(200, json={"code": "00000", "data": data})

    adapter = BitgetAdapter()
    credential = ExchangeCredentialRecord(venue_id="bitget", api_key="k", api_secret="s", passphrase="p")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials(api_key="k", api_secret="s", passphrase="p"), http_client=http)
        monkeypatch.setattr(adapter, "create_client", lambda _: client)
        info = await adapter.test_connection(credential)
    assert info.get("remote_uid") == "314159"
    assert not info.get("account_role")


@pytest.mark.asyncio
async def test_mexc_uid_when_spot_account_contains_only_balances(monkeypatch):
    def respond(request):
        assert request.method == "GET" and request.headers["X-MEXC-APIKEY"] == "k"
        assert "signature" in request.url.params
        data = {"/api/v3/account": {"balances": []}, "/api/v3/uid": {"uid": "271828"}}[request.url.path]
        return httpx.Response(200, json=data)

    adapter = MexcAdapter()
    credential = ExchangeCredentialRecord(venue_id="mexc", api_key="k", api_secret="s")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http)
        monkeypatch.setattr(adapter, "create_client", lambda _: client)
        info = await adapter.test_connection(credential)
    assert info.get("remote_uid") == "271828"
