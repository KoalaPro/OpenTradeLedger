from types import SimpleNamespace

from opentradeledger.core.family_sync import persist_family
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.subaccounts import consolidate_family_equity, family_view


def child(uid, amount="30"):
    return {
        "uid": uid,
        "name": "test",
        "balance_status": "current",
        "balances": [{"account_type": "spot", "currency": "USDT", "amount": amount}],
        "equity_usd": amount,
        "balance_scope": "spot",
    }


def result(children, transfers=(), **changes):
    return dict(
        discovery_status="current",
        transfer_status="current",
        accounts=children,
        transfers=list(transfers),
        **changes,
    )


def test_replay_and_partial_sync_preserve_last_known_balance_and_history(tmp_path):
    scope = LedgerStore(tmp_path).venue_scope("okx")
    uid = "4567890123"
    receipt = {
        "uid": uid,
        "record_id": "private@receipt",
        "currency": "USDT",
        "amount": "30",
        "direction": "to",
        "status": "success",
        "time_ms": 9000,
    }
    first = result(
        [child(uid)], [receipt], transfers_from_ms=1000, transfers_through_ms=10000
    )
    for _ in range(2):
        persist_family(scope, "okx", first, 10)
    persist_family(
        scope,
        "okx",
        {
            "discovery_status": "unavailable",
            "transfer_status": "partial",
            "transfers": [],
            "accounts": [],
            "transfers_through_ms": 20000,
        },
        20,
    )
    view = family_view(scope, {uid}, "okx")
    assert view["discovery_status"] == "stale"
    assert scope.get_kv("okx_subaccounts")["transfers_through_ms"] == 10000
    (row,) = view["accounts"]
    assert (
        row["connected"]
        and row["balances_status"] == "stale"
        and row["equity_usd"] == "30"
    )
    assert (
        len(row["transfers"]) == 1
        and uid not in str(view)
        and "private@" not in str(view)
    )
    persist_family(scope, "okx", result([]), 30)
    assert family_view(scope, set(), "okx")["accounts"][0]["discovered"] is False


def test_per_venue_equity_and_direct_child_principal(tmp_path):
    store = LedgerStore(tmp_path)

    def target(venue, account, uid, equity, principal):
        store.venue_scope(account).set_kv("account_uid", uid)
        adapter = SimpleNamespace(meta=SimpleNamespace(venue_id=venue))
        card = {"equity_usd": equity, "net_principal_usd": principal}
        return adapter, account, SimpleNamespace(exchange_card=card)

    parent = target("mexc", "mexc", "parent", 70, 100)
    other = target("okx", "okx", "child", 50, 50)
    sub = target("mexc", "mexc__abcd1234", "child", 30, 30)
    sub[2].exchange_card["net_principal_basis"] = "equity_estimate"
    creds = {
        a: SimpleNamespace(remote_uid="", account_role="")
        for _, a, _ in [parent, sub, other]
    }
    scope = store.venue_scope("mexc")
    persist_family(scope, "mexc", result([child("child")]), 10)
    consolidate_family_equity(store, [parent, other], creds)
    assert (
        parent[2].exchange_card["equity_usd"],
        other[2].exchange_card["equity_usd"],
    ) == (100, 50)
    parent[2].exchange_card = {"equity_usd": 70, "net_principal_usd": 100}
    consolidate_family_equity(store, [parent, sub, other], creds)
    assert sum(b.exchange_card["equity_usd"] for _, _, b in [parent, sub]) == 100
    assert sum(b.exchange_card["net_principal_usd"] for _, _, b in [parent, sub]) == 100
    assert sub[2].exchange_card["net_principal_incomplete"] is True


def test_peers_cannot_cross_master_or_venue(tmp_path):
    from opentradeledger.core.subaccounts import verified_family_peers

    store = LedgerStore(tmp_path)
    targets = []
    creds = {}
    for venue, account, uid, members in [
        ("bybit", "bybit", "10", ["42", "43"]),
        ("bybit", "bybit__other", "20", ["32"]),
        ("bybit", "bybit__direct", "42", []),
        ("okx", "okx", "42", ["99"]),
    ]:
        targets.append((SimpleNamespace(meta=SimpleNamespace(venue_id=venue)), account))
        creds[account] = SimpleNamespace(remote_uid=uid)
        if members:
            persist_family(
                store.venue_scope(account),
                venue,
                result([child(u) for u in members]),
                10,
            )
    peers = verified_family_peers(store, targets, creds)
    assert peers["bybit"] == {"42", "43"}
    assert peers["bybit__direct"] == {"10", "43"}
    assert peers["okx"] == {"99"}
    assert peers["bybit__other"] == {"32"}


def test_normal_sync_and_public_api_share_the_same_partition(tmp_path, monkeypatch):
    import asyncio

    from fastapi.testclient import TestClient
    from opentradeledger.adapters.registry import MexcAdapter
    from opentradeledger.api.app import create_app
    from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord

    store = LedgerStore(tmp_path)
    credential = ExchangeCredentialRecord(
        venue_id="mexc", remote_uid="78560000", api_key="fixture", api_secret="fixture"
    )
    CredentialVault(tmp_path).upsert(credential)
    adapter = MexcAdapter()
    client = adapter.create_client(credential)

    async def sync(client, bound, **kwargs):
        bound.venue_scope("mexc").set_kv("account_uid", credential.remote_uid)
        return SimpleNamespace(mode="incremental")

    async def reader(client, now_s, previous):
        assert previous["parent_uid"] == credential.remote_uid
        row = child("4567890123")
        row["name"] = "UID 4567890123"
        return result([row])

    monkeypatch.setattr(adapter, "sync_venue", sync)
    monkeypatch.setattr(adapter, "fetch_family", reader)

    async def run():
        try:
            return await adapter.sync_with_subaccounts(
                client,
                store.for_account("mexc", "mexc"),
                now_s=1000,
                force_full=True,
                identity={},
            )
        finally:
            await client.aclose()

    assert asyncio.run(run()).mode == "incremental"
    api = TestClient(
        create_app(
            data_dir=tmp_path,
            enable_background_sync=False,
            require_auth=False,
            auto_prompt_setup=False,
        )
    )
    parent = next(
        a
        for a in api.get("/api/v1/exchanges").json()["adapters"]
        if a["venue_id"] == "mexc"
    )
    (row,) = parent["accounts"][0]["subaccounts"]["accounts"]
    assert (
        row["balance_scope"] == "spot"
        and row["equity_usd"] == "30"
        and "4567890123" not in str(row)
    )


def test_fresh_main_read_supersedes_disconnected_child_equity(tmp_path):
    store = LedgerStore(tmp_path)
    adapter = SimpleNamespace(meta=SimpleNamespace(venue_id="okx"))
    parent = SimpleNamespace(exchange_card={"equity_usd": 70, "net_principal_usd": 100})
    old = SimpleNamespace(exchange_card={"equity_usd": 50, "net_principal_usd": 0})
    scope = store.venue_scope("okx")
    scope.set_kv("account_uid", "master")
    store.venue_scope("okx__arch").set_kv("account_uid", "child")
    persist_family(scope, "okx", result([child("child", "30")]), 20)
    consolidate_family_equity(
        store,
        [(adapter, "okx", parent), (adapter, "okx__arch", old)],
        {"okx": SimpleNamespace(remote_uid="master", account_role="master")},
    )
    assert parent.exchange_card["equity_usd"] + old.exchange_card["equity_usd"] == 100
    assert parent.exchange_card["net_principal_incomplete"]
