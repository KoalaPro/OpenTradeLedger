"""TDD test suite for v1.3.1: Built-in Public Copy Watcher, Smart Bark URL parsing, Save-on-Test & Network Timeout Diagnostics."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opentradeledger.api.app import create_app
from opentradeledger.config import NotificationSettings
from opentradeledger.core.copy_watcher import (
    CopyWatcherService,
    PublicCopyWatcherClient,
    extract_portfolio_ids,
)
from opentradeledger.core.notifier import dispatch_notification, parse_bark_input
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_health import humanize_exchange_error
from opentradeledger.security.readonly_guard import ReadOnlyGuardError
from opentradeledger.security.vault import CredentialVault


def test_parse_bark_input_handles_plain_key_and_full_app_urls():
    # Plain device key
    srv, key = parse_bark_input("https://api.day.app", "AbCdEfGh123456")
    assert srv == "https://api.day.app"
    assert key == "AbCdEfGh123456"

    # Full default sample URL copied straight from iOS Bark App
    srv2, key2 = parse_bark_input(
        "https://api.day.app",
        "https://api.day.app/MyDeviceKey98765/这里改成你自己的推送内容?sound=bell",
    )
    assert srv2 == "https://api.day.app"
    assert key2 == "MyDeviceKey98765"

    # Self-hosted Bark URL pasted into either server or key box
    srv3, key3 = parse_bark_input(
        "https://api.day.app",
        "https://bark.example.org:8443/SelfHostKey777/",
    )
    assert srv3 == "https://bark.example.org:8443"
    assert key3 == "SelfHostKey777"

    # User accidentally pasted full Bark URL into server box and left key empty
    srv4, key4 = parse_bark_input(
        "https://bark.example.org/KeyInServerBox888/hello",
        "",
    )
    assert srv4 == "https://bark.example.org"
    assert key4 == "KeyInServerBox888"


def test_dispatch_notification_normalizes_full_bark_url_without_double_encoding():
    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(200, json={"code": 200, "message": "success"})

    transport = httpx.MockTransport(handler)

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await dispatch_notification(
                NotificationSettings(
                    bark_server_url="https://api.day.app",
                    bark_push_key="https://api.day.app/RealKeyXYZ123/示例推送文字",
                ),
                title="测试标题",
                body="测试内容",
                client=client,
            )

    res = asyncio.run(_run())
    assert res["ok"] is True
    assert res["sent"] == ["bark"]
    assert len(captured_urls) == 1
    assert captured_urls[0].startswith("https://api.day.app/RealKeyXYZ123/")
    assert "https%3A" not in captured_urls[0]


def test_extract_portfolio_ids_from_share_text_urls_and_digits():
    raw = (
        "我在币安发现一位超稳带单员，快来看看："
        "https://www.binance.com/zh-CN/copy-trading/lead-details/3988776655443322110?timeRange=30D\n"
        "备用组合: 4111222233334444555, 3988776655443322110"
    )
    pids = extract_portfolio_ids(raw)
    assert pids == ("3988776655443322110", "4111222233334444555")


def test_public_copy_watcher_guard_blocks_auth_headers_and_non_whitelisted_post():
    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "000000", "data": {"list": []}})

    async def _run_forbidden_path():
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as hc:
            watcher_client = PublicCopyWatcherClient(client=hc)
            await watcher_client._public_post("https://www.binance.com/fapi/v1/order", {"symbol": "BTCUSDT"})

    with pytest.raises(ReadOnlyGuardError):
        asyncio.run(_run_forbidden_path())

    async def _run_forbidden_header():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(ok_handler),
            headers={"X-MBX-APIKEY": "SHOULD_NEVER_BE_SENT"},
        ) as hc:
            watcher_client = PublicCopyWatcherClient(client=hc)
            await watcher_client._public_post(
                "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history",
                {"portfolioId": "3988776655443322110"},
            )

    with pytest.raises(ReadOnlyGuardError):
        asyncio.run(_run_forbidden_header())


def test_copy_watcher_infers_positions_and_respects_granular_bark_toggles(tmp_path: Path):
    bark_calls: list[httpx.Request] = []
    open_slots = {"current": 400, "max": 400}
    orders_state: list[dict[str, Any]] = [
        {
            "orderTime": 1700000100000,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "positionSide": "LONG",
            "type": "LIMIT",
            "executedQty": "0.5",
            "avgPrice": "90000",
            "totalPnl": "0",
        }
    ]

    def mock_router(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "api.day.app" in url_str:
            bark_calls.append(request)
            return httpx.Response(200, json={"code": 200, "message": "success"})
        if "/lead-portfolio/detail" in url_str:
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": {
                        "leadPortfolioId": "3988776655443322110",
                        "nickname": "AlphaQuant",
                        "status": "ACTIVE",
                        "portfolioType": "PUBLIC",
                        "currentCopyCount": open_slots["current"],
                        "maxCopyCount": open_slots["max"],
                        "fixedAmountMinCopyUsd": 100,
                        "profitSharingRate": "10",
                    },
                },
            )
        if "/lead-portfolio/position-history" in url_str:
            return httpx.Response(200, json={"code": "000000", "data": {"list": []}})
        if "/lead-portfolio/order-history" in url_str:
            return httpx.Response(200, json={"code": "000000", "data": {"list": list(orders_state)}})
        if "/fapi/v1/premiumIndex" in url_str:
            return httpx.Response(200, json={"symbol": "BTCUSDT", "markPrice": "92000"})
        return httpx.Response(404)

    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.notifications.bark_server_url = "https://api.day.app"
    prefs.notifications.bark_push_key = "TestBarkKey12345"
    store.save_preferences(prefs)

    transport = httpx.MockTransport(mock_router)

    async def _scenario():
        async with httpx.AsyncClient(transport=transport) as hc:
            svc = CopyWatcherService(store=store, http_client=hc)
            # Add target with slot_alert=True, trade_alert=True
            added = await svc.add_targets("https://www.binance.com/zh-CN/copy-trading/lead-details/3988776655443322110")
            assert len(added) == 1
            assert added[0]["nickname"] == "AlphaQuant"

            # Cycle 1 (initial sight): full slots (400/400), historical order anchored silently -> 0 Bark alerts!
            st1 = await svc.poll_once(force_trades=True)
            assert len(bark_calls) == 0
            item1 = st1["items"][0]
            assert len(item1["inferred_positions"]) == 1
            pos = item1["inferred_positions"][0]
            assert pos["symbol"] == "BTCUSDT"
            assert pos["qty"] == 0.5
            assert pos["unrealized_pnl_usd"] == 1000.0

            # Cycle 2: trader opens +0.5 BTC, AND 2 copy slots open up (398/400) -> 1 slot alarm + 1 trade chime!
            open_slots["current"] = 398
            orders_state.insert(
                0,
                {
                    "orderTime": 1700000200000,
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "positionSide": "LONG",
                    "type": "MARKET",
                    "executedQty": "0.5",
                    "avgPrice": "91000",
                    "totalPnl": "0",
                },
            )
            await svc.poll_once(force_trades=True)
            assert len(bark_calls) == 2
            slot_req_url = str(bark_calls[0].url)
            trade_req_url = str(bark_calls[1].url)
            assert "sound=alarm" in slot_req_url and "call=1" in slot_req_url
            assert "sound=bell" in trade_req_url and "call=1" not in trade_req_url

            # Disable trade_alert for this target -> new order should NOT trigger trade Bark push
            svc.update_target("3988776655443322110", trade_alert=False)
            orders_state.insert(
                0,
                {
                    "orderTime": 1700000300000,
                    "symbol": "BTCUSDT",
                    "side": "SELL",
                    "positionSide": "LONG",
                    "type": "MARKET",
                    "executedQty": "1.0",
                    "avgPrice": "93000",
                    "totalPnl": "2500",
                },
            )
            await svc.poll_once(force_trades=True)
            # Slot alert still in 180s cooldown and trade_alert is False -> count stays 2!
            assert len(bark_calls) == 2

    asyncio.run(_scenario())


def test_api_copy_watcher_demo_and_save_on_test_notify(tmp_path: Path):
    app = create_app(
        data_dir=tmp_path,
        demo_mode=True,
        enable_background_sync=False,
        auto_prompt_setup=False,
    )
    with TestClient(app) as client:
        r_demo = client.get("/api/v1/extensions/copy-watcher")
        assert r_demo.status_code == 200
        body = r_demo.json()
        assert body["demo_mode"] is True
        assert body["channels"] == {"bark": False}
        assert len(body["items"]) >= 2
        assert any(it["has_open_slot"] for it in body["items"])
        demo = body["items"][0]
        assert demo["aum_usd"] > demo["lead_margin_balance_usd"] > 0
        assert any(p["leverage"] > 0 for p in demo["public_position_leverages"])

        # Switch off demo mode -> empty list for brand-new user (zero personal hardcodes)
        client.post("/api/v1/demo", json={"enabled": False})
        r_live = client.get("/api/v1/extensions/copy-watcher")
        assert r_live.status_code == 200
        assert r_live.json()["items"] == []


def test_humanize_exchange_error_recognizes_status_zero_connection_failures():
    diag = humanize_exchange_error("binance", "Binance GET /api/v3/account failed (0):")
    assert diag["code"] == "NETWORK_UNREACHABLE"
    assert "网络或代理超时" in diag["reason_zh"]


def test_copy_watcher_custom_polling_intervals_and_validation(tmp_path: Path):
    app = create_app(
        data_dir=tmp_path,
        demo_mode=False,
        enable_background_sync=False,
        auto_prompt_setup=False,
    )
    with TestClient(app) as client:
        # Default intervals: 10s slot, 30s trade, 180s cooldown
        st0 = client.get("/api/v1/extensions/copy-watcher").json()
        assert st0["interval_sec"] == 10
        assert st0["trade_poll_sec"] == 30
        assert st0["cooldown_sec"] == 180

        # Reject dangerously fast (< 3s) interval to protect user IP from Binance ban
        r_bad = client.put(
            "/api/v1/extensions/copy-watcher/config",
            json={"interval_sec": 1, "trade_interval_sec": 30, "cooldown_sec": 180},
        )
        assert r_bad.status_code == 400

        # Update to custom intervals: 5s slot, 20s trade, 120s cooldown
        r_ok = client.put(
            "/api/v1/extensions/copy-watcher/config",
            json={"interval_sec": 5, "trade_interval_sec": 20, "cooldown_sec": 120},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["interval_sec"] == 5
        assert body["trade_poll_sec"] == 20
        assert body["cooldown_sec"] == 120

        # Persists in GET /api/v1/settings as well
        prefs = client.get("/api/v1/settings").json()
        assert prefs["watcher_interval_sec"] == 5
        assert prefs["watcher_trade_interval_sec"] == 20
        assert prefs["watcher_cooldown_sec"] == 120


@pytest.mark.parametrize("with_bark", [False, True])
def test_legacy_notification_settings_migrate_to_bark_only(tmp_path: Path, with_bark: bool):
    store = LedgerStore(tmp_path)
    old = {
        "webhook_url": "https://old.example.test/hooks/fixture",
        "telegram_bot_token": "retired-token",
        "telegram_chat_id": "123",
    }
    prefs = store.get_preferences()
    prefs.locale = "en"
    if with_bark:
        prefs.notifications.bark_push_key = "saved-device"
    store.save_preferences(prefs)
    with sqlite3.connect(store.db_path) as conn:
        raw = json.loads(conn.execute("SELECT payload_json FROM otl_preferences").fetchone()[0])
        retired_fields = dict(old)
        vault = CredentialVault(tmp_path)
        for key in ("webhook_url", "telegram_bot_token"):
            retired_fields[key] = vault.encrypt_secret_str(old[key])
        raw["notifications"].pop("policy", None)
        raw["notifications"].update(retired_fields)
        conn.execute("UPDATE otl_preferences SET payload_json = ?", (json.dumps(raw),))

    app = create_app(data_dir=tmp_path, demo_mode=False, enable_background_sync=False)
    client = TestClient(app)
    assert client.post("/api/v1/auth/skip").status_code == 200
    settings = client.get("/api/v1/settings").json()
    assert settings["locale"] == "en"
    assert settings["notifications"] == {
        "policy": NotificationSettings().policy.model_dump(),
        "bark_server_url": "https://api.day.app", "bark_push_key": "", "bark_push_key_set": with_bark,
    }
    with sqlite3.connect(store.db_path) as conn:
        migrated = json.loads(conn.execute("SELECT payload_json FROM otl_preferences").fetchone()[0])
    assert migrated["notifications"] == {k: v for k, v in raw["notifications"].items() if k not in old}
    updated = client.put("/api/v1/settings", json={"notifications": old}).json()
    assert updated["notifications"] == settings["notifications"]
    assert store.get_preferences().notifications.bark_push_key == ("saved-device" if with_bark else "")
    assert client.get("/api/v1/extensions/copy-watcher").json()["channels"] == {"bark": with_bark}
    if not with_bark:
        response = client.post("/api/v1/extensions/copy-watcher/test-notify")
        assert response.status_code == 400
        assert "Bark" in response.json()["detail_zh"]


def test_unbound_watcher_allows_monitoring_without_enabling_mobile_alerts(tmp_path: Path, monkeypatch):
    client = TestClient(create_app(data_dir=tmp_path, demo_mode=False, enable_background_sync=False))
    assert client.post("/api/v1/auth/skip").status_code == 200
    route = "/api/v1/extensions/copy-watcher"
    pid = "3988776655443322110"
    target = client.put(route, json={"targets": [pid]}).json()["items"][0]
    assert target["enabled"] and not target["slot_alert"] and not target["trade_alert"]
    url = f"{route}/targets/{pid}"
    assert client.patch(url, json={"slot_alert": True}).status_code == 400
    assert client.patch(url, json={"enabled": False}).status_code == 200
    async def accept_bark(*args, **kwargs):
        return {"ok": True, "sent": ["bark"], "errors": {}}

    monkeypatch.setattr("opentradeledger.core.copy_watcher.dispatch_notification", accept_bark)
    client.put("/api/v1/settings", json={"notifications": {"bark_push_key": "demo-device"}})
    target = client.patch(url, json={"trade_alert": True}).json()["items"][0]
    assert target["trade_alert"] and not target["slot_alert"] and not target["enabled"]


def test_inflight_slot_poll_respects_saved_alert_switch(tmp_path: Path):
    pid = "3988776655443322110"
    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.notifications.bark_push_key = "fixture-device"
    store.save_preferences(prefs)
    sent = []

    async def scenario():
        scanning, resume = asyncio.Event(), asyncio.Event()

        async def market(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.day.app":
                sent.append(request.url)
                return httpx.Response(200)
            if request.url.path.endswith("/lead-portfolio/detail"):
                scanning.set()
                await resume.wait()
                data = {"leadPortfolioId": pid, "nickname": "Fixture", "status": "ACTIVE",
                        "currentCopyCount": 398, "maxCopyCount": 400}
                return httpx.Response(200, json={"code": "000000", "data": data})
            return httpx.Response(200, json={"code": "000000", "data": {"list": []}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(market)) as client:
            watcher = CopyWatcherService(store=store, http_client=client)
            watcher.set_target_ids_bulk([pid])
            poll = asyncio.create_task(watcher.poll_once())
            await asyncio.wait_for(scanning.wait(), timeout=2)
            watcher.update_target(pid, slot_alert=False)
            resume.set()
            target = (await poll)["items"][0]
            assert not target["slot_alert"]
            assert target["available_slots"] == 2
            assert not sent

    asyncio.run(scenario())


@pytest.mark.parametrize("path,method", [
    ("/api/v1/extensions/copy-watcher/test-notify", "post"),
    ("/api/v1/settings", "put"),
])
@pytest.mark.parametrize("old_key", ["", "working"])
def test_failed_new_bark_destination_never_becomes_active(tmp_path, monkeypatch, path, method, old_key):
    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.notifications.bark_push_key = old_key
    store.save_preferences(prefs)
    calls = []

    async def reject(settings, **kwargs):
        calls.append((settings.bark_server_url, settings.bark_push_key))
        return {"ok": False, "sent": [], "errors": {"bark": "Rejected device"}}

    monkeypatch.setattr("opentradeledger.core.copy_watcher.dispatch_notification", reject)
    app = create_app(data_dir=tmp_path, enable_background_sync=False, require_auth=False, auto_prompt_setup=False)
    with TestClient(app) as client:
        result = client.request(method, path, json={"notifications": {"bark_push_key": "https://new.test/bad/push"}})
        assert result.status_code == 502
        assert calls == [("https://new.test", "bad")]
        saved = LedgerStore(tmp_path).get_preferences().notifications
        assert saved == prefs.notifications
        assert client.get("/api/v1/extensions/copy-watcher").json()["channels"]["bark"] is bool(old_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("newest", ["clear", "replace"])
async def test_inflight_bark_receipt_cannot_revert_a_later_edit(tmp_path, monkeypatch, newest):
    store = LedgerStore(tmp_path)
    initial = store.get_preferences()
    initial.notifications.bark_push_key = "working"
    store.save_preferences(initial)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def deliver(request):
        key = request.url.path.split("/")[1]
        calls.append(key)
        if key == "slow-device":
            started.set()
            await release.wait()
        return httpx.Response(200, json={"code": 200})

    async def send(settings, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as mock_bark:
            return await dispatch_notification(settings, **{**kwargs, "client": mock_bark})

    monkeypatch.setattr("opentradeledger.core.copy_watcher.dispatch_notification", send)
    app = create_app(data_dir=tmp_path, enable_background_sync=False, require_auth=False, auto_prompt_setup=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local.test") as client:
        route = "/api/v1/settings"
        slow = asyncio.create_task(client.post(
            "/api/v1/extensions/copy-watcher/test-notify", json={"notifications": {"bark_push_key": "slow-device"}},
        ))
        await asyncio.wait_for(started.wait(), timeout=3)
        assert store.get_preferences().notifications.bark_push_key == "working"
        patch = {"clear_bark_push_key": True} if newest == "clear" else {"bark_push_key": "new-device"}
        assert (await client.put(route, json={"notifications": patch})).status_code == 200
        release.set()
        assert (await slow).status_code == 409
        assert store.get_preferences().notifications.bark_push_key == ("" if newest == "clear" else "new-device")
        assert calls == (["slow-device"] if newest == "clear" else ["slow-device", "new-device"])


def test_bark_host_change_needs_explicit_key_and_preserves_existing_on_empty_input(tmp_path, monkeypatch):
    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.notifications.bark_push_key = "old-device"
    store.save_preferences(prefs)
    sent = []

    async def accept(settings, **kwargs):
        sent.append((settings.bark_server_url, settings.bark_push_key))
        return {"ok": True, "sent": ["bark"], "errors": {}}

    monkeypatch.setattr("opentradeledger.core.copy_watcher.dispatch_notification", accept)
    client = TestClient(create_app(data_dir=tmp_path, enable_background_sync=False, require_auth=False, auto_prompt_setup=False))
    url = "/api/v1/settings"
    assert client.put(url, json={"notifications": {"bark_push_key": ""}}).status_code == 200
    assert client.put(url, json={"notifications": {"bark_server_url": "https://different.test"}}).status_code == 400
    assert not sent and store.get_preferences().notifications == prefs.notifications
    saved = client.put(url, json={"notifications": {"bark_server_url": "https://different.test/pasted"}})
    assert saved.status_code == 200 and saved.json()["notifications"]["bark_push_key"] == ""
    assert sent == [("https://different.test", "pasted")]
    current = LedgerStore(tmp_path).get_preferences().notifications
    assert current.bark_server_url == "https://different.test" and current.bark_push_key == "pasted"


@pytest.mark.parametrize("start,end,allowed", [
    ("08:00", "23:00", [False, True, True, False]),
    ("23:00", "08:00", [True, False, False, True]),
])
def test_bark_window_beijing_boundaries(start, end, allowed):
    from datetime import datetime, timezone
    from opentradeledger.config import NotificationPolicy

    policy = NotificationPolicy(limit_hours=True, start=start, end=end, kinds=["watch_close"])
    # UTC moments correspond to 07:59, 08:00, 22:59 and 23:00 in Beijing.
    stamps = [datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp() * 1000 for date in
              ("2026-01-01T23:59", "2026-01-02T00:00", "2026-01-02T14:59", "2026-01-02T15:00")]
    assert [policy.allows("watch_close", at_ms=int(t)) for t in stamps] == allowed
    assert all(not policy.allows("watch_open", at_ms=int(t)) for t in stamps)


def test_bark_policy_can_be_saved_without_testing_or_exposing_device(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    store = LedgerStore(tmp_path)
    prefs = store.get_preferences()
    prefs.notifications.bark_push_key = "existing-device"
    store.save_preferences(prefs)
    test_ring = AsyncMock(return_value={"ok": True, "sent": ["bark"], "errors": {}})
    monkeypatch.setattr(CopyWatcherService, "send_test_ring", test_ring)
    client = TestClient(create_app(data_dir=tmp_path, enable_background_sync=False, require_auth=False, auto_prompt_setup=False))
    url = "/api/v1/settings"
    policy = {"limit_hours": True, "start": "08:00", "end": "23:00", "kinds": []}
    res = client.put(url, json={"notifications": {"policy": policy}})
    assert res.status_code == 200 and res.json()["notifications"]["policy"] == policy
    assert "existing-device" not in res.text
    for bad in ({"end": "08:00"}, {"start": "25:01"}, {"kinds": ["typo"]}):
        assert client.put(url, json={"notifications": {"policy": {**policy, **bad}}}).status_code == 422
    assert store.get_preferences().notifications.bark_push_key == "existing-device"
    assert client.get(url).json()["notifications"]["policy"] == policy
    test_ring.assert_not_awaited()
    assert client.put(url, json={"notifications": {"bark_push_key": "another-device"}}).status_code == 200
    test_ring.assert_awaited_once()
    assert client.get(url).json()["notifications"]["policy"] == policy


@pytest.mark.asyncio
async def test_bark_disabled_types_never_contact_transport_and_manual_test_can_send():
    n = NotificationSettings(bark_push_key="sample")
    kinds = n.policy.kinds[:]
    n.policy.kinds = []
    seen = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: seen.append(req.url.path) or httpx.Response(200, json={"code": 200})
    )) as client:
        for kind in kinds:
            result = await dispatch_notification(n, category=kind, title="sample", body="test", client=client)
            assert result["skipped"] and not result["sent"]
        assert seen == []
        result = await dispatch_notification(n, title="manual", body="test", client=client)
    assert result["ok"] and len(seen) == 1
