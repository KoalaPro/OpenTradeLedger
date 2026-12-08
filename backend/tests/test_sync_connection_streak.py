"""Connection health as observed through sync runs, manual tests and restored state."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from opentradeledger.adapters.base import AdapterMeta, BaseExchangeAdapter, VenueSyncOutcome
from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.api.app import create_app
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.sync_manager import SyncManager
from opentradeledger.core.venue_health import humanize_exchange_error
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord


class TestVenue(BaseExchangeAdapter):
    __test__ = False
    meta = AdapterMeta(venue_id="venue", display_name="Venue", display_name_zh="Venue", color_token="gate")

    def __init__(self):
        self.failures = {}
        self.fail_after_sync = False

    def create_client(self, cred):
        return cred.venue_id

    async def test_connection(self, cred):
        failure = self.failures.get(cred.venue_id)
        if failure:
            raise failure
        return {"ok": True}

    async def sync_venue(self, client, store, *, now_s, force_full):
        if not self.fail_after_sync and client in self.failures:
            raise self.failures[client]
        return VenueSyncOutcome(0, False, (0,), (0,), warnings=["incomplete history"])

    async def probe_identity(self, cred, **kwargs):
        return await self.test_connection(cred)


@pytest.fixture
def setup_sync(tmp_path, monkeypatch):
    adapter = TestVenue()
    registry = AdapterRegistry()
    registry.register(adapter)
    vault = CredentialVault(tmp_path)
    vault.upsert(ExchangeCredentialRecord(venue_id="venue", api_key="one"))
    store = LedgerStore(tmp_path)
    current = [1_800_000_000]
    clock = SimpleNamespace(time=lambda: current[0])
    monkeypatch.setattr("opentradeledger.core.sync_manager.time", clock)
    monkeypatch.setattr("opentradeledger.core.venue_health.time", clock)
    alerts = []

    prefs = store.get_preferences()
    prefs.notifications.bark_push_key = "test-only"
    store.save_preferences(prefs)

    async def capture(settings, *, category, title, body):
        assert category == "sync_error"
        alerts.append((title, body))

    monkeypatch.setattr("opentradeledger.core.sync_manager.dispatch_notification", capture)

    def restart():
        db = LedgerStore(tmp_path)
        saved = CredentialVault(tmp_path)
        return SyncManager(store=db, vault=saved, registry=registry,
                           ledger_service=LedgerService(db, saved, registry, default_demo_mode=False))

    client = TestClient(create_app(data_dir=tmp_path, registry=registry, demo_mode=False, enable_background_sync=False))
    assert client.post("/api/v1/auth/skip").is_success
    return restart, adapter, vault, store, client, current, alerts


@pytest.mark.asyncio
@pytest.mark.parametrize("late_failure", [False, True], ids=["adapter", "post-sync-probe"])
async def test_background_transients_keep_verified_health_until_third_completed_failure(setup_sync, late_failure):
    restart, adapter, _, store, client, current, alerts = setup_sync
    manager = restart()

    def health():
        return client.get("/api/v1/exchanges").json()["adapters"][0]["health"]

    assert (await manager.sync_all())["venues"]["venue"]["ok"]
    baseline = health()
    last_sync = store.get_meta("last_sync_ms")
    schedule = manager.get_schedule_summary()["venues"]["venue"]
    initial_revision = manager.health_tracker.display_revision()
    adapter.fail_after_sync = late_failure
    adapter.failures["venue"] = httpx.ReadTimeout("")
    current[0] += 20
    assert (await manager.sync_all())["venues"]["venue"]["mode"] == "skipped_idle_backoff"
    assert health() == baseline
    current[0] = schedule["next_due_sec"]

    for count in range(1, 5):
        manager = restart()
        result = (await manager.sync_all())["venues"]["venue"]
        assert result["ok"] is False and result["error_code"] == "NETWORK_UNREACHABLE"
        state = health()
        assert state["status"] == ("connected" if count < 3 else "error")
        assert state["error_code"] == ("" if count < 3 else "NETWORK_UNREACHABLE")
        assert state["last_attempt_error_code"] == "NETWORK_UNREACHABLE"
        assert state["consecutive_failures"] == count
        assert state["warnings"] == ["incomplete history"]
        assert state["last_attempt_ms"] == current[0] * 1000
        assert state["last_ok_ms"] == baseline["last_ok_ms"]
        assert store.get_meta("last_sync_ms") == last_sync
        assert manager.get_schedule_summary()["venues"]["venue"] == schedule
        assert (manager.health_tracker.display_revision() == initial_revision) == (count < 3)
        assert len(alerts) == (0 if count < 3 else 1)
        current[0] += 20

    adapter.failures.clear()
    assert (await manager.sync_all())["venues"]["venue"]["ok"]
    recovered = health()
    assert recovered["status"] == "connected"
    assert recovered["last_attempt_error_code"] == ""
    assert recovered["consecutive_failures"] == 0
    assert recovered["last_ok_ms"] == current[0] * 1000


@pytest.mark.asyncio
async def test_manual_tests_report_now_and_preserve_background_alert_threshold(setup_sync):
    restart, adapter, vault, _, client, current, alerts = setup_sync
    manager = restart()
    vault.upsert(ExchangeCredentialRecord(venue_id="venue__two", api_key="two"))
    adapter.failures["venue__two"] = RuntimeError("HTTP 429 Too Many Requests")
    probe = "/api/v1/exchanges/venue/test"
    assert client.post(probe).json()["health"]["status"] == "connected"
    adapter.failures["venue"] = httpx.ReadTimeout("")
    await manager.sync_all()
    first = manager.health_tracker.get_all()
    assert first["venue"]["status"] == "connected"
    assert first["venue__two"]["status"] == "error" and first["venue__two"]["last_ok_ms"] == 0
    manual = client.post(probe)
    assert manual.status_code == 502 and manual.json()["health"]["status"] == "error"
    current[0] += 20
    await manager.sync_all()
    assert alerts == []
    await manager.sync_all()
    assert len(alerts) == 2
    await manager.sync_all()
    assert len(alerts) == 2
    del adapter.failures["venue"]
    recovered = client.post(probe).json()["health"]
    assert recovered["status"] == "connected" and recovered["consecutive_failures"] == 0

    adapter.failures["venue"] = RuntimeError("HTTP 401 -2015 Invalid API-key or permissions")
    await manager.sync_all()
    assert manager.health_tracker.get_all()["venue"]["error_code"] == "AUTH_OR_IP_REJECTED"
    assert len(alerts) == 3


@pytest.mark.asyncio
async def test_signed_request_url_is_omitted_from_upstream_error(setup_sync):
    restart, adapter, _, store, _, _, _ = setup_sync
    request = httpx.Request("GET", "https://api.example.com/account?signature=shortsecret")
    response = httpx.Response(503, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        adapter.failures["venue"] = exc
    result = (await restart().sync_all())["venues"]["venue"]
    assert result["error_code"] == "UPSTREAM_5XX"
    assert "shortsecret" not in str(result)
    assert "shortsecret" not in str(store.get_meta("venue_health"))

@pytest.mark.asyncio
async def test_legacy_schedule_is_evidence_only_for_the_original_verified_credentials(setup_sync):
    restart, adapter, _, store, _, current, _ = setup_sync
    manager = restart()
    store.set_meta("sync_schedule", {"venue": {"last_sync_sec": current[0] - 100}})
    adapter.failures["venue"] = httpx.ReadError("")
    await manager.sync_all()
    legacy = manager.health_tracker.get_all()["venue"]
    assert legacy["status"] == "connected"
    assert legacy["last_ok_ms"] == (current[0] - 100) * 1000
    manager.health_tracker.mark_unverified("venue")
    await manager.sync_all()
    assert manager.health_tracker.get_all()["venue"]["status"] == "error"


@pytest.mark.parametrize(("failure", "code"), [
    (httpx.RemoteProtocolError(""), "NETWORK_UNREACHABLE"),
    (RuntimeError("Bybit GET /v5/account/wallet-balance retCode=10006: too many visits"), "RATE_LIMITED"),
    (RuntimeError("KuCoin API code 429000: requests exceeded"), "RATE_LIMITED"),
    (RuntimeError("HTTP 504 Gateway Timeout"), "UPSTREAM_5XX"),
    (RuntimeError("HTTP 502: <html><title>Bad Gateway | Cloudflare</title></html>"), "UPSTREAM_5XX"),
    (RuntimeError("HTTP 503: CloudFront service unavailable"), "UPSTREAM_5XX"),
    (RuntimeError("HTTP 403: Cloudflare denied"), "REGIONAL_OR_WAF_BLOCK"),
    (RuntimeError("HTTP 403: permission denied; proxy timed out"), "REGIONAL_OR_WAF_BLOCK"),
])
def test_confirmed_failure_keeps_its_specific_diagnosis(failure, code):
    assert humanize_exchange_error("venue", failure)["code"] == code
