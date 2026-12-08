from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.compat_creds import GateManualCredentials
from opentradeledger.adapters.gate.client import GateReadOnlyClient
from opentradeledger.adapters.gate.sync import sync_gate_venue
from opentradeledger.core.account_partition import AccountScopedStore
from opentradeledger.core.store import LedgerStore

NOW = 1_800_000_000
DAY = 86400
CHILD = "21002"
PARENT = "21001"


class Exchange:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.transfers = []
        self.unified = {"user_id": int(CHILD), "mode": "multi_currency",
                        "balances": {"BTC": {"equity": ".003"}, "USDT": {"equity": "-5"}},
                        "unified_account_total_equity": "250.31"}

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/v4")
        params = dict(request.url.params)
        assert request.method == "GET"
        if path != "/spot/tickers":
            assert request.headers["SIGN"]
        self.calls.append((path, params))
        if path in self.overrides:
            result = self.overrides[path]
            return result(params) if callable(result) else result
        if path == "/sub_accounts":
            assert params == {"type": "0"}
            data = [{"user_id": int(CHILD), "login_name": "synthetic", "password": "scrub", "email": "scrub"}]
        elif path == "/unified/accounts":
            assert params == {"sub_uid": CHILD}
            data = self.unified
        elif path == "/wallet/sub_account_transfers":
            left, right = int(params["from"]), int(params["to"])
            assert 0 <= right - left < 30 * DAY
            offset, limit = int(params["offset"]), int(params["limit"])
            data = [r for r in self.transfers if left <= int(r["timest"]) <= right][offset:offset + limit]
        elif path == "/wallet/sub_account_balances":
            data = [{"uid": CHILD, "available": {"BTC": ".001"}, "locking": {"BTC": ".002"}}]
        elif path == "/wallet/sub_account_futures_balances":
            data = [[{"uid": CHILD, "available": {"usdt": {"currency": "USDT", "total": "10", "unrealised_pnl": "-2"}}}]]
        elif path == "/wallet/sub_account_margin_balances":
            data = [{"uid": CHILD, "available": []}]
        elif path == "/wallet/sub_account_cross_margin_balances":
            data = [{"uid": CHILD, "available": {"user_id": 0}}]
        elif path == "/spot/tickers":
            assert "SIGN" not in request.headers
            data = [{"currency_pair": "BTC_USDT", "last": "80000"}]
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=data)


def make_client(http):
    client = GateReadOnlyClient(GateManualCredentials("a", "b"), client=http, clock_sec=lambda: NOW)
    # Run the real sync entry point while isolating its unrelated legacy history calls.
    for name in ("fetch_futures_closes", "fetch_futures_trades", "fetch_futures_finished_orders",
                 "fetch_partner_rebates", "fetch_spot_account_book", "fetch_stock_transactions"):
        setattr(client, name, AsyncMock(return_value=[]))
    client.fetch_stock_orders_and_deals = AsyncMock(return_value=([], []))
    client.fetch_contract_specs = AsyncMock(return_value={})
    client.fetch_live_overview_bundle = AsyncMock(return_value={
        "wallet_total": {"total": {"amount": "100"}}, "account_detail": {"user_id": int(PARENT)}})
    return client


def transfer(t=NOW - DAY, **kwargs):
    return {"timest": str(t), "uid": PARENT, "sub_account": CHILD, "sub_account_type": "spot",
            "currency": "USDT", "amount": "2.50", "direction": "to", "source": "web", **kwargs}


@pytest.mark.asyncio
async def test_partitioned_sync_and_idless_multiplicity_across_pages(tmp_path):
    ex = Exchange()
    ex.transfers = [transfer()] * 101 + [transfer(NOW - 80 * DAY, client_order_id="old", direction="from")]
    store = LedgerStore(tmp_path)
    scoped = AccountScopedStore(store, "gate__second", "gate")
    scope = scoped.venue_scope("gate")
    scope.set_kv("backfill_completed", True)  # upgrading an already-synced partition still backfills transfers
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, scoped, now_s=NOW)
        meta = scope.get_kv("gate_subaccounts", {})
        child, = meta["accounts"]
        assert (child["uid"], child["name"], child["balance_status"], Decimal(child["equity_usd"])) == (
            CHILD, "synthetic", "current", Decimal("250.31"))
        assert "scrub" not in str(meta)
        assert {(r["account_type"], r["currency"], Decimal(r["amount"])) for r in child["balances"]} == {
            ("unified", "BTC", Decimal(".003")), ("unified", "USDT", Decimal("-5"))}
        assert meta["discovery_status"] == meta["transfer_status"] == "current"
        assert meta["transfers_through_ms"] == NOW * 1000
        rows = scope.load_records("gate_subaccount_transfers")
        assert len(rows) == len({r["record_id"] for r in rows}) == 102
        assert all(r["uid"] == CHILD and Decimal(r["amount"]) == Decimal("2.50") for r in rows)
        assert rows[0]["direction"] == "from" and rows[0]["time_ms"] == (NOW - 80 * DAY) * 1000
        ex.calls.clear()
        await sync_gate_venue(client, scoped, now_s=NOW + 60)
        assert len(scope.load_records("gate_subaccount_transfers")) == 102
        bounds = [int(p["from"]) for path, p in ex.calls if path.endswith("sub_account_transfers")]
        assert bounds and min(bounds) >= NOW - 7 * DAY
    assert store.venue_scope("gate").get_kv("gate_subaccounts") is None
    assert scope.count_records("spot_account_book") == 0


@pytest.mark.asyncio
async def test_incomplete_sources_keep_prior_evidence_and_watermark(tmp_path):
    ex = Exchange()
    ex.transfers = [transfer()]
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        ex.overrides["/unified/accounts"] = httpx.Response(200, json={**ex.unified, "user_id": PARENT})
        ex.overrides["/wallet/sub_account_transfers"] = httpx.Response(403, json={"label": "FORBIDDEN"})
        await sync_gate_venue(client, store, now_s=NOW + DAY)
        meta = scope.get_kv("gate_subaccounts", {})
        child, = meta["accounts"]
        assert child["balance_status"] == "stale" and Decimal(child["equity_usd"]) == Decimal("250.31")
        assert child["balance_asof_ms"] == meta["transfers_through_ms"] == NOW * 1000
        assert meta["transfer_status"] == "stale"
        assert scope.count_records("gate_subaccount_transfers") == 1

        ex.overrides["/sub_accounts"] = httpx.Response(503, json={"label": "SERVER_ERROR"})
        await sync_gate_venue(client, store, now_s=NOW + DAY + 1)
        meta = scope.get_kv("gate_subaccounts")
        assert meta["discovery_status"] == "stale" and meta["accounts"][0]["uid"] == CHILD
        ex.overrides.clear()
        ex.unified = {**ex.unified, "balances": {}, "unified_account_total_equity": "0"}
        await sync_gate_venue(client, store, now_s=NOW + DAY + 2)
        meta = scope.get_kv("gate_subaccounts")
        assert meta["accounts"][0]["balance_status"] == meta["transfer_status"] == "current"
        assert Decimal(meta["accounts"][0]["equity_usd"]) == 0


@pytest.mark.asyncio
async def test_classic_wallets_native_balances_and_quoted_value(tmp_path):
    ex = Exchange()
    ex.unified = {"user_id": CHILD, "mode": "classic"}
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        child, = scope.get_kv("gate_subaccounts", {})["accounts"]
        assert {(r["account_type"], r["currency"], Decimal(r["amount"])) for r in child["balances"]} == {
            ("spot", "BTC", Decimal(".003")), ("futures", "USDT", Decimal("8"))}
        assert Decimal(child["equity_usd"]) == Decimal("248") and child["balance_status"] == "current"
        ex.overrides["/spot/tickers"] = httpx.Response(200, json=[])
        fresh = LedgerStore(tmp_path / "no_quotes")
        await sync_gate_venue(client, fresh, now_s=NOW + 1)
        child, = fresh.venue_scope("gate").get_kv("gate_subaccounts")["accounts"]
        assert child["balances"] and child["equity_usd"] is None and child["balance_status"] == "partial"


@pytest.mark.asyncio
async def test_master_permission_denied_and_child_key_have_distinct_status(tmp_path):
    ex = Exchange()
    ex.overrides["/sub_accounts"] = httpx.Response(403, json={"label": "FORBIDDEN", "message": "permission not open yet"})
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("account_role", "master")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        assert scope.get_kv("gate_subaccounts", {})["discovery_status"] == "unavailable"
        fresh = LedgerStore(tmp_path / "child")
        fresh.venue_scope("gate").set_kv("account_role", "subaccount")
        ex.calls.clear()
        outcome = await sync_gate_venue(client, fresh, now_s=NOW)
        assert not outcome.warnings
        assert fresh.venue_scope("gate").get_kv("gate_subaccounts", {})["discovery_status"] == "not_applicable"
        assert not any("sub_account_transfers" in path for path, _ in ex.calls)


@pytest.mark.asyncio
async def test_empty_directory_prunes_asset_and_retains_historical_only_names(tmp_path):
    ex = Exchange()
    ex.transfers = [transfer()]
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        ex.overrides["/sub_accounts"] = httpx.Response(200, json=[])
        await sync_gate_venue(client, store, now_s=NOW + DAY)
        meta = scope.get_kv("gate_subaccounts")
        child, = meta["accounts"]
        assert meta["discovery_asof_ms"] == (NOW + DAY) * 1000
        assert meta["discovery_status"] == "current" and not child["discovered"]
        assert child["name"] == "synthetic" and child["equity_usd"] is None and not child["balances"]
        ex.overrides["/sub_accounts"] = httpx.Response(503, json={})
        await sync_gate_venue(client, store, now_s=NOW + DAY + 60)
        assert scope.get_kv("gate_subaccounts")["discovery_status"] == "stale"
        assert scope.get_kv("gate_subaccounts")["discovery_asof_ms"] == (NOW + DAY) * 1000


@pytest.mark.asyncio
async def test_incomplete_page_retries_without_duplicating_partial_transfers(tmp_path):
    ex = Exchange()
    ex.transfers = [transfer()] * 101
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")

    def truncated(params):
        inside = int(params["from"]) <= NOW - DAY <= int(params["to"])
        if inside and int(params["offset"]):
            return httpx.Response(503, json={"label": "SERVER_ERROR"})
        return httpx.Response(200, json=ex.transfers[:100] if inside else [])

    ex.overrides["/wallet/sub_account_transfers"] = truncated
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        meta = scope.get_kv("gate_subaccounts")
        assert meta["transfer_status"] == "stale" and meta["transfers_through_ms"] < (NOW - DAY) * 1000
        assert not scope.count_records("gate_subaccount_transfers")
        ex.overrides.clear()
        ex.calls.clear()
        await sync_gate_venue(client, store, now_s=NOW + 80 * DAY)
        assert min(int(p["from"]) for path, p in ex.calls if path.endswith("sub_account_transfers")) == meta["transfer_retry_from_sec"]
        assert scope.count_records("gate_subaccount_transfers") == 101
        ex.transfers.append(transfer(NOW + 79 * DAY, uid="20000"))
        await sync_gate_venue(client, store, now_s=NOW + 80 * DAY + 60)
        assert scope.get_kv("gate_subaccounts")["transfer_status"] == "stale"
        assert scope.count_records("gate_subaccount_transfers") == 101


@pytest.mark.asyncio
async def test_partial_wallet_and_unverified_unified_mode_never_consolidated(tmp_path):
    ex = Exchange()
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    ex.overrides["/unified/accounts"] = httpx.Response(403, json={"label": "FORBIDDEN"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        row, = scope.get_kv("gate_subaccounts")["accounts"]
        assert row["balances"] and row["balance_status"] == "partial" and row["equity_usd"] is None
        ex.unified = {"mode": "classic", "user_id": CHILD}
        ex.overrides.clear()
        ex.overrides["/wallet/sub_account_cross_margin_balances"] = httpx.Response(403, json={"label": "FORBIDDEN"})
        await sync_gate_venue(client, store, now_s=NOW + 60)
        row, = scope.get_kv("gate_subaccounts")["accounts"]
        assert row["balance_status"] == "partial" and row["equity_usd"] is None
        ex.overrides.clear()
        ex.unified = {**ex.unified, "mode": "undocumented", "unified_account_total_equity": "123",
                      "balances": {"BTC": {"equity": "1"}}}
        await sync_gate_venue(client, store, now_s=NOW + 61)
        assert scope.get_kv("gate_subaccounts")["accounts"][0]["equity_usd"] is None


@pytest.mark.asyncio
async def test_classic_placeholder_wallet_and_missing_locked_amount(tmp_path):
    ex = Exchange()
    ex.unified = {"user_id": CHILD, "mode": "classic"}
    ex.overrides["/wallet/sub_account_futures_balances"] = httpx.Response(200, json=[
        {"uid": CHILD, "available": {"usd": {}, "usdt": {"user": int(CHILD), "total": "10", "unrealised_pnl": "-2"}}}])
    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        await sync_gate_venue(client, store, now_s=NOW)
        child, = store.venue_scope("gate").get_kv("gate_subaccounts")["accounts"]
        assert child["balance_status"] == "current" and Decimal(child["equity_usd"]) == Decimal("248")
        ex.overrides["/wallet/sub_account_balances"] = httpx.Response(
            200, json=[{"uid": CHILD, "available": {"BTC": ".001"}}])
        fresh = LedgerStore(tmp_path / "older_schema")
        await sync_gate_venue(client, fresh, now_s=NOW + 1)
        child, = fresh.venue_scope("gate").get_kv("gate_subaccounts")["accounts"]
        assert child["balance_status"] == "partial" and child["equity_usd"] is None
        assert any(row["currency"] == "BTC" for row in child["balances"])


@pytest.mark.asyncio
async def test_native_unified_balances_survive_absent_total(tmp_path):
    ex = Exchange()
    ex.unified.pop("unified_account_total_equity")
    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        await sync_gate_venue(make_client(http), store, now_s=NOW)
        child, = store.venue_scope("gate").get_kv("gate_subaccounts")["accounts"]
        assert child["balances"] and child["balance_status"] == "partial" and child["equity_usd"] is None


@pytest.mark.asyncio
async def test_known_child_with_successful_empty_directory_avoids_master_only_transfer_probe(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("account_role", "subaccount")
    ex = Exchange()
    ex.overrides["/sub_accounts"] = httpx.Response(200, json=[])
    ex.overrides["/wallet/sub_account_transfers"] = httpx.Response(403, json={"label": "FORBIDDEN"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        out = await sync_gate_venue(make_client(http), store, now_s=NOW)
        assert not out.warnings and not any(path.endswith("sub_account_transfers") for path, _ in ex.calls)
        assert scope.get_kv("gate_subaccounts")["discovery_status"] == "not_applicable"


@pytest.mark.asyncio
async def test_wallet_transfer_read_permission_independent_of_directory_permission(tmp_path):
    store = LedgerStore(tmp_path)
    ex = Exchange()
    ex.transfers = [transfer()]
    ex.overrides["/sub_accounts"] = httpx.Response(403, json={"label": "FORBIDDEN"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        await sync_gate_venue(make_client(http), store, now_s=NOW)
        meta = store.venue_scope("gate").get_kv("gate_subaccounts")
        assert meta["discovery_status"] == "unavailable" and meta["transfer_status"] == "current"
        row, = meta["accounts"]
        assert not row["discovered"] and row["equity_usd"] is None and row["uid"] == CHILD


@pytest.mark.asyncio
async def test_direct_classic_key_replaces_old_unified_snapshot_only_on_explicit_not_open(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    old = {"unified_account_total_equity": "900", "balances": {"USDT": {"equity": "900"}}}
    scope.set_kv("live_bundle", {"unified": old})
    scope.set_kv("account_role", "subaccount")
    message = "API key does not have read permission"
    wallet_blocked = False

    def handler(request):
        path = request.url.path.removeprefix("/api/v4")
        if path == "/unified/accounts":
            return httpx.Response(403, json={"status": 403, "label": "REQUEST_FORBIDDEN", "message": message})
        if path == "/sub_accounts":
            return httpx.Response(403, json={"label": "FORBIDDEN", "message": "main account only"})
        if wallet_blocked and path in ("/wallet/total_balance", "/futures/usdt/accounts"):
            return httpx.Response(403, json={"label": "FORBIDDEN", "message": "no permission"})
        if path == "/wallet/total_balance":
            data = {"total": {"currency": "USDT", "amount": "120"}}
        elif path == "/futures/usdt/accounts":
            data = {"user": int(CHILD), "total": "20", "available": "20"}
        elif path == "/account/detail":
            data = {"user_id": int(CHILD)}
        elif path == "/stock/users/assets":
            data = {}
        elif path.startswith("/stock/") or path == "/copy_trading/positions":
            data = {"data": {"list": []}}
        else:
            data = []
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GateReadOnlyClient(GateManualCredentials("a", "b"), client=http, clock_sec=lambda: NOW)
        restricted = await sync_gate_venue(client, store, now_s=NOW)
        assert any(w.startswith("unified:") for w in restricted.warnings)
        assert scope.get_kv("live_bundle")["unified"] == old
        message = "Please open the Unified Account"
        classic = await sync_gate_venue(client, store, now_s=NOW + 10)
        assert classic.warnings == [] and classic.equity_usd == 120
        assert scope.get_kv("live_bundle")["unified"] == {"mode": "classic", "balances": {}}
        from opentradeledger.adapters.gate.client import GateApiHttpError
        wallet_blocked = True
        with pytest.raises(GateApiHttpError):
            await sync_gate_venue(client, LedgerStore(tmp_path / "denied"), now_s=NOW + 11)


@pytest.mark.asyncio
async def test_generic_directory_permission_does_not_identify_key_as_subaccount():
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.security.vault import ExchangeCredentialRecord
    message = "permission not open yet"

    def handler(req):
        path = req.url.path.removeprefix("/api/v4")
        if path == "/sub_accounts":
            return httpx.Response(403, json={"label": "FORBIDDEN", "message": message})
        if path == "/wallet/total_balance":
            return httpx.Response(200, json={"total": {"amount": "1"}})
        assert path == "/account/detail"
        return httpx.Response(200, json={"user_id": int(CHILD)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = build_default_registry().get("gate")
        adapter.create_client = lambda _: GateReadOnlyClient(GateManualCredentials("a", "b"), client=http)
        cred = ExchangeCredentialRecord(venue_id="gate", api_key="a", api_secret="b")
        result = await adapter.probe_identity(cred, raise_on_transient=True)
        assert result["remote_uid"] == CHILD and not result.get("account_role")
        message = "Only the main account can access the endpoint"
        assert (await adapter.probe_identity(cred))["account_role"] == "subaccount"


@pytest.mark.asyncio
async def test_normal_sync_repairs_legacy_role_from_current_matching_uid_only(tmp_path):
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.ledger_service import LedgerService
    from opentradeledger.core.sync_manager import SyncManager
    from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord
    store = LedgerStore(tmp_path)
    vault = CredentialVault(tmp_path)
    reg = build_default_registry()
    manager = SyncManager(store=store, vault=vault, registry=reg,
                          ledger_service=LedgerService(store, vault, reg, default_demo_mode=False))
    scope = store.venue_scope("gate")
    scope.set_kv("account_role", "subaccount")
    scope.set_kv("account_uid", PARENT)
    cred = ExchangeCredentialRecord(venue_id="gate", api_key="a", api_secret="b", remote_uid=PARENT,
                                    account_role="subaccount")
    vault.upsert(cred)
    ex = Exchange()
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        reg.get("gate").create_client = lambda _: make_client(http)
        await manager.sync_all(venue_id="gate")
        assert scope.get_kv("account_role") == "master"
        assert vault.list_decrypted()[0].account_role == "master"


@pytest.mark.asyncio
@pytest.mark.parametrize("old_role", ["master", ""])
async def test_existing_direct_child_uid_from_parent_directory_skips_parent_endpoints(tmp_path, old_role):
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.ledger_service import LedgerService
    from opentradeledger.core.sync_manager import SyncManager
    from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord

    store = LedgerStore(tmp_path)
    vault = CredentialVault(tmp_path)
    reg = build_default_registry()
    manager = SyncManager(store=store, vault=vault, registry=reg,
                          ledger_service=LedgerService(store, vault, reg, default_demo_mode=False))
    parent = store.venue_scope("gate__parent")
    parent.set_kv("account_uid", PARENT)
    parent.set_kv("gate_subaccounts", {"discovery_status": "current", "discovery_asof_ms": NOW * 1000,
                                      "accounts": [{"uid": CHILD, "discovered": True}]})
    scope = store.venue_scope("gate__child")
    scope.set_kv("account_uid", CHILD)
    scope.set_kv("account_role", old_role)  # older installations may carry an incorrect or missing role
    scope.set_kv("gate_subaccounts", {"discovery_status": "current", "discovery_asof_ms": NOW * 1000, "accounts": []})
    vault.upsert(ExchangeCredentialRecord(venue_id="gate__child", adapter_id="gate", api_key="a", api_secret="b",
                                          remote_uid=CHILD, account_role=old_role))
    ex = Exchange()
    ex.overrides["/sub_accounts"] = httpx.Response(200, json=[])
    ex.overrides["/wallet/sub_account_transfers"] = httpx.Response(403, json={"label": "FORBIDDEN"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        client.fetch_live_overview_bundle = AsyncMock(return_value={
            "wallet_total": {"total": {"amount": "10"}}, "account_detail": {"user_id": int(CHILD)}})
        reg.get("gate").create_client = lambda _: client
        await manager.sync_all(venue_id="gate__child")
    assert not ex.calls
    assert scope.get_kv("gate_subaccounts")["discovery_status"] == "not_applicable"
    assert scope.get_kv("account_role") == vault.list_decrypted()[0].account_role == "subaccount"


@pytest.mark.asyncio
async def test_empty_gate_directory_does_not_classify_verified_uid_as_master():
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.security.vault import ExchangeCredentialRecord

    def handler(req):
        payload = {"/api/v4/sub_accounts": [], "/api/v4/account/detail": {"user_id": CHILD},
                   "/api/v4/wallet/total_balance": {"total": {"amount": "10"}}}
        return httpx.Response(200, json=payload[req.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = build_default_registry().get("gate")
        adapter.create_client = lambda _: GateReadOnlyClient(GateManualCredentials("a", "b"), client=http)
        result = await adapter.test_connection(ExchangeCredentialRecord(venue_id="gate", api_key="a", api_secret="b"))
        assert result["remote_uid"] == CHILD and not result.get("account_role")
