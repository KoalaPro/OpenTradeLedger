"""Independent wallets and overlapping NAVs must agree in sync, dashboard and wallet details."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bingx.client import BingxReadOnlyClient
from opentradeledger.adapters.bingx.earn import OVERVIEW, POSITIONS, invested_units, read_wealth
from opentradeledger.adapters.bingx.sync import extract_bingx_snapshot_activity
from opentradeledger.adapters.htx.client import HtxApiError, HtxReadOnlyClient
from opentradeledger.adapters.htx.sync import extract_htx_snapshot_activity
from opentradeledger.adapters.hyperliquid.client import HyperliquidReadOnlyClient
from opentradeledger.adapters.hyperliquid.sync import extract_hyperliquid_snapshot_activity, sync_hyperliquid_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.readonly_guard import ReadOnlyViolationError
from opentradeledger.security.vault import CredentialVault


def verify(tmp_path, venue, snap, expected):
    read = {"htx": extract_htx_snapshot_activity, "bingx": extract_bingx_snapshot_activity,
            "hyperliquid": extract_hyperliquid_snapshot_activity}[venue]
    assert read(snap)[0] == expected
    store = LedgerStore(tmp_path)
    store.venue_scope(venue).set_kv("snapshot", snap)
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)
    dash = service.get_dashboard(range_key="all")
    assert dash["summary"]["total_equity_usd"] == expected
    assert sum(dash["equity_breakdown"].values()) == pytest.approx(expected)
    assert not dash["trades"]
    assert dash["exchanges"][0]["net_principal_usd"] == 0
    return dash


@pytest.mark.asyncio
async def test_htx_earn_stock_savings_duplicates_and_spot(tmp_path):
    calls = []
    def handler(req):
        calls.append(req.url.path)
        assert req.method == "GET"
        if req.url.path.endswith("/accounts"):
            data = [{"id": 1, "type": "spot"}, {"id": 2, "type": "deposit-earning"},
                    {"id": "2", "type": "deposit-earning"}, {"id": 3, "type": "point"}]
        elif req.url.path.endswith("/1/balance"):
            data = {"list": [{"currency": "nvda", "type": "trade", "balance": "1"},
                             {"currency": "btc", "type": "frozen", "balance": "1"}]}
        else:
            data = {"id": 2, "type": "deposit-earning", "list": [
                {"currency": "btc", "type": "bank", "balance": "2"},
                {"currency": "btc", "type": "bank", "balance": "2"},
                {"currency": "btc", "type": "lock", "balance": "1"},
                {"currency": "btc", "type": "trade", "balance": "3"},
                {"currency": "nvda", "type": "bank", "balance": "2"},
                {"currency": "usdt", "type": "trade", "balance": "2"},
                {"currency": "usdt", "type": "interest", "balance": "3"}]}
        return httpx.Response(200, json={"status": "ok", "data": data})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = HtxReadOnlyClient(api_key="k", api_secret="s", client=http)
        balances = await client.get_spot_balances()
    assert calls.count("/v1/account/accounts/2/balance") == 1
    dash = verify(tmp_path, "htx", {"spot_balances": balances, "tickers": {"BTC": 10, "NVDA": 20}}, 102)
    assert dash["extensions"]["stocks"]["holdings"][0]["shares"] == 3
    assert [(r["asset"], r["qty"]) for r in dash["spot_holdings"]] == [("BTC", 4)]


@pytest.mark.asyncio
async def test_htx_read_failure_and_racing_subscription():
    accounts = [{"id": 1, "type": "spot"}, {"id": 2, "type": "deposit-earning"}]
    balance = {"list": [{"currency": "usdt", "type": "trade", "balance": "99"}]}
    reader = SimpleNamespace(spot_get=AsyncMock(side_effect=[accounts, balance, HtxApiError("permission denied")]))
    warnings = []
    rows = await HtxReadOnlyClient.get_spot_balances(reader, warnings_out=warnings)
    assert warnings and len(rows) == 1 and rows[0]["_account_type"] == "SPOT"
    reader.spot_get = AsyncMock(side_effect=[accounts, balance, balance, {"list": []}])
    with pytest.raises(HtxApiError, match="changed"):
        await HtxReadOnlyClient.get_spot_balances(reader)


@pytest.mark.asyncio
@pytest.mark.parametrize("total,expected", [("45", 65), ("0", 20), (None, 60), ("25", 45)])
async def test_bingx_wealth_nav_replaces_details(tmp_path, total, expected):
    item = {"orderNo": "a", "investmentAsset": "NVDAX", "amount": "2", "status": 5, "apy": 20}
    def handler(req):
        assert req.method == "GET" and "signature" in req.url.params
        assert req.url.path in (OVERVIEW, POSITIONS)
        if req.url.path == OVERVIEW:
            rows = [{"accountType": "sopt", "usdtBalance": "20"}]
            if total is not None:
                rows.extend([{"accountType": "eran", "usdtBalance": total}] * 2)
            data = {"result": rows}
        else:
            data = [item, item, {**item, "orderNo": "b", "status": "5"}]
            data.extend({**item, "orderNo": str(s), "status": s} for s in (2, 4, 6, 7, 9))
        return httpx.Response(200, json={"code": 0, "data": data})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http)
        snap = await read_wealth(client, [])
        with pytest.raises(ReadOnlyViolationError):
            await client.request_readonly("POST", POSITIONS.replace("position", "order"))
    assert snap["earn_balances"] == {"NVDAX": "4"}
    snap.update(spot_balances=[{"asset": "NVDAX", "free": "1", "locked": "1", "balance": "2"}], tickers={"NVDAX": 10})
    dash = verify(tmp_path, "bingx", snap, expected)
    stock, = dash["extensions"]["stocks"]["holdings"]
    assert stock["shares"] == (6 if expected >= 60 else 2)
    assert sum(r["market_value_usd"] for r in dash["spot_wallet_balances"]) + stock["market_value_usd"] == expected


def test_conflicting_or_invalid_orders_cannot_inflate_wealth():
    order = {"orderNo": "a", "investmentAsset": "USDT", "amount": 10, "status": 5}
    assert invested_units([order, {**order, "status": 7}, order]) == {}
    for invalid in ({"amount": "NaN"}, {"orderNo": ""}, {"status": 100}):
        with pytest.raises(ValueError):
            invested_units([{**order, **invalid}])


@pytest.mark.asyncio
async def test_hyperliquid_staking_lending_vault_and_margin_are_not_extra_spot(tmp_path):
    def handler(req):
        body = json.loads(req.content)
        assert set(body) == {"user", "type"} and req.url.path == "/info"
        if body["type"] == "delegatorSummary":
            data = {"delegated": "2", "undelegated": "1", "totalPendingWithdrawal": "1", "nPendingWithdrawals": 2}
        else:
            assert body["type"] == "borrowLendUserState"
            data = {"tokenToState": [[0, {"supply": {"value": "40", "basis": 39}, "borrow": {"value": 0}}],
                                     [7, {"supply": {"value": 0}, "borrow": {"value": 3}}]]}
        return httpx.Response(200, json=data)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = HyperliquidReadOnlyClient(wallet_address="0x" + "1"*40, client=http)
        earn = await client.get_earn_state([])
        with pytest.raises(ReadOnlyViolationError):
            await client.request_info({"type": "tokenDelegate"})
    snap = {**earn, "abstraction_mode": "portfolioMargin", "clearinghouse": {"marginSummary": {"accountValue": "100"}},
            "spot": {"balances": [{"coin": "USDC", "token": 0, "total": "100", "supplied": "40"},
                                  {"coin": "HYPE", "token": 150, "total": 1},
                                  {"coin": "HYPE", "token": 1000, "total": 1},
                                  {"coin": "USDT", "token": 7, "total": "-3", "borrowed": "3"}]},
            "spot_token_prices": {"150": 10, "1000": 1}, "vault_equities": [{"vaultAddress": "0xabc", "equity": "12"}]*2}
    dash = verify(tmp_path, "hyperliquid", snap, 160)
    assert sorted(r["qty"] for r in dash["spot_holdings"]) == [1, 5]
    assert sum(r["market_value_usd"] for r in dash["spot_wallet_balances"]) == 160
    assert {r["wallet_type"] for r in dash["spot_wallet_balances"]} == {"STAKING", "SPOT", "BORROW", "VAULT"}
    assert dash["spot_wallet_balances"][0]["supplied"] == 40


@pytest.mark.asyncio
async def test_vault_outage_never_adds_cached_vault_to_redeemed_spot(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("hyperliquid")
    scope.set_kv("snapshot", {"spot": {"balances": []}, "vault_equities": [{"equity": 100}]})
    fresh = {"spot": {"balances": [{"coin": "USDC", "token": 0, "total": 100}]}, "vault_equities": [],
             "_failed_fields": ["vault_equities"], "warnings": ["vault_equities: unavailable"]}
    client = SimpleNamespace(fetch_full_snapshot=AsyncMock(return_value=fresh))
    assert (await sync_hyperliquid_venue(client, store, now_s=1800000000)).equity_usd == 100


def test_separate_lending_only_when_token_not_in_wallet(tmp_path):
    snap = {"lending": {"0": {"supplied": 60, "borrowed": 3}}, "spot": {"balances": []}}
    verify(tmp_path, "hyperliquid", snap, 57)
    snap["spot"]["balances"].append({"coin": "USDC", "total": 57})
    assert extract_hyperliquid_snapshot_activity(snap)[0] == 57


@pytest.mark.asyncio
async def test_bingx_full_sync_uses_atomic_wallet_pair_until_redemption_confirmed(tmp_path):
    from opentradeledger.adapters.bingx.sync import sync_bingx_venue
    store = LedgerStore(tmp_path)
    stage = "invested"

    def handler(req):
        path = req.url.path
        data = []
        if path.endswith("/user/balance"):
            data = [{"asset": "USDT", "equity": 10}]
        elif path == "/openApi/spot/v1/account/balance":
            data = {"balances": [{"asset": "USDT", "balance": 20 if stage == "invested" else 100}]}
        elif path in (OVERVIEW, POSITIONS) and stage == "outage":
            return httpx.Response(403)
        elif path == OVERVIEW:
            data = {"result": [{"accountType": "earn", "usdtBalance": "80" if stage == "invested" else "0"}]}
        elif path == POSITIONS and stage == "invested":
            data = [{"status": "5", "orderNo": "a", "investmentAsset": "USDT", "amount": "80"}]
        return httpx.Response(200, json={"code": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="k", api_secret="s", client=http)
        for stage in ("invested", "outage", "redeemed"):
            result = await sync_bingx_venue(client, store, now_s=1800000000)
            assert result.equity_usd == 110
            snap = store.venue_scope("bingx").get_kv("snapshot")
            assert snap["earn_total_usd"] == (0 if stage == "redeemed" else 80)
            assert bool(result.warnings) == (stage == "outage")
