"""Use blocked fake readers to verify isolation without exchange keys or network access."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import pytest

from opentradeledger.adapters.base import AdapterMeta, BaseExchangeAdapter, VenueSyncOutcome
from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.sync_manager import SyncManager
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord


class Reader(BaseExchangeAdapter):
    def __init__(self, venue):
        self.meta = AdapterMeta(venue_id=venue, display_name=venue, display_name_zh=venue, color_token=venue)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.calls = []
        self.closed = []
        self.fail = False

    def create_client(self, cred):
        async def close():
            self.closed.append(cred.venue_id)

        return SimpleNamespace(account=cred.venue_id, aclose=close)

    async def test_connection(self, cred):
        return {"ok": True, "remote_uid": cred.remote_uid}

    async def sync_venue(self, client, store, *, now_s, force_full):
        self.calls.append(client.account)
        self.entered.set()
        await self.release.wait()
        if self.fail:
            raise TimeoutError("synthetic timeout")
        return VenueSyncOutcome(100, False, (1,), (1,))


def setup_manager(path, *accounts):
    vault = CredentialVault(path)
    store = LedgerStore(path)
    registry = AdapterRegistry()
    for account in accounts:
        venue = account.split("__", 1)[0]
        if not registry.get(venue):
            registry.register(Reader(venue))
        vault.upsert(ExchangeCredentialRecord(
            venue_id=account, api_key="test", account_role="master", remote_uid=account,
        ))
    return SyncManager(store=store, vault=vault, registry=registry, ledger_service=LedgerService(store, vault, registry))


@pytest.mark.asyncio
async def test_slow_exchange_does_not_block_another_or_overwrite_its_schedule(tmp_path):
    manager = setup_manager(tmp_path, "alpha", "alpha__child", "beta")
    slow, fast = manager.registry.get("alpha"), manager.registry.get("beta")
    slow.release.clear()
    batch = asyncio.create_task(manager.sync_all(force_all=True))
    try:
        await asyncio.wait_for(slow.entered.wait(), 2)
        await asyncio.wait_for(fast.entered.wait(), 2)
        assert slow.calls == ["alpha"]
        reply = await asyncio.wait_for(manager.sync_all(venue_id="beta"), 2)
        assert list(reply["venues"]) == ["beta"]
        assert manager.ledger_service.syncing
        saved = manager.get_schedule_summary()["venues"]["beta"]
        assert manager.store.get_meta("last_sync_ms") > 0
    finally:
        slow.release.set()
        result = await batch
    assert list(result["venues"]) == ["alpha", "alpha__child", "beta"]
    assert slow.calls == ["alpha", "alpha__child"]
    assert fast.calls == ["beta", "beta"]
    assert result["schedule"]["venues"]["beta"] == saved
    assert not manager.ledger_service.syncing


@pytest.mark.asyncio
async def test_background_keeps_polling_other_exchanges_and_cancels_cleanly(tmp_path):
    manager = setup_manager(tmp_path, "alpha", "beta")
    slow, fast = manager.registry.get("alpha"), manager.registry.get("beta")
    slow.release.clear()
    manager.poll_interval_sec = 0.05
    await manager.start()
    try:
        await asyncio.wait_for(slow.entered.wait(), 2)
        await asyncio.wait_for(fast.entered.wait(), 2)
        fast.entered.clear()
        manager.store.set_meta("sync_schedule", {})  # Simulate the next due time.
        await asyncio.wait_for(fast.entered.wait(), 2)
        assert slow.calls == ["alpha"]
    finally:
        stop = asyncio.create_task(manager.stop())
        done, _ = await asyncio.wait({stop}, timeout=2)
        assert stop in done, "Stopping must cancel active requests without an external timeout"
        await stop
    assert slow.closed == ["alpha"]
    assert not manager.ledger_service.syncing
    assert not manager.get_schedule_summary()["background_running"]
    slow.release.set()
    assert (await asyncio.wait_for(manager.sync_all(venue_id="alpha"), 2))["venues"]["alpha"]["ok"]


@pytest.mark.asyncio
async def test_concurrency_is_bounded_and_timeout_stays_local(tmp_path):
    manager = setup_manager(tmp_path, "alpha", "beta", "delta", "gamma")
    readers = manager.registry.iter_adapters()
    for reader in readers:
        reader.release.clear()
    readers[0].fail = True
    batch = asyncio.create_task(manager.sync_all(force_all=True))
    try:
        async with asyncio.timeout(2):
            while sum(len(r.calls) for r in readers) < 3:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert sum(len(r.calls) for r in readers) == 3
    finally:
        for reader in readers:
            reader.release.set()
        result = await batch
    assert Counter(v["ok"] for v in result["venues"].values()) == {True: 3, False: 1}
    assert set(result["schedule"]["venues"]) == {"beta", "delta", "gamma"}
    assert all(r.calls == r.closed for r in readers)


@pytest.mark.asyncio
async def test_queued_sync_rereads_credentials_after_removal(tmp_path):
    manager = setup_manager(tmp_path, "alpha", "alpha__child")
    async with manager.credential_change("alpha__child", None):
        queued = asyncio.create_task(manager.sync_all(venue_id="alpha__child"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not queued.done()
        manager.vault.delete("alpha__child")
    assert (await asyncio.wait_for(queued, 2))["status"] == "no_accounts"
    assert manager.registry.get("alpha").calls == []


@pytest.mark.asyncio
async def test_deletion_during_another_sync_is_not_undone(tmp_path):
    manager = setup_manager(tmp_path, "alpha", "beta")
    await manager.sync_all(venue_id="beta")
    slow = manager.registry.get("alpha")
    slow.release.clear()
    batch = asyncio.create_task(manager.sync_all(venue_id="alpha"))
    try:
        await asyncio.wait_for(slow.entered.wait(), 2)
        async with asyncio.timeout(2):
            async with manager.credential_change("beta", None):
                manager.store.purge_venue_data("beta")
                manager.vault.delete("beta")
    finally:
        slow.release.set()
        await batch
    assert set(manager.get_schedule_summary()["venues"]) == {"alpha"}


@pytest.mark.asyncio
async def test_cancelled_onboarding_restores_only_its_own_partition(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path, "alpha", "beta")
    slow = manager.registry.get("alpha")
    existing = manager.vault.get_decrypted("alpha")
    scope = manager.store.venue_scope("alpha")
    scope.set_kv("snapshot", {"marker": "original"})

    async def write_then_block(client, store, **kwargs):
        store.venue_scope("alpha").set_kv("snapshot", {"marker": "candidate"})
        slow.entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(slow, "sync_venue", write_then_block)
    add = asyncio.create_task(manager.sync_candidate_and_commit(existing.model_copy(update={"api_key": "candidate"})))
    try:
        await asyncio.wait_for(slow.entered.wait(), 2)
        assert scope.get_kv("snapshot")["marker"] == "candidate"
        await asyncio.wait_for(manager.sync_all(venue_id="beta"), 2)
    finally:
        add.cancel()
        with pytest.raises(asyncio.CancelledError):
            await add
    assert scope.get_kv("snapshot")["marker"] == "original"
    assert manager.vault.get_decrypted("alpha") == existing
    assert set(manager.get_schedule_summary()["venues"]) == {"beta"}
    assert slow.closed == ["alpha"]
    assert not manager.ledger_service.syncing
