from pathlib import Path

import httpx
import pytest

from opentradeledger.adapters.compat_creds import MexcCredentials
from opentradeledger.adapters.mexc.accounting import build_mexc_venue_ledger
from opentradeledger.adapters.mexc.client import MexcReadOnlyClient
from opentradeledger.adapters.mexc.sync import sync_mexc_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore


DAY = 86_400
NOW = 1_730_000_000
DEP = "/api/v3/capital/deposit/hisrec"
WD = "/api/v3/capital/withdraw/history"


def card_for(store):
    bundle = build_mexc_venue_ledger(
        store, build_default_registry().get("mexc").meta, journals={}, now_s=NOW,
    )
    return bundle.exchange_card


def test_principal_uses_settled_external_transfers_and_receiver_amount(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("live_bundle", {"refer_code": "test", "spot_tickers": {"ETH": "5000"}})
    timestamp = NOW * 1000
    previous_minute = timestamp // 60_000 * 60_000 - 60_000
    scope.set_kv("transfer_minute_closes", {f"ETH:{previous_minute}": "2000"})
    rows = [
        {"_source": "fut_transfer", "state": "SUCCESS", "type": "IN", "amount": "900", "currency": "USDT"},
        {"_source": "spot_deposit", "status": 5, "coin": "USDT-PLASMA", "amount": "90", "network": "PLASMA"},
        {"_source": "spot_deposit", "status": 12, "coin": "USDC-ALGO", "amount": "10", "network": "Algorand(ALGO)"},
        {"_source": "spot_deposit", "status": 5, "coin": "ETH-ARB", "amount": ".025", "network": "Arbitrum One(ARB)"},
        {"_source": "spot_deposit", "status": 5, "coin": "ETH-ARB", "amount": ".005"},
        {"_source": "spot_deposit", "status": 7, "coin": "USDT", "amount": "500"},
        # The wallet was debited 40; the recipient got 39.8 after the network fee.
        {"_source": "spot_withdraw", "status": 7, "coin": "USDT-ARB", "amount": "40", "transactionFee": ".2"},
        {"_source": "spot_withdraw", "status": 6, "coin": "USDT", "amount": "55"},
        {"_source": "spot_withdraw", "status": 9, "coin": "USDT", "amount": "44"},
        {"_source": "spot_deposit", "status": 5, "coin": "UNKNOWN", "amount": "5"},
    ]
    scope.upsert_records("transfers", [dict(r, _time_ms=timestamp) for r in rows],
                         key_fn=lambda r, i: str(i), ts_fn=lambda r: timestamp)
    card = card_for(store)
    assert card["net_principal_usd"] == 120.2
    assert card["net_principal_incomplete"] is True
    assert card["net_principal_basis"] == "observed_transfers"
    assert card["net_principal_unpriced_assets"] == ["UNKNOWN"]


def test_only_internal_movements_use_explicit_equity_estimate(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("live_bundle", {"spot_balances": [{"asset": "USDT", "free": "80"}]})
    scope.upsert_records("transfers", [
        {"_source": "fut_transfer", "state": "SUCCESS", "type": "OUT", "amount": "600", "currency": "USDT"},
    ], key_fn=lambda r: "internal", ts_fn=lambda r: 0)
    card = card_for(store)
    assert card["net_principal_usd"] == 80
    assert card["net_principal_basis"] == "equity_estimate"
    assert card["net_principal_incomplete"] is True


def mock_exchange(path, payload):
    if path == "/api/v3/account":
        payload = {"balances": [{"asset": "USDT", "free": "100"}]}
    elif path.startswith("/api/v1/"):
        payload = {"success": True, "data": []}
    return httpx.Response(200, json=payload)


@pytest.mark.asyncio
async def test_full_sync_covers_recent_90_days_and_splits_capped_pages():
    now_ms = NOW * 1000
    stamps = [now_ms - 90 * DAY * 1000 + 1, now_ms - 31 * DAY * 1000, now_ms - 500]
    # Spread >1000 IDs over two timestamps in the same API window.
    deposits = [
        {"id": str(i), "insertTime": stamps[1] + i % 2, "amount": "1", "coin": "USDT", "status": 5}
        for i in range(1002)
    ]
    deposits += [{"id": str(ts), "insertTime": ts, "amount": "2", "coin": "USDT", "status": 5}
                 for ts in (stamps[0], stamps[-1])]
    calls = []

    def handler(req):
        path = req.url.path
        if path not in (DEP, WD):
            return mock_exchange(path, [])
        q = req.url.params
        start, end = int(q["startTime"]), int(q["endTime"])
        calls.append((path, start, end))
        if end - start >= 7 * DAY * 1000 or start < now_ms - 90 * DAY * 1000:
            return httpx.Response(400, json={"code": 33333})
        found = [r for r in deposits if start <= r["insertTime"] <= end] if path == DEP else []
        return httpx.Response(200, json=found[:int(q["limit"])])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: now_ms)
        items = await client.fetch_cashflows_and_rebates(since_sec=NOW - 365 * DAY, do_full=True)
    assert {i["id"] for i in items} == {r["id"] for r in deposits}
    for path in (DEP, WD):
        spans = sorted((start, end) for name, start, end in calls if name == path)
        frontier = spans[0][0] - 1
        for start, end in spans:
            assert start <= frontier + 1
            assert 0 <= end - start < 7 * DAY * 1000
            frontier = max(frontier, end)
        assert spans[0][0] <= stamps[0]
        assert frontier == now_ms


@pytest.mark.asyncio
async def test_upgrade_backfills_on_normal_sync_and_retries_incomplete_history(tmp_path: Path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("backfill_completed", True)
    scope.set_kv("cashflow_sync_sec", NOW)
    old = {"_key": "spot_dep_old", "_source": "spot_deposit", "id": "old", "coin": "USDT",
           "amount": "9", "status": 5, "insertTime": (NOW - 120 * DAY) * 1000}
    scope.upsert_records("transfers", [old], key_fn=lambda r: r["_key"], ts_fn=lambda r: r["insertTime"])
    historical_ms = (NOW - 60 * DAY) * 1000
    state = {"now": NOW, "withdraw": "malformed", "deposit": True}
    calls = []

    def handler(req):
        path = req.url.path
        if path not in (DEP, WD):
            return mock_exchange(path, [])
        start, end = map(int, (req.url.params["startTime"], req.url.params["endTime"]))
        calls.append((path, start, end))
        if start <= historical_ms <= end:
            if path == WD and state["withdraw"] == "malformed":
                return httpx.Response(200, json={"code": 33333})
            if path == WD and state["withdraw"] == "ok":
                return httpx.Response(200, json=[{"id": "out", "applyTime": historical_ms, "amount": "3", "coin": "USDT", "status": 7}])
            if path == DEP and state["deposit"]:
                return httpx.Response(200, json=[{"id": "in", "insertTime": historical_ms, "amount": "20", "coin": "USDT", "status": 5}])
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: state["now"] * 1000)
        first = await sync_mexc_venue(client, store, now_s=NOW)
        assert first.warnings
        assert card_for(store)["net_principal_usd"] == 29
        state.update(now=NOW + 180, withdraw="ok", deposit=False)
        await sync_mexc_venue(client, store, now_s=state["now"])
        assert card_for(store)["net_principal_usd"] == 26
        calls.clear()
        state.update(now=NOW + 360, withdraw="empty")
        await sync_mexc_venue(client, store, now_s=state["now"])
        assert calls and all(start > historical_ms for _, start, _ in calls)
        assert card_for(store)["net_principal_usd"] == 26


@pytest.mark.asyncio
async def test_unpageable_ties_and_malformed_rows_do_not_claim_complete_history():
    now_ms = NOW * 1000

    def handler(req):
        path = req.url.path
        if path == DEP:
            # 1000 deposits share the same millisecond; the endpoint has no offset.
            return httpx.Response(200, json=[
                {"id": str(i), "insertTime": now_ms, "coin": "USDT", "amount": "1", "status": 5}
                for i in range(1000)
            ])
        if path == WD:
            # Same ID as an already-confirmed record, but this malformed row cannot replace it.
            return httpx.Response(200, json=[{"id": "confirmed", "applyTime": now_ms}])
        return mock_exchange(path, [])

    warnings = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: now_ms)
        items = await client.fetch_cashflows_and_rebates(since_sec=NOW, warnings_out=warnings)
    assert len({r["id"] for r in items if r["_source"] == "spot_deposit"}) == 1000
    assert all(r["id"] != "confirmed" for r in items)
    assert any("spot_deposit" in msg for msg in warnings)
    assert any("spot_withdraw" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_permission_failure_on_one_spot_history_keeps_other_reads():
    now_ms = NOW * 1000

    def handler(req):
        if req.url.path == DEP:
            return httpx.Response(403, json={"code": 700007, "msg": "No permission"})
        if req.url.path == WD:
            return httpx.Response(200, json=[
                {"id": "ok", "applyTime": now_ms, "coin": "USDT", "amount": "1", "status": 7}
            ])
        if "/rebate/detail" in req.url.path:
            return httpx.Response(403, json={"code": 700007, "msg": "No referral permission"})
        return mock_exchange(req.url.path, [])

    warnings = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MexcReadOnlyClient(MexcCredentials(api_key="k", api_secret="s"), http_client=http, clock_ms=lambda: now_ms)
        rows = await client.fetch_cashflows_and_rebates(since_sec=NOW - 100, warnings_out=warnings)
    assert [row["id"] for row in rows] == ["ok"]
    assert any("spot_deposit" in msg for msg in warnings)


def test_unexplained_equity_change_is_separate_from_identified_hold_earnings(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("live_bundle", {"spot_balances": [{"asset": "USDT", "free": "100"}]})
    scope.upsert_records("transfers", [
        {"_source": "spot_deposit", "status": 5, "coin": "USDT", "amount": "60"},
        {"_source": "fut_transfer", "state": "SUCCESS", "type": "IN", "amount": "5",
         "currency": "USDT", "txid": "ContractHold_test", "createTime": NOW * 1000},
    ], key_fn=lambda r, i: str(i), ts_fn=lambda r: 0)
    bundle = build_mexc_venue_ledger(store, build_default_registry().get("mexc").meta, journals={}, now_s=NOW)
    other = next(stream for stream in bundle.reconcile_streams if stream["key"] == "mexc_other_net")
    assert other["amount_usd"] == 40
    assert "未归因" in other["title_zh"]
    assert "+5.00 U" in other["detail_zh"]
    assert "+35.00 U" in other["detail_zh"]
