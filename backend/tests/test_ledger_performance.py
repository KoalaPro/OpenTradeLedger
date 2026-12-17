import asyncio
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from opentradeledger.api.app import create_app
from opentradeledger.core.copy_watcher import PublicCopyWatcherClient
from opentradeledger.core.lead_performance import PerformanceCache
from opentradeledger.core.store import LedgerStore


def test_nested_reads_are_isolated_and_connection_is_closed_on_exit(tmp_path):
    store = LedgerStore(tmp_path)
    venue = store.venue_scope("gate")
    venue.set_kv("key", 1)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        with store.read_connection() as first:
            with store.read_connection() as second:
                assert first is second
                assert venue.get_kv("key") == 1
                first.execute("DELETE FROM otl_venue_kv")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        first.execute("SELECT 1")
    venue.set_kv("key", 2)
    with store.read_connection() as third:
        assert third is not first
        assert venue.get_kv("key") == 2


def test_large_ledger_reads_negotiate_compression(tmp_path):
    app = create_app(data_dir=tmp_path, demo_mode=True, enable_background_sync=False,
                     require_auth=False, auto_prompt_setup=False)
    with TestClient(app) as client:
        for path in ("/api/v1/dashboard", "/api/v1/extensions/copy-watcher"):
            response = client.get(path, headers={"accept-encoding": "gzip"})
            assert response.headers["content-encoding"] == "gzip"
            assert int(response.headers["content-length"]) < len(response.content)
            plain = client.get(path, headers={"accept-encoding": "identity"})
            assert "content-encoding" not in plain.headers
            assert plain.json().keys() == response.json().keys()
        assert "content-encoding" not in client.get("/api/v1/settings").headers


@pytest.mark.asyncio
async def test_lead_reads_overlap_but_never_exceed_three_public_requests():
    active = maximum = count = 0

    async def handler(request):
        nonlocal active, maximum, count
        active += 1
        maximum = max(maximum, active)
        count += 1
        await asyncio.sleep(0)
        active -= 1
        metric = request.url.params.get("dataType")
        data = [{"dateTime": 1710000000000, "dataType": metric, "value": 1}] if metric else {
            "roi": 1, "pnl": 1, "mdd": 0,
        }
        return httpx.Response(200, json={"code": "000000", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        cache = PerformanceCache(lambda: PublicCopyWatcherClient(client=transport))
        results = await asyncio.gather(*(cache.get(pid, 90, False) for pid in ("1", "1", "2", "3")))
        assert all(row["roi"] == 1 for row in results)
        assert count == 9 and maximum == 3


def test_repeat_import_skips_identical_writes_but_preserves_batch_count(tmp_path):
    store = LedgerStore(tmp_path)
    venue = store.venue_scope("gate")

    def put(ts, price, *, keep=False):
        return venue.upsert_records(
            "fills", [{"id": "a", "price": price}], key_fn=lambda row: row["id"],
            ts_fn=lambda _: ts, keep_existing=keep,
        )

    with store.read_connection() as reader:
        def version():
            return reader.execute("PRAGMA data_version").fetchone()[0]

        assert put(1, "10") == 1
        initial = version()
        assert put(1, "10") == put(2, "11", keep=True) == 1
        assert version() == initial
        assert put(2, "10") == 1
        moved = version()
        assert moved != initial
        assert put(2, "11") == 1
        assert version() != moved


def test_single_snapshot_preserves_sync_time_and_account_scope(tmp_path):
    store = LedgerStore(tmp_path)
    for key in ("gate", "bitget"):
        store.upsert_plugin_snapshot(key, {"exchange": key}, merge_history=False)
    snapshots = store.load_plugin_snapshots()
    assert set(snapshots) == {"gate", "bitget"}
    assert snapshots["gate"]["_synced_ms"] > 0
    assert store.load_plugin_snapshots("gate") == {"gate": snapshots["gate"]}
    assert store.venue_scope("gate").get_kv("snapshot") == snapshots["gate"]
    assert store.load_plugin_snapshots("missing") == {}


def test_partition_index_preserves_primary_order_and_separates_adapters(tmp_path):
    store = LedgerStore(tmp_path)
    store.venue_scope("gate__z").set_kv("label", "z")
    store.venue_scope("gate").set_kv("label", "main")
    store.upsert_plugin_snapshot("gate__a", {"n": 1})
    store.upsert_plugin_snapshot("gate", {"n": 2})
    store.venue_scope("gateio").upsert_records("fills", [{"id": "a"}], key_fn=lambda r: r["id"], ts_fn=lambda _: 1)
    assert store.partition_accounts_by_adapter() == {
        "gate": ["gate", "gate__a", "gate__z"], "gateio": ["gateio"],
    }
    assert store.list_partition_account_ids("GATE__z") == ["gate", "gate__a", "gate__z"]
    assert store.list_partition_account_ids("missing") == []
