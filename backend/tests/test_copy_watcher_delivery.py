"""Public positions, trade cursor and durable Bark delivery across polls and restarts."""

import asyncio
import json
import time
from urllib.parse import unquote

import httpx
import pytest

from opentradeledger.core.copy_watcher import CopyWatcherService
from opentradeledger.core.store import LedgerStore


A, B = "3900000000000000001", "3900000000000000002"


def fill(at, qty="0.01", side="BUY", pside="LONG", **extra):
    return dict(
        orderTime=at,
        symbol="BTCUSDT",
        side=side,
        positionSide=pside,
        type="MARKET",
        executedQty=qty,
        avgPrice="90000",
        totalPnl="0",
    ) | extra


class PublicFeed:
    def __init__(self, directory):
        self.store = LedgerStore(directory)
        prefs = self.store.get_preferences()
        prefs.notifications.bark_push_key = "sample-device"
        self.store.save_preferences(prefs)
        self.at = int(time.time() * 1000) - 60000
        self.orders = {pid: [fill(self.at)] for pid in (A, B)}
        self.closed_positions = {A: [], B: []}
        self.full = {A: True, B: True}
        self.fail_history = set()
        self.fail_detail = set()
        self.reject = set()
        self.pushes = []
        self.portfolio_data = {}
        self.public_positions = []
        self.position_queries = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.route))
        self.restart()

    def restart(self):
        self.service = CopyWatcherService(store=self.store, http_client=self.client)

    def route(self, req):
        path = req.url.path
        if req.url.host == "api.day.app":
            _, _, title, body = unquote(path).split("/", 3)
            group = req.url.params["group"]
            status = 503 if group in self.reject else 200
            if group == "binance-copy-slot" and "空出" in title:
                assert req.url.params["url"].startswith("bnc://")
            else:
                assert "url" not in req.url.params
            self.pushes.append((group, title, body, status))
            return httpx.Response(status, json={"code": status})
        if path.endswith("/detail"):
            pid = req.url.params["portfolioId"]
            if pid in self.fail_detail:
                return httpx.Response(503)
            data = dict(
                leadPortfolioId=pid,
                nickname=pid[-2:],
                status="ACTIVE",
                portfolioType="PUBLIC",
                currentCopyCount=400 if self.full[pid] else 399,
                maxCopyCount=400,
                **self.portfolio_data,
            )
        elif path.endswith("/lead-data/positions"):
            self.position_queries.append(req.url.params["portfolioId"])
            if self.public_positions is None:
                return httpx.Response(503)
            data = self.public_positions
        elif path.endswith("premiumIndex"):
            return httpx.Response(200, json={"markPrice": getattr(self, "mark_price", "92000")})
        elif path.endswith("ticker/price"):
            return httpx.Response(200, json={"price": "91000"})
        else:
            pid = json.loads(req.content)["portfolioId"]
            if path.endswith("/order-history") and pid in self.fail_history:
                return httpx.Response(503)
            data = {"list": self.orders[pid] if path.endswith("/order-history") else self.closed_positions[pid]}
        return httpx.Response(200, json={"code": "000000", "data": data})

    def add(self, pids=A):
        return asyncio.run(self.service.add_targets(pids))

    def poll(self):
        return {
            row["portfolio_id"]: row
            for row in asyncio.run(self.service.poll_once(force_trades=True))["items"]
        }


@pytest.fixture
def feed(tmp_path):
    f = PublicFeed(tmp_path)
    yield f
    asyncio.run(f.client.aclose())


def test_one_way_fill_does_not_claim_flat_or_close_without_a_baseline(feed):
    feed.orders[A] = []
    feed.add()
    feed.orders[A] = [fill(int(time.time() * 1000) + 1, pside="BOTH")]
    row = feed.poll()[A]
    assert row.get("uncertain_symbols") == ["BTCUSDT"]
    assert row["inferred_positions"] == [] and row["recent_orders"][0]["action_zh"] == "买入"
    assert len(feed.pushes) == 1 and "已平清" not in feed.pushes[0][2]
    feed.orders[A].append({**feed.orders[A][0], "side": "SELL", "totalPnl": "20"})
    assert feed.poll()[A]["recent_orders"][-1]["action_zh"] == "卖出"


def test_hedged_notification_describes_its_own_side(feed):
    feed.add()
    feed.orders[A].append(fill(feed.at + 1, "0.005", "SELL", "SHORT"))
    assert len(feed.poll()[A]["inferred_positions"]) == 2
    assert "在途空 0.005" in feed.pushes[-1][2] and "推算均价" in feed.pushes[-1][2]


def test_failed_history_preserves_snapshot_age_across_readd_and_recovery(feed):
    feed.add()
    good = feed.poll()[A]
    feed.fail_history.add(A)
    for stale in (feed.poll()[A], feed.add()[0]):
        assert stale.get("trade_stale") is True
        assert stale["trade_updated_at_ms"] == good["trade_updated_at_ms"] > 0
        assert stale["inferred_positions"] == good["inferred_positions"]
        assert stale["recent_orders"] == good["recent_orders"]
    feed.fail_history.clear()
    assert feed.poll()[A]["trade_stale"] is False


def test_full_order_batch_same_ms_late_identity_and_identical_fills(feed):
    feed.add()
    feed.orders[A] += [fill(feed.at + i) for i in range(1, 19)]
    assert len(feed.poll()[A]["recent_orders"]) == 15
    assert "18笔合并" in feed.pushes[-1][2] and "另有 13 笔" in feed.pushes[-1][2]
    feed.orders[A] += [fill(feed.at + 18), fill(feed.at + 18, orderId="late-id")]
    feed.restart()
    feed.poll()
    assert "2笔合并" in feed.pushes[-1][2]
    feed.orders[A].append(fill(feed.at + 17, "0.021", orderId="another-id"))
    feed.poll()
    assert "数量 0.021" in feed.pushes[-1][2]
    feed.poll()
    assert len(feed.pushes) == 3


def test_bark_failure_retries_missing_trade_after_restart_and_history_rolloff(feed):
    feed.add()
    feed.full[A] = False
    feed.orders[A].append(fill(feed.at + 1, "0.025"))
    feed.reject.update({"binance-copy-slot", "binance-copy-trade"})
    row = feed.poll()[A]
    assert row["last_alert_ms"] == 0 and row.get("pending_alert_count") == 2
    feed.orders[A].clear()
    feed.reject.clear()
    feed.restart()
    row = feed.poll()[A]
    assert row["last_alert_ms"] > 0 and row["pending_alert_count"] == 0
    assert [push[3] for push in feed.pushes] == [503, 503, 200, 200]
    feed.restart()
    feed.poll()
    assert len(feed.pushes) == 4


def test_cooldown_persists_across_duplicate_save_and_restart_but_reopen_rings(feed):
    feed.add()
    feed.full[A] = False
    sent_ms = feed.poll()[A]["last_alert_ms"]
    assert sent_ms > 0
    assert feed.add()[0]["last_alert_ms"] == sent_ms
    feed.restart()
    feed.poll()
    assert len(feed.pushes) == 1
    feed.full[A] = True
    feed.poll()
    feed.full[A] = False
    feed.poll()
    assert len(feed.pushes) == 2


def test_pause_cancels_only_that_targets_pending_and_peer_failure_is_isolated(feed):
    feed.add(A + " " + B)
    feed.reject.add("binance-copy-trade")
    for pid in (A, B):
        feed.orders[pid].append(fill(feed.at + 1))
    first = feed.poll()
    assert [first[p]["pending_alert_count"] for p in (A, B)] == [1, 1]
    feed.service.update_target(A, enabled=False)
    feed.fail_detail.add(A)
    feed.reject.clear()
    feed.poll()
    assert [x[1] for x in feed.pushes if x[3] == 200] == ["📊 02 BTCUSDT 开多"]
    feed.service.update_target(A, enabled=True)
    feed.poll()
    assert len(feed.pushes) == 3


@pytest.mark.parametrize(
    "response,accepted",
    [
        (httpx.Response(200, json={"code": 200}), True),
        (httpx.Response(200, json={"code": "200"}), True),
        (httpx.Response(200, json={"code": 400, "message": "invalid sample-device"}), False),
        (httpx.Response(200, json={}), False),
        (httpx.Response(200, text="<html>Sign in</html>"), False),
        (httpx.Response(204), False),
    ],
)
def test_bark_requires_protocol_acknowledgement(feed, response, accepted):
    from opentradeledger.core.notifier import dispatch_notification

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
            return await dispatch_notification(
                feed.store.get_preferences().notifications, title="signal", body="test", client=client
            )

    result = asyncio.run(run())
    assert result["ok"] == accepted
    assert "sample-device" not in str(result["errors"])


def test_rebinding_drops_old_device_backlog_but_new_events_can_alert(feed):
    feed.add()
    feed.reject.update({"binance-copy-trade", "binance-copy-slot"})
    feed.full[A] = False
    feed.orders[A].append(fill(feed.at + 1, "0.02"))
    feed.poll()
    assert len(feed.pushes) == 2
    prefs = feed.store.get_preferences()
    prefs.notifications.bark_push_key = "different-device"
    feed.store.save_preferences(prefs)
    feed.reject.clear()
    feed.restart()
    item = feed.poll()[A]
    assert len(feed.pushes) == 2 and item["pending_alert_count"] == 0
    feed.orders[A].append(fill(feed.at + 2, "0.03"))
    feed.poll()
    assert len(feed.pushes) == 3 and "数量 0.03" in feed.pushes[-1][2]
    feed.full[A] = True
    feed.poll()
    feed.full[A] = False
    feed.poll()
    assert feed.pushes[-1][0] == "binance-copy-slot"


def test_removed_target_and_unbound_device_do_not_receive_old_trades(feed):
    feed.add()
    feed.reject.add("binance-copy-trade")
    feed.orders[A].append(fill(feed.at + 1))
    feed.poll()
    feed.service.remove_target(A)
    feed.add()
    feed.reject.clear()
    feed.poll()
    assert len(feed.pushes) == 1
    feed.orders[A].append(fill(feed.at + 2))
    feed.reject.add("binance-copy-trade")
    feed.poll()
    prefs = feed.store.get_preferences()
    prefs.notifications.bark_push_key = ""
    feed.store.save_preferences(prefs)
    assert feed.poll()[A]["pending_alert_count"] == 0
    prefs.notifications.bark_push_key = "sample-device"
    feed.store.save_preferences(prefs)
    feed.reject.clear()
    feed.poll()
    assert len(feed.pushes) == 2


def test_stale_slot_does_not_count_as_available_and_recovery_isolated(feed):
    feed.add(A + " " + B)
    feed.full[A] = feed.full[B] = False
    feed.poll()
    feed.fail_detail.add(A)
    asyncio.run(feed.service.poll_once(force_trades=True))
    st = feed.service.get_status()
    assert st["open_slot_count"] == 1
    a, b = st["items"]
    assert a["probe_error"] and a["slot_updated_at_ms"] > 0
    assert b["has_open_slot"] and not b["probe_error"]


def test_legacy_integer_watermark_does_not_replay_old_records(feed):
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    feed.add()
    state = feed.store.get_meta(WATCHER_META_KEY)
    state["watermarks"][A] = feed.at
    feed.store.set_meta(WATCHER_META_KEY, state)
    feed.restart()
    feed.orders[A].append(fill(feed.at + 1))
    feed.poll()
    feed.poll()
    assert len(feed.pushes) == 1 and "笔合并" not in feed.pushes[0][2]


def test_slow_target_does_not_delay_a_healthy_peers_slot_alarm(tmp_path):
    async def scenario():
        feed = PublicFeed(tmp_path)
        original = feed.route
        started, healthy, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow(req):
            if req.url.path.endswith("/detail") and req.url.params["portfolioId"] == A:
                started.set()
                await release.wait()
            response = original(req)
            if req.url.host == "api.day.app" and "02 空出" in feed.pushes[-1][1]:
                healthy.set()
            return response

        await feed.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as hc:
            feed.client = hc
            feed.restart()
            feed.service.set_target_ids_bulk([A, B])
            feed.full[B] = False
            poll = asyncio.create_task(feed.service.poll_once())
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(healthy.wait(), 1)
            finally:
                release.set()
                await poll

    asyncio.run(scenario())


def test_readd_cannot_replace_a_newer_success_while_waiting_on_public_history(tmp_path):
    async def scenario():
        feed = PublicFeed(tmp_path)
        original = feed.route
        waiting, resume = asyncio.Event(), asyncio.Event()
        block_one = False

        async def lagged(req):
            nonlocal block_one
            if block_one and req.url.path.endswith("/order-history"):
                block_one = False
                waiting.set()
                await resume.wait()
                return httpx.Response(503)
            return original(req)

        await feed.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(lagged)) as client:
            feed.client = client
            feed.restart()
            await feed.service.add_targets(A)
            block_one = True
            repeat = asyncio.create_task(feed.service.add_targets(A))
            await waiting.wait()
            await asyncio.sleep(0.005)
            feed.orders[A].append(fill(feed.at + 1))
            await feed.service.poll_once(force_trades=True)
            resume.set()
            latest = (await repeat)[0]
            assert latest["inferred_positions"][0]["qty"] == 0.02 and not latest["trade_stale"]

    asyncio.run(scenario())


@pytest.mark.parametrize("history", ["position-history", "order-history"])
def test_malformed_success_envelope_preserves_previous_positions(feed, history):
    feed.add()

    def incomplete(req):
        if req.url.path.endswith("/" + history):
            return httpx.Response(200, json={"code": "000000", "data": {}})
        return feed.route(req)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(incomplete)) as client:
            service = CopyWatcherService(store=feed.store, http_client=client)
            return (await service.poll_once(force_trades=True))["items"][0]

    row = asyncio.run(scenario())
    assert row["trade_stale"] and row["inferred_positions"][0]["qty"] == 0.01


@pytest.mark.parametrize(("endpoint", "code", "label"), [
    ("order-history", "11012005", "订单历史服务繁忙"),
    ("position-history", "11012005", "持仓历史服务繁忙"),
    ("order-history", "-1003", "订单历史请求受限"),
])
def test_target_explains_failed_history_until_next_success(feed, endpoint, code, label):
    previous = feed.add()[0]
    def busy(req):
        if req.url.path.endswith("/" + endpoint):
            return httpx.Response(200, json={"code": code, "message": "service unavailable"})
        return feed.route(req)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(busy)) as client:
            service = CopyWatcherService(store=feed.store, http_client=client)
            polled = (await service.poll_once(force_trades=True))["items"][0]
            added = (await service.add_targets(A))[0]
            return polled, added
    for stale in asyncio.run(scenario()):
        assert stale["trade_stale"] and stale["inferred_positions"] == previous["inferred_positions"]
        assert label in stale["trade_error_zh"] and code in stale["trade_error_zh"]
    assert feed.poll()[A]["trade_error_zh"] == ""


def test_throttled_portfolio_details_are_reported_as_details():
    from opentradeledger.core.copy_watcher import CopyWatcherError, humanize_watcher_error

    en, zh = humanize_watcher_error(CopyWatcherError("Binance lead detail returned HTTP 429"))
    assert "portfolio details" in en and "组合详情" in zh and "429" in zh

def test_public_capital_and_current_leverage_survive_restart_and_visibility_changes(feed):
    feed.portfolio_data = {"aumAmount": "1234567.89", "copyAum": "987654.32", "marginBalance": "0", "positionShow": True}
    feed.public_positions = [
        {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmount": "0", "leverage": 125},
        {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmount": ".01", "leverage": 20},
        {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmount": "-3", "leverage": "5"},
        {"symbol": "BAD", "positionSide": "LONG", "positionAmount": "3", "leverage": "NaN"},
    ]
    row = feed.add()[0]
    assert row["aum_usd"] == 1234567.89 and row["lead_margin_balance_usd"] == 0
    assert row["copier_assets_usd"] == 987654.32
    expected = [{"symbol": "BTCUSDT", "position_side": "LONG", "leverage": 20},
                {"symbol": "ETHUSDT", "position_side": "SHORT", "leverage": 5}]
    assert row["public_position_leverages"] == expected
    feed.restart()
    assert feed.service.get_status()["items"][0]["public_position_leverages"] == expected
    feed.fail_detail.add(A)
    unavailable = feed.poll()[A]
    assert unavailable["aum_usd"] is None and unavailable["lead_margin_balance_usd"] is None
    assert unavailable["public_position_leverages"] == []
    feed.fail_detail.clear()
    feed.public_positions = None
    row = feed.poll()[A]
    assert row["public_position_leverages"] == [] and row["inferred_positions"]
    assert not row["trade_stale"] and row["aum_usd"] == 1234567.89 and row["leverage_lookup_failed"]
    feed.public_positions = [{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmount": "2", "leverage": 9}]
    assert feed.poll()[A]["public_position_leverages"][0]["position_side"] == "LONG"
    before = len(feed.position_queries)
    feed.portfolio_data = {"positionShow": False, "marginBalance": "NaN"}
    row = asyncio.run(feed.service.poll_once())["items"][0]
    assert row["public_position_leverages"] == [] and len(feed.position_queries) == before
    assert row["aum_usd"] is None and row["lead_margin_balance_usd"] is None
    assert row["copier_assets_usd"] is None and not row["leverage_lookup_failed"]
    feed.portfolio_data = {"aumAmount": "1000", "marginBalance": "123"}
    assert feed.poll()[A]["copier_assets_usd"] is None
    feed.portfolio_data["copyAum"] = "0"
    assert feed.poll()[A]["copier_assets_usd"] == 0

def test_watcher_prices_estimated_pnl_at_the_mark(feed):
    feed.add()
    row = feed.poll()[A]["inferred_positions"][0]
    assert (row["mark_price"], row["unrealized_pnl_usd"]) == (92000, 20)
    feed.mark_price = "NaN"
    assert feed.poll()[A]["inferred_positions"][0]["mark_price"] == 0


def test_history_covers_dense_orders_and_paginated_close_baseline():
    from opentradeledger.core.copy_watcher import PublicCopyWatcherClient, CopyWatcherError

    now = int(time.time() * 1000)
    start = now - 14 * 86400000
    # 230 distinct orders in the window; the initial exchange page is capped.
    orders = [fill(start + (i + 1) * 5000000, pside="BOTH", orderId=str(i)) for i in range(230)]
    baselines = [
        {"id": str(i), "symbol": "OTHER", "status": "All Closed", "closed": now - i}
        for i in range(200)
    ]
    baselines.append({"id": "old", "symbol": "BTCUSDT", "side": "BOTH", "status": "All Closed", "closed": start + 1})

    def route(req):
        if req.method == "GET":
            return httpx.Response(200, json={"markPrice": "90000"})
        query = json.loads(req.content)
        if req.url.path.endswith("/position-history"):
            size = query["pageSize"]
            offset = (query["pageNumber"] - 1) * size
            rows, total = baselines[offset:offset + size], len(baselines)
        else:
            window = [r for r in orders if query["startTime"] <= r["orderTime"] <= query["endTime"]]
            rows, total = window[:query["pageSize"]], len(window)
        return httpx.Response(200, json={"code": "000000", "data": {"list": rows, "total": total}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
            client = PublicCopyWatcherClient(client=http)
            act = await client.fetch_trade_activity(A, now_ms=now)
            assert len(act.orders) == 230 and act.inferred_positions[0].qty == 2.3
            baselines[-1]["closed"] = start - 1
            act = await client.fetch_trade_activity(A, now_ms=now)
            assert not act.inferred_positions and act.uncertain_symbols == ("BTCUSDT",)
            for row in orders:
                row["orderTime"] = now - 1000
            with pytest.raises(CopyWatcherError, match="incomplete"):
                await client.fetch_trade_activity(A, now_ms=now)

    asyncio.run(run())


def test_late_order_after_a_hundred_newer_orders_is_delivered_once(feed):
    feed.add()
    feed.orders[A].extend(fill(feed.at + i, orderId=str(i)) for i in range(1, 151))
    feed.poll()
    previous = len(feed.pushes)
    feed.orders[A].append(fill(feed.at + 2, orderId="late"))
    feed.poll()
    feed.poll()
    assert len(feed.pushes) == previous + 1


def test_closed_summaries_and_partial_orders_survive_replay_and_history_failure(feed):
    t = feed.at
    receipt = {"symbol": "BTCUSDT", "side": "Long", "status": "All Closed",
               "positionId": "first", "opened": t, "closed": t + 300, "updateTime": t + 300,
               "closedVolume": "1", "avgClosePrice": "109", "closingPnl": "8.125"}
    loss = {**receipt, "positionId": "second", "opened": t + 301, "closed": t + 400, "closingPnl": "-2.125"}
    old = {**receipt, "positionId": "old", "closed": t - 15 * 86400000}
    feed.closed_positions[A] = [receipt, dict(receipt), loss, old, {**receipt, "status": "Partially Closed"}]
    first = fill(t - 10, ".4", "SELL", avgPrice="110", orderId="one", orderUpdateTime=t + 100, totalPnl="4")
    feed.orders[A] = [first, dict(first), fill(t + 250, ".6", "SELL", avgPrice="108", totalPnl="5"),
                      fill(t + 390, ".6", "SELL", totalPnl="0"), fill(t + 391, ".4", "SELL", totalPnl=None)]
    feed.orders[A].extend(fill(t + 1000 + i, orderId=str(i)) for i in range(20))
    feed.add()
    summary = feed.poll()[A]["close_summary"]
    assert summary["pnl_usd"] == 6
    recent, earlier = summary["positions"]
    assert [p["pnl_usd"] for p in (recent, earlier)] == [-2.125, 8.125]
    assert earlier["orders_complete"] and recent["orders_complete"]
    assert [o["pnl_usd"] for o in earlier["orders"]] == [5, 4]
    assert [o["pnl_usd"] for o in recent["orders"]] == [None, 0]
    feed.restart()
    feed.fail_history.add(A)
    row = feed.poll()[A]
    assert row["trade_stale"] and row["close_summary"] == summary
    feed.fail_history.clear()
    feed.closed_positions[A][0]["closingPnl"] = None
    feed.closed_positions[A][0]["updateTime"] += 1
    feed.orders[A] = [first]
    incomplete = feed.poll()[A]["close_summary"]
    assert incomplete["pnl_usd"] is None and not incomplete["positions"][-1]["orders_complete"]
    feed.closed_positions[A] = []
    assert feed.poll()[A]["close_summary"] == {"pnl_usd": 0, "positions": []}


def test_ambiguous_exit_orders_do_not_mix_positions_or_traders(feed):
    t = feed.at
    row = {"positionId": "shared", "symbol": "BTCUSDT", "status": "All Closed", "side": "Long",
           "opened": t, "closed": t + 400, "closingPnl": "12", "closedVolume": "1"}
    feed.closed_positions[A] = [row, {**row, "positionId": "overlap", "opened": t + 100}]
    feed.closed_positions[B] = [{**row, "closingPnl": "-3"}]
    feed.orders[A] = [fill(t + 200, "1", "SELL", "BOTH"), fill(t + 10, "0.1", "BUY", "LONG")]
    feed.orders[B] = [fill(t + 200, "0.5", "SELL", "BOTH")] * 2
    feed.add(f"{A} {B}")
    items = feed.poll()
    assert all(p["orders"] == [] and not p["orders_complete"] for p in items[A]["close_summary"]["positions"])
    other, = items[B]["close_summary"]["positions"]
    assert other["orders_complete"] and len(other["orders"]) == 2 and other["pnl_usd"] == -3


def test_revised_anonymous_order_and_later_id_are_one_trade(feed):
    feed.add()
    leg = fill(feed.at + 1, "0.02", "BUY", "LONG")
    feed.orders[A].append(leg)
    feed.poll()
    leg.update(executedQty="0.03", avgPrice="91000", totalPnl="2")
    feed.restart()
    feed.poll()
    leg.update(orderId="finally-public")
    feed.poll()
    assert len(feed.pushes) == 1
    assert feed.service.get_status()["items"][0]["recent_orders"][0]["executed_qty"] == 0.03
    feed.orders[A].append(fill(feed.at + 2, "0.03", "BUY", "LONG"))
    feed.poll()
    assert len(feed.pushes) == 2


def test_same_ms_order_inserted_before_a_revised_peer_keeps_its_own_amount(feed):
    feed.add()
    at = feed.at + 1
    first = fill(at, "0.02", "BUY", "LONG")
    second = fill(at, "0.04", "BUY", "LONG")
    feed.orders[A] += [first, second]
    feed.poll()
    third = fill(at, "0.06", "BUY", "LONG", orderId="new")
    first["avgPrice"] = "90123"
    feed.orders[A][-2:] = [third, second, first]
    feed.poll()
    assert len(feed.pushes) == 2
    assert "数量 0.06 " in feed.pushes[-1][2] and "笔合并" not in feed.pushes[-1][2]


def test_legacy_hash_cursor_accepts_correction_without_hiding_late_order(feed):
    import hashlib
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    def old_key(o):
        fields = (o["orderTime"], o["symbol"], o["side"], o["positionSide"], o["type"],
                  float(o["executedQty"]), float(o["avgPrice"]), float(o["totalPnl"]))
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest() + ":1"

    feed.add()
    old = fill(feed.at + 3, "0.02", "BUY", "LONG")
    feed.orders[A].append(old)
    feed.poll()
    state = feed.store.get_meta(WATCHER_META_KEY)
    state["watermarks"][A] = {"floor_ms": feed.at, "seen": {old_key(o): o["orderTime"] for o in feed.orders[A]}}
    feed.store.set_meta(WATCHER_META_KEY, state)
    feed.restart()
    old.update(executedQty="0.06", orderId="later-id")
    feed.orders[A].append(fill(feed.at + 2, "0.08", "BUY", "LONG"))
    feed.poll()
    feed.poll()
    assert len(feed.pushes) == 2 and "数量 0.08 " in feed.pushes[-1][2]


def test_bark_unknown_receipt_retries_with_same_notification_id(feed):
    requests = []
    other_route = feed.route
    async def scenario():
        def timeout_once(req):
            if req.url.host == "api.day.app":
                requests.append(req.url.params.get("id"))
                if len(requests) == 1:
                    raise httpx.ReadTimeout("response lost", request=req)
            return other_route(req)
        await feed.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_once)) as client:
            feed.client = client
            feed.restart()
            await feed.service.add_targets(A)
            feed.orders[A].append(fill(feed.at + 1))
            await feed.service.poll_once(force_trades=True)
            feed.restart()
            await feed.service.poll_once(force_trades=True)
            feed.orders[A].append(fill(feed.at + 2))
            await feed.service.poll_once(force_trades=True)
    asyncio.run(scenario())
    assert len(requests) == 3 and requests[0] and requests[0] == requests[1] != requests[2]


def test_two_similar_real_fills_show_milliseconds_and_quantity(feed):
    feed.add()
    at = (feed.at // 1000 + 1) * 1000
    for offset, quantity in ((121, "0.010000011"), (122, "0.010000022")):
        feed.orders[A].append(fill(at + offset, quantity, "BUY", "LONG"))
        feed.poll()
        body = feed.pushes[-1][2]
        assert f".{offset})" in body and f"数量 {quantity} " in body
    assert len(feed.pushes) == 2


def test_retry_of_old_pending_alert_acquires_a_stable_bark_id(feed):
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    feed.add()
    feed.orders[A].append(fill(feed.at + 1))
    feed.reject.add("binance-copy-trade")
    feed.poll()
    state = feed.store.get_meta(WATCHER_META_KEY)
    state["snapshots"][A]["pending_trades"][0]["bark_params"].pop("id")
    feed.store.set_meta(WATCHER_META_KEY, state)
    ids = []
    for _ in range(2):
        feed.restart()
        feed.poll()
        pending = feed.store.get_meta(WATCHER_META_KEY)["snapshots"][A]["pending_trades"]
        ids.append(pending[0]["bark_params"].get("id"))
    assert ids[0] and ids[0] == ids[1]


def test_fragmented_reductions_then_receipt_generate_two_alerts_per_position(feed):
    now = int(time.time() * 1000)
    feed.add()
    for i in range(1, 16):
        feed.orders[A].append(fill(now + i, ".0001", "SELL", "LONG", orderId=f"reduce-{i}"))
        if i == 8:
            feed.restart()
        feed.poll()
    assert len(feed.pushes) == 1 and "首次减仓" in feed.pushes[0][1]
    # A larger add on the same side does not start a new position.
    feed.orders[A].append(fill(now + 16, ".01"))
    feed.orders[A].append(fill(now + 17, ".0001", "SELL", "LONG"))
    feed.poll()
    assert len(feed.pushes) == 2 and "开多" in feed.pushes[-1][1]
    receipt = dict(symbol="BTCUSDT", side="Long", status="All Closed", positionId="one",
                   opened=feed.at, closed=now + 18, closedVolume=".02", avgClosePrice="90000", closingPnl="2.12")
    feed.closed_positions[A] = [receipt]
    feed.poll()
    assert len(feed.pushes) == 3 and "全部平仓" in feed.pushes[-1][1] and "+2.12" in feed.pushes[-1][2]
    feed.restart()
    feed.closed_positions[A][0].update(closingPnl="2.15", updateTime=now + 19)
    feed.orders[A].append(fill(now + 5, ".0002", "SELL", "LONG", orderId="late"))
    feed.poll()
    assert len(feed.pushes) == 3
    feed.orders[A].append(fill(now + 21, ".001", "SELL", "LONG"))
    feed.poll()
    assert len(feed.pushes) == 4 and "首次减仓" in feed.pushes[-1][1]


def test_settlement_arrives_while_orders_unavailable_and_retries_once(feed):
    feed.add()
    t = int(time.time() * 1000)
    feed.closed_positions[A] = [dict(symbol="BTCUSDT", side="Long", status="All Closed", positionId="receipt",
                                     opened=feed.at, closed=t, closingPnl="-12.34")]
    feed.fail_history.add(A)
    feed.reject.add("binance-copy-trade")
    row = feed.poll()[A]
    assert row["trade_stale"] is True and row["close_summary"]["pnl_usd"] == -12.34
    assert len(feed.pushes) == 1 and "全部平仓" in feed.pushes[0][1]
    feed.restart()
    feed.reject.clear()
    feed.poll()
    feed.fail_history.clear()
    feed.poll()
    assert [p[3] for p in feed.pushes] == [503, 200]
    assert feed.pushes[0][:3] == feed.pushes[1][:3]


def test_reductions_are_independent_across_traders_sides_and_upgrade(feed):
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    feed.add(A + " " + B)
    for pid in (A, B):
        feed.orders[pid].append(fill(feed.at + 1, ".001", "SELL", "LONG"))
        feed.orders[pid].append(fill(feed.at + 1, ".002", "BUY", "SHORT"))
    feed.poll()
    assert len(feed.pushes) == 4
    state = feed.store.get_meta(WATCHER_META_KEY)
    for pid in (A, B):
        state["snapshots"][pid].pop("close_alerts")
        feed.orders[pid].append(fill(feed.at + 3, ".003", "SELL", "LONG"))
    feed.store.set_meta(WATCHER_META_KEY, state)
    feed.restart()
    feed.poll()
    assert len(feed.pushes) == 4

@pytest.mark.parametrize("status", [302, 202, 404])
def test_mobile_share_resolves_before_saving_targets(feed, status):
    share = "https://www.binance.com/zh-CN/qr/dplk1234567890123456789abc"
    requests = []

    def router(request):
        requests.append(str(request.url))
        if request.url.path.startswith("/zh-CN/qr/"):
            assert request.method == "GET"
            return httpx.Response(status, headers={"Location": "/en/copy-trading/lead-details/" + B} if status == 302 else {})
        return feed.route(request)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(router)) as client:
            service = CopyWatcherService(store=feed.store, http_client=client)
            raw = f"组合 {A} 和 [{share}]({share})"
            if status == 302:
                rows = await service.add_targets(raw)
                assert [row["portfolio_id"] for row in rows] == [A, B]
            else:
                with pytest.raises(ValueError, match="浏览器"):
                    await service.add_targets(raw)
                assert service.get_status()["configured_targets"] == []
        assert requests.count(share) == 1
        assert not feed.pushes

    asyncio.run(scenario())


def test_hidden_leverage_uses_own_same_contract_closes_without_changing_pnl(feed):
    t = feed.at
    old = t - 30 * 86400000

    def close(ref, side, at, lev):
        return dict(positionId=ref, symbol="BTCUSDT", side=side, status="All Closed",
                    opened=at - 2000, closed=at, updateTime=at, leverage=lev, closingPnl="1")

    feed.orders[A] = [fill(t)]
    feed.closed_positions[A] = [close("old", "Long", old, "8"), close("near", "Short", t-10, "30")]
    feed.closed_positions[B] = [close("other-account", "Long", t-20, "60")]
    feed.add(A + "," + B)
    feed.restart()
    r = feed.service.get_status()["items"]
    items = {a["portfolio_id"]: a for a in r}
    estimate = items[A]["inferred_positions"][0]["leverage_estimate"]
    assert (estimate["value"], estimate["side"], estimate["closed_at_ms"]) == (8, "LONG", old)
    assert items[B]["inferred_positions"][0]["leverage_estimate"]["value"] == 60
    history = items[A]["close_summary"]
    assert history["pnl_usd"] == 1 and len(history["positions"]) == 1
    assert history["positions"][0]["leverage"] == 30
    feed.closed_positions[A] = [close("near", "Short", t-10, "30"), close("newer", "Short", t+200, "77")]
    assert feed.poll()[A]["inferred_positions"][0]["leverage_estimate"]["value"] == 30
    feed.closed_positions[A] = [close("bad", "Long", t-20, "NaN")]
    assert not feed.poll()[A]["inferred_positions"][0].get("leverage_estimate")


def test_live_position_margin_precedes_historical_estimate(feed):
    feed.portfolio_data = {"positionShow": True, "marginBalance": "700"}
    feed.public_positions = [{"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmount": "1",
                             "notional": "4000", "positionInitialMargin": "200"}]
    feed.add()
    row = feed.poll()[A]["public_position_leverages"][0]
    assert (row["leverage"], row["basis"]) == (20, "position_initial_margin")
    feed.public_positions[0]["leverage"] = "9"
    row = feed.poll()[A]["public_position_leverages"][0]
    assert row["leverage"] == 9 and "basis" not in row
    feed.public_positions[0].update(leverage=None, positionInitialMargin="0", initialMargin="200", isolatedWallet="200")
    assert not feed.poll()[A]["public_position_leverages"]


def test_pre_upgrade_position_uses_entry_before_new_year_for_leverage():
    from datetime import datetime, timezone
    from opentradeledger.core.copy_watcher_closes import positions_with_leverage_estimates

    def ms(day):
        return int(datetime(2026, 12, day, tzinfo=timezone.utc).timestamp() * 1000)

    pos = {"symbol": "ETHUSDT", "position_side": "SHORT", "opened_at_bj": "12-30 09:00:00"}
    ref = {"symbol": "ETHUSDT", "side": "SHORT", "leverage": 5, "closed_at_ms": ms(29)}
    snapshot = {"inferred_positions": [pos], "trade_updated_at_ms": ms(31) + 86400000,
                "close_summary": {"positions": [ref, {**ref, "leverage": 9, "closed_at_ms": ms(31)}]}}
    assert positions_with_leverage_estimates(snapshot)[0]["leverage_estimate"]["value"] == 5


def test_inferred_pnl_retains_subcent_precision_for_margin_return(feed):
    feed.orders[A] = [fill(feed.at, qty="0.1", avgPrice="100.01234")]
    feed.mark_price = "100.05"
    feed.add()
    p = feed.poll()[A]["inferred_positions"][0]
    assert p["unrealized_pnl_usd"] == pytest.approx(0.003766)
    assert p["notional_usd"] == pytest.approx(10.001234)


def test_dense_recent_orders_cursor_across_lagging_totals_and_live_backfills():
    from opentradeledger.core.copy_watcher import PublicCopyWatcherClient

    now = 1_796_128_000_500
    start = now - 14 * 86_400_000
    base = now - 2_400_000
    orders = []
    for idx in range(450):
        # Cluster three identical anonymous TWAP fills on the 200th-from-newest boundary ms.
        if idx in (249, 250, 251):
            upd = base + 250 * 4_000 + 364
        else:
            upd = base + idx * 4_000 + 364
        placed = upd - 90_000 if idx % 25 == 0 else upd
        orders.append(
            {
                "symbol": "BTCUSDT",
                "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "side": "BUY",
                "type": "LIMIT",
                "positionSide": "LONG",
                "executedQty": "0.01",
                "avgPrice": "90000",
                "totalPnl": "0",
                "orderTime": placed,
                "orderUpdateTime": upd,
            }
        )
    order_calls = 0

    def route(req):
        nonlocal order_calls
        if req.method == "GET":
            return httpx.Response(200, json={"markPrice": "91000"})
        query = json.loads(req.content)
        if req.url.path.endswith("/position-history"):
            return httpx.Response(200, json={"code": "000000", "data": {"list": [], "total": 0}})
        order_calls += 1
        if order_calls == 2:
            # Simulate a delayed TWAP fill backfilling inside the initial window mid-poll.
            orders.append({**orders[-1], "orderTime": now - 500, "orderUpdateTime": now - 500})
        lo, hi, size = query["startTime"], query["endTime"], query["pageSize"]
        matched = sorted(
            (r for r in orders if lo <= r["orderUpdateTime"] < hi),
            key=lambda r: r["orderUpdateTime"],
            reverse=True,
        )
        # Mirror Binance's whole-second endTime truncation / lag on data.total.
        sec_hi = (hi // 1000) * 1000
        lagged_total = sum(1 for r in orders if lo <= r["orderUpdateTime"] < sec_hi)
        return httpx.Response(
            200,
            json={"code": "000000", "data": {"list": matched[:size], "total": lagged_total}},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
            client = PublicCopyWatcherClient(client=http)
            act = await client.fetch_trade_activity(A, now_ms=now)
            assert len(act.orders) == 450
            assert act.inferred_positions[0].qty == pytest.approx(4.5)
            assert order_calls <= 4

    asyncio.run(run())


def test_position_history_tolerates_live_shift_and_lagging_total():
    from opentradeledger.core.copy_watcher import PublicCopyWatcherClient

    now = 1_796_128_000_000
    start = now - 14 * 86_400_000
    positions = [
        {"positionId": f"p-{i}", "symbol": "ETHUSDT", "status": "Partially Closed", "updateTime": now - i * 1000}
        for i in range(204)
    ]
    positions.append(
        {
            "positionId": "baseline",
            "symbol": "BTCUSDT",
            "side": "BOTH",
            "status": "All Closed",
            "closed": start + 5_000,
            "updateTime": start + 5_000,
            "closedVolume": "1",
            "avgClosePrice": "89000",
            "closingPnl": "10",
        }
    )
    pos_calls = 0

    def route(req):
        nonlocal pos_calls
        if req.method == "GET":
            return httpx.Response(200, json={"markPrice": "91000"})
        query = json.loads(req.content)
        if req.url.path.endswith("/position-history"):
            pos_calls += 1
            if pos_calls == 2:
                # A live open/close update shifts page 1's last item onto page 2 mid-pagination.
                positions.insert(
                    0,
                    {"positionId": "live-new", "symbol": "SOLUSDT", "status": "Partially Closed", "updateTime": now},
                )
            size = query["pageSize"]
            offset = (query["pageNumber"] - 1) * size
            rows = positions[offset : offset + size]
            return httpx.Response(
                200,
                json={"code": "000000", "data": {"list": rows, "total": max(0, len(positions) - 2)}},
            )
        return httpx.Response(
            200,
            json={"code": "000000", "data": {"list": [fill(start + 10_000, pside="BOTH")], "total": 1}},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
            client = PublicCopyWatcherClient(client=http)
            act = await client.fetch_trade_activity(A, now_ms=now)
            assert act.inferred_positions[0].symbol == "BTCUSDT"
            assert act.inferred_positions[0].qty == pytest.approx(0.01)

    asyncio.run(run())


def test_single_page_total_drift_and_ignored_cursor_filter():
    from opentradeledger.core.copy_watcher import CopyWatcherError, PublicCopyWatcherClient

    now = 1_796_128_000_000
    start = now - 14 * 86_400_000
    mode = "single_overcount"

    def route(req):
        if req.method == "GET":
            return httpx.Response(200, json={"markPrice": "91000"})
        if req.url.path.endswith("/position-history"):
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": {
                        "list": [{"positionId": "b1", "symbol": "BTCUSDT", "side": "LONG", "status": "All Closed", "closed": start + 1000}],
                        "total": 2,
                    },
                },
            )
        if mode == "single_overcount":
            return httpx.Response(
                200,
                json={"code": "000000", "data": {"list": [fill(now - 5_000)], "total": 2}},
            )
        # Ignored time filter across full pages must fail closed instead of double-counting.
        rows = [fill(now - (i + 1) * 1_000, orderUpdateTime=now - (i + 1) * 1_000) for i in range(200)]
        return httpx.Response(200, json={"code": "000000", "data": {"list": rows, "total": 400}})

    async def run():
        nonlocal mode
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
            client = PublicCopyWatcherClient(client=http)
            act = await client.fetch_trade_activity(A, now_ms=now)
            assert len(act.orders) == 1 and act.inferred_positions[0].qty == pytest.approx(0.01)
            mode = "ignored_filter"
            with pytest.raises(CopyWatcherError, match="time filter ignored"):
                await client.fetch_trade_activity(A, now_ms=now)

    asyncio.run(run())


def test_watch_filters_preserve_cursors_and_skip_pre_upgrade_retries(feed):
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    feed.add()
    now = int(time.time() * 1000)
    feed.orders[A].append(fill(now + 1))
    feed.reject.add("binance-copy-trade")
    feed.poll()
    state = feed.store.get_meta(WATCHER_META_KEY)
    state["snapshots"][A]["pending_trades"][0].pop("category")
    feed.store.set_meta(WATCHER_META_KEY, state)
    prefs = feed.store.get_preferences()
    prefs.notifications.policy.kinds = ["watch_close"]
    feed.store.save_preferences(prefs)
    feed.pushes.clear()
    feed.reject.clear()
    feed.full[A] = False
    feed.orders[A].append(fill(now + 2, ".001", "SELL", "LONG"))
    feed.orders[A].append(fill(now + 3, ".001", "BUY", "BOTH"))
    feed.restart()
    assert feed.poll()[A]["pending_alert_count"] == 0 and not feed.pushes
    feed.closed_positions[A] = [dict(symbol="BTCUSDT", side="Long", status="All Closed", positionId="done", opened=feed.at,
                                     closed=now + 4, closedVolume=".02", avgClosePrice="90000", closingPnl="2")]
    feed.poll()
    assert len(feed.pushes) == 1 and "全部平仓" in feed.pushes[0][1]
    feed.full[A] = True
    prefs.notifications.policy.kinds += ["watch_open", "watch_reduce", "watch_one_way", "watch_slot"]
    feed.store.save_preferences(prefs)
    feed.restart()
    feed.poll()
    assert len(feed.pushes) == 1


def test_night_polls_advance_cursor_drop_retries_and_skip_late_overnight_fills(feed, monkeypatch):
    from datetime import datetime
    from opentradeledger.config import BEIJING

    evening = datetime(2026, 1, 2, 22, 59, tzinfo=BEIJING).timestamp()
    clock = [evening]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock[0], tz)

    monkeypatch.setattr("opentradeledger.config.datetime", Clock)
    monkeypatch.setattr(time, "time", lambda: clock[0])
    feed.at = int(evening * 1000) - 60000
    feed.orders[A] = [fill(feed.at)]
    prefs = feed.store.get_preferences()
    prefs.notifications.policy.limit_hours = True
    prefs.notifications.policy.end = "23:00"
    feed.store.save_preferences(prefs)
    feed.add()
    feed.reject.add("binance-copy-trade")
    feed.orders[A].append(fill(int(evening * 1000)))
    assert feed.poll()[A]["pending_alert_count"] == 1
    clock[0] += 60
    feed.reject.clear()
    feed.orders[A].append(fill(int(clock[0] * 1000)))
    assert feed.poll()[A]["pending_alert_count"] == 0
    feed.restart()
    clock[0] += 9 * 3600
    feed.orders[A].append(fill(int((clock[0] - 120) * 1000)))
    feed.poll()
    assert len(feed.pushes) == 1 and feed.pushes[0][-1] == 503
    feed.orders[A].append(fill(int(clock[0] * 1000)))
    feed.poll()
    assert len(feed.pushes) == 2 and feed.pushes[1][-1] == 200


def test_only_live_slot_keeps_deep_link_including_old_retry_and_test_ring(feed):
    from opentradeledger.core.copy_watcher import WATCHER_META_KEY

    feed.add()
    asyncio.run(feed.service.send_test_ring(A))
    assert feed.pushes[-1][1].startswith("[测试]")
    feed.reject.add("binance-copy-trade")
    feed.orders[A].append(fill(feed.at + 1))
    feed.poll()
    state = feed.store.get_meta(WATCHER_META_KEY)
    pending = state["snapshots"][A]["pending_trades"][0]
    pending["url"] = pending["bark_params"]["url"] = "bnc://old-link"
    feed.store.set_meta(WATCHER_META_KEY, state)
    feed.restart()
    feed.full[A] = False
    feed.reject.clear()
    assert feed.poll()[A]["pending_alert_count"] == 0
    assert {p[0] for p in feed.pushes if p[3] == 200 and not p[1].startswith("[测试]")} == {
        "binance-copy-slot", "binance-copy-trade",
    }


def test_small_public_fill_and_settlement_keep_price_and_pnl(feed):
    feed.add()
    at = int(time.time() * 1000)
    feed.orders[A].append(fill(at, ".001", "SELL", "LONG", orderId="small", avgPrice=".00000034", totalPnl="-.0012"))
    feed.poll()
    assert "0.00000034" in feed.pushes[-1][2] and "-0.0012 U" in feed.pushes[-1][2]
    feed.closed_positions[A] = [dict(symbol="BTCUSDT", side="Long", status="All Closed", positionId="tiny",
                                     opened=feed.at, closed=at, closedVolume=".001", avgClosePrice=".00000034", closingPnl="-.0012")]
    feed.poll()
    body = feed.pushes[-1][2]
    assert "全部平仓" in feed.pushes[-1][1] and "结算收益 -0.0012 U" in body
    assert "数量 0.001" in body.splitlines()[1] and "均价 0.00000034" in body.splitlines()[1]
