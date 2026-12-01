"""Derivative product boundaries in current snapshots and incremental history."""
import time

import httpx
import pytest

from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
from opentradeledger.adapters.bybit.sync import sync_bybit_venue
from opentradeledger.adapters.okx.client import OkxReadOnlyClient
from opentradeledger.adapters.okx.sync import sync_okx_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


@pytest.mark.asyncio
async def test_bybit_positions_exhaust_cursors_keep_both_hedge_legs_and_remove_overlap():
    first = [{"symbol": f"TEST{i}USDT", "positionIdx": 1, "side": "Buy", "size": "1"} for i in range(20)]
    short = {**first[-1], "positionIdx": 2, "side": "Sell"}

    def handler(req):
        assert req.url.params["settleCoin"] == "USDT"
        if req.url.params.get("cursor") == "second+/=":
            rows, cursor = [first[-1], short], ""
        else:
            rows, cursor = first, "second+/="
        return httpx.Response(200, json={"retCode": 0, "result": {"list": rows, "nextPageCursor": cursor}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BybitReadOnlyClient(api_key="k", api_secret="s", client=http, max_pages=1)
        assert await client.get_positions() == [*first, short]


@pytest.mark.asyncio
async def test_bybit_stale_groups_survive_legacy_upgrade_partial_pages_and_both_failures(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bybit")
    # v1.4.2 cached only the combined exchange response, without settleCoin.
    usd_t = {"symbol": "BTCUSDT", "side": "Buy", "size": "2"}
    usd_c = {"symbol": "ETHPERP", "side": "Buy", "size": "3"}
    scope.set_kv("snapshot", {"positions": [usd_t, usd_c], "_closed_pnl_backfilled_v2": True})
    failures = {"USDC"}
    successful = {"USDT": [{**usd_t, "size": "4"}], "USDC": []}

    def handler(req):
        path = req.url.path
        result = {"list": []}
        if path.endswith("/wallet-balance"):
            result = {"list": [{"totalEquity": "100"}]}
        elif path.endswith("/query-account-coins-balance"):
            result = {"balance": []}
        elif path.startswith(("/v5/asset/deposit/", "/v5/asset/withdraw/")):
            result = {"rows": []}
        elif path == "/v5/position/list":
            group = req.url.params["settleCoin"]
            if group in failures:
                if "cursor" in req.url.params:
                    return httpx.Response(200, json={"retCode": 10001, "retMsg": "page failed"})
                result = {"list": [{"symbol": "PARTIAL", "size": "1"}], "nextPageCursor": "fail"}
            else:
                result = {"list": successful[group]}
        return httpx.Response(200, json={"retCode": 0, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BybitReadOnlyClient(api_key="k", api_secret="s", client=http, max_windows=1)

        async def check(expected):
            result = await sync_bybit_venue(client, store, now_s=1)
            stored = scope.get_kv("snapshot")
            assert {r["symbol"]: r["size"] for r in stored["positions"]} == expected
            assert stored["warnings"] == result.warnings
            for group in failures:
                assert any(group.lower() in w.lower() and "stale" in w.lower() for w in result.warnings)
            if not failures:
                assert result.warnings == []

        await check({"BTCUSDT": "4", "ETHPERP": "3"})
        failures.add("USDT")
        await check({"BTCUSDT": "4", "ETHPERP": "3"})
        failures.remove("USDC")
        await check({"BTCUSDT": "4"})
        failures.clear()
        successful["USDT"] = []
        await check({})


@pytest.mark.asyncio
async def test_okx_contract_streams_backfill_replay_and_retain_only_failed_current_group(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("okx")
    now = int(time.time() * 1000)
    old = now - 7 * 86_400_000
    ids = {"SWAP": "BTC-USDT-SWAP", "FUTURES": "BTC-USDT-261225"}
    scope.set_kv("snapshot", {"_last_sync_ms": now, "positions": [{"instId": ids["SWAP"], "pos": "5"}],
                              "trade_fee": [{"makerU": "-0.0001"}]})
    failures = {("positions", "SWAP"), ("trade-fee", "SWAP"), ("fills-history", "FUTURES")}
    empty_groups = set()

    def handler(req):
        endpoint = req.url.path.rsplit("/", 1)[1]
        product = req.url.params.get("instType")
        if (endpoint, product) in failures:
            return httpx.Response(200, json={"code": "51000", "msg": "request failed"})
        rows = []
        if product in ids:
            inst = ids[product]
            if endpoint == "positions" and product not in empty_groups:
                rows = [{"instType": product, "instId": inst, "pos": "2"}]
            elif endpoint == "trade-fee":
                rows = [{"makerU": "-0.0003"}]
            elif endpoint == "instruments":
                rows = [{"instId": inst, "ctVal": "0.1", "ctValCcy": "BTC"}]
            elif endpoint == "positions-history":
                rows = [{"instId": inst, "posId": product + "-pos", "direction": "long", "cTime": str(old - 2),
                         "uTime": str(old), "closeTotalPos": "1", "openAvgPx": "100", "closeAvgPx": "110",
                         "realizedPnl": "0.9", "fee": "-0.1", "ccy": "USDT"}]
            elif endpoint == "fills-history":
                # Older records past the two-day incremental boundary, one per page.
                after = req.url.params.get("after")
                if after is None:
                    rows = [{"instId": inst, "billId": product + "-1", "ts": str(old), "side": "sell", "fillSz": "1",
                             "fillPx": "110", "fee": "-0.05", "feeCcy": "USDT", "execType": "T"}]
                elif after == product + "-1":
                    rows = [{"instId": inst, "billId": product + "-2", "ts": str(old - 1), "side": "buy",
                             "fillSz": "1", "fillPx": "100", "fee": "-0.05", "feeCcy": "USDT", "execType": "T"}]
            elif endpoint in ("bills", "bills-archive"):
                rows = [{"instId": inst, "billId": product + "-bill", "ts": str(old)}]
        return httpx.Response(200, json={"code": "0", "data": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OkxReadOnlyClient(api_key="k", api_secret="s", passphrase="p", client=http, page_limit=1, max_pages=1)
        outcome = await sync_okx_venue(client, store, now_s=now // 1000)
        snap = scope.get_kv("snapshot")
        assert {r["instId"]: r["pos"] for r in snap["positions"]} == {ids["SWAP"]: "5", ids["FUTURES"]: "2"}
        assert sorted(r["makerU"] for r in snap["trade_fee"]) == ["-0.0001", "-0.0003"]
        assert set(r["instId"] for r in snap["instruments"]) == set(ids.values())
        assert any("fills" in w and "futures" in w.lower() for w in outcome.warnings)

        failures.clear()
        empty_groups.add("FUTURES")
        for _ in range(2):
            outcome = await sync_okx_venue(client, store, now_s=now // 1000)
            snap = scope.get_kv("snapshot")
            assert not outcome.warnings
            assert [(r["instId"], r["pos"]) for r in snap["positions"]] == [(ids["SWAP"], "2")]
            assert sorted(r["billId"] for r in snap["fills"]) == ["FUTURES-1", "FUTURES-2", "SWAP-1", "SWAP-2"]
            assert sorted(r["instId"] for r in snap["positions_history"]) == sorted(ids.values())
            assert sorted(r["billId"] for r in snap["bills"]) == ["FUTURES-bill", "SWAP-bill"]
            service = LedgerService(store, CredentialVault(tmp_path), build_default_registry())
            dashboard = service.get_dashboard(range_key="all", force_demo=False)
            assert sorted((t["symbol"], t["qty"], t["net_pnl_usd"]) for t in dashboard["trades"]) == [
                ("BTC_USDT", 0.1, 0.9), ("BTC_USDT_261225", 0.1, 0.9),
            ]


@pytest.mark.asyncio
async def test_okx_trade_ids_without_bill_ids_are_local_to_each_instrument(tmp_path):
    def handler(req):
        rows = []
        if req.url.path.endswith("/trade/fills-history"):
            inst = "ETH-USD-SWAP" if req.url.params["instType"] == "SWAP" else "ETH-USD-261225"
            rows = [{"instId": inst, "tradeId": "1", "ts": "42"}]
        return httpx.Response(200, json={"code": "0", "data": rows})

    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OkxReadOnlyClient(api_key="k", api_secret="s", passphrase="p", client=http)
        for _ in range(2):
            await sync_okx_venue(client, store, now_s=10)
            fills = store.venue_scope("okx").get_kv("snapshot")["fills"]
            assert sorted(row["instId"] for row in fills) == ["ETH-USD-261225", "ETH-USD-SWAP"]
