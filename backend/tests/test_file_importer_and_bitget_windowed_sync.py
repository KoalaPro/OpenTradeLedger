"""Tests for Bitget 90-day windowed history sync and universal 11-exchange file importer."""

from __future__ import annotations

import base64
import io
import zipfile
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from opentradeledger.adapters.bitget.accounting import build_bitget_venue_ledger
from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.bitget.sync import sync_bitget_venue
from opentradeledger.adapters.compat_creds import BitgetCredentials
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.api.app import create_app
from opentradeledger.core.file_importer import (
    commit_venue_import,
    list_import_batches,
    preview_venue_import,
    rollback_import_batch,
)
from opentradeledger.core.store import LedgerStore

ALL_VENUES_TEST_SUPPORT = (
    "binance", "okx", "bybit", "gate", "bitget",
    "mexc", "easicoin", "hyperliquid", "kucoin", "bingx", "htx",
)


@pytest.mark.asyncio
async def test_bitget_uta_windowed_history_covers_90d_and_records_warnings() -> None:
    now_ms = 1_797_346_000_000
    seen_calls: list[tuple[str, str, int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        path = request.url.path
        cat = q.get("category", "")
        st = int(q.get("startTime", 0))
        et = int(q.get("endTime", 0))
        seen_calls.append((path, cat, st, et))
        # Simulate 30d window constraint: every request span must be <= 30d
        assert et - st <= 30 * 86400 * 1000
        if path == "/api/v3/position/history-position" and cat == "USDT-FUTURES":
            # Return one position in the older 30-60d window
            if st <= now_ms - 45 * 86400 * 1000 <= et:
                return httpx.Response(200, json={
                    "code": "00000",
                    "data": {"list": [{"positionId": "p_old_45d", "symbol": "BTCUSDT", "updatedTime": str(now_ms - 45 * 86400 * 1000)}], "cursor": ""},
                })
        if path == "/api/v3/position/history-position" and cat == "COIN-FUTURES":
            return httpx.Response(200, json={"code": "40099", "msg": "coin-futures not enabled"})
        return httpx.Response(200, json={"code": "00000", "data": {"list": None, "cursor": ""}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("k", "s", "p"), http_client=http)
        client._clock_ms = lambda: now_ms  # type: ignore[method-assign]
        warnings: list[str] = []
        rows = await client.fetch_history_positions(
            since_sec=(now_ms // 1000) - 90 * 86400,
            account_mode="UTA",
            warnings_out=warnings,
        )
    assert any(r["positionId"] == "p_old_45d" for r in rows)
    assert any(cat == "USDC-FUTURES" for _, cat, _, _ in seen_calls)
    assert any("40099" in w for w in warnings)


def _sample_bitget_files() -> list[tuple[str, bytes]]:
    pos_csv = (
        "交易对,交易类型,持仓方向,保证金模式,开仓时间,平仓时间,开仓均价,平仓均价,平仓数量,平仓价值,仓位盈亏,资金费用,开仓手续费,平仓手续费\n"
        "BTCUSDT,usdt contract,Short,Cross,2026-09-01 02:41:20,2026-09-01 08:05:40,79100,78655.8,0.0625,4915.9875,23.8241575,0.26020648125USDT,-0.98875USDT,-2.9495925USDT\n"
        "VVVUSDT,usdt contract,Long,Cross,2026-11-07 11:56:40,2026-11-07 16:23:30,20.895304875087,21.001057482413,41.23,865.8736,3.32374778787438,-0.086562385USDT,-0.516908052USDT,-0.51952416USDT\n"
    ).encode("utf-8-sig")

    ord_csv = (
        "时间,订单号,交易类型,订单类型,委托类型,币对,基准货币,计价货币,方向,价格,委托量,成交量,成交均价,成交额,手续费,状态,持仓均价,只减仓,已实现盈亏,已实现收益率\n"
        "2026-11-07 16:23:30,\t1502877381696909312,usdt contract,GTC,market,VVVUSDT,VVV,USDT,Close long,,41.23,41.23,21.001,865.87,0.5195USDT,full fill,--,--,--,--\n"
    ).encode("utf-8-sig")

    fill_csv = (
        "时间,订单号,交易类型,委托类型,币对,基准货币,计价货币,方向,成交价,成交量,成交额,手续费\n"
        "2026-11-07 16:23:30,\t1502877381696909312,usdt contract,market,VVVUSDT,VVV,USDT,Close long,20.997,17.67,371.01699,0.222610194USDT\n"
        "2026-11-07 16:23:30,\t1502877381696909312,usdt contract,market,VVVUSDT,VVV,USDT,Close long,20.997,17.67,371.01699,0.222610194USDT\n"
    ).encode("utf-8-sig")

    dep_csv = (
        "时间,类型,充提账户,币种,数量,地址,交易ID,状态\n"
        "2026-11-07 11:48:31,Deposit,Unified trading account,USDT,128.182255,On-chain address,0xabc123,Successful\n"
    ).encode("utf-8-sig")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("20261215_225757_1.csv", ord_csv)
        zf.writestr("20261215_225757_2.csv", fill_csv)

    return [
        ("导出统一交易账户历史仓位 6309942693-2026-12-15 22:57:57.170.csv", pos_csv),
        ("导出统一交易账户历史委托 6309942693-2026-12-15 22:57:28.940.zip", zbuf.getvalue()),
        ("导出充提记录 6309942693-2026-12-15 22:57:23.119.csv", dep_csv),
        ("导出理财-简单赚币活期-申购 6309942693-2026-12-15 22:57:27.938.csv", "时间,币种,数量\n".encode("utf-8-sig")),
    ]


def test_bitget_import_precision_api_dedup_uid_guard_and_rollback(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bitget")
    scope.set_kv("account_uid", "6309942693")
    scope.set_kv("live_bundle", {"uid": "6309942693", "account_mode": "UTA", "uta_assets": {"accountEquity": "100"}})

    # Seed an existing API record matching the 2026-09-01 08:05:40 BTCUSDT short position (with ms precision)
    scope.upsert_records(
        "positions_history",
        [{
            "positionId": "api_pos_btc_1",
            "symbol": "BTCUSDT",
            "posSide": "short",
            "createdTime": "1788201680123",
            "updatedTime": "1788221140214",
            "openPriceAvg": "79100",
            "closePriceAvg": "78655.8",
            "closeTotalPos": "0.0625",
            "cumRealisedPnl": "27.7625",
            "netProfit": "24.08436398",
            "totalFunding": "0.26020648",
            "openFeeTotal": "-0.98875",
            "closeFeeTotal": "-2.9495925",
        }],
        key_fn=lambda r, _i: str(r["positionId"]),
        ts_fn=lambda r: float(r["updatedTime"]),
    )

    files = _sample_bitget_files()
    prev = preview_venue_import(store, "bitget", files, tz_offset_hours=8)
    assert not prev["uid_mismatch"]
    assert prev["detected_uids"] == ["6309942693"]
    # BTCUSDT matches existing API record -> skipped as duplicate; VVVUSDT is new!
    assert prev["categories"]["positions"]["new"] == 1
    assert prev["categories"]["positions"]["duplicates"] == 1
    # Two same-second identical split fills in one batch must both be kept
    assert prev["categories"]["fills"]["new"] == 2
    assert prev["categories"]["orders"]["new"] == 1
    assert prev["categories"]["transfers"]["new"] == 1

    committed = commit_venue_import(store, "bitget", files, tz_offset_hours=8)
    assert committed["committed"] is True
    assert committed["totals"]["new"] == 5

    # Verify accounting builds cleanly with exact netProfit formula on imported VVVUSDT
    reg = build_default_registry()
    bundle = build_bitget_venue_ledger(store, reg.get("bitget").meta, journals={}, now_s=1_797_346_000)
    assert bundle is not None
    assert len(bundle.trades) == 2
    vvv = next(t for t in bundle.trades if "VVV" in (t.get("symbol") or t.get("contract") or ""))
    assert abs(Decimal(str(vvv["gross_pnl_usd"])) - Decimal("4.3602")) < Decimal("0.01")

    # Re-previewing same files must yield 0 new
    prev2 = preview_venue_import(store, "bitget", files, tz_offset_hours=8)
    assert prev2["totals"]["new"] == 0

    # Rollback removes only imported rows and preserves API record
    rb = rollback_import_batch(store, "bitget", committed["batch_id"])
    assert rb["deleted_count"] == 5
    remaining = scope.load_records("positions_history")
    assert len(remaining) == 1 and remaining[0]["positionId"] == "api_pos_btc_1"

    # UID mismatch must be blocked
    scope.set_kv("account_uid", "9999999999")
    bad_prev = preview_venue_import(store, "bitget", files, tz_offset_hours=8)
    assert bad_prev["uid_mismatch"] is True
    with pytest.raises(ValueError):
        commit_venue_import(store, "bitget", files, tz_offset_hours=8)


@pytest.mark.parametrize("venue_id", ALL_VENUES_TEST_SUPPORT)
def test_all_eleven_exchanges_support_import_dedup_and_rollback(tmp_path: Path, venue_id: str) -> None:
    store = LedgerStore(tmp_path)
    pos_csv = (
        "Symbol,Side,Open Time,Close Time,Entry Price,Exit Price,Qty,Realized PnL,Fee\n"
        "ETHUSDT,Long,2026-08-01 10:00:00,2026-08-01 11:00:00,3000,3100,1.5,148.5,-1.5\n"
    ).encode("utf-8")
    files = [("position_history.csv", pos_csv)]
    res = commit_venue_import(store, venue_id, files, tz_offset_hours=8)
    assert res["totals"]["new"] == 1
    assert len(list_import_batches(store, venue_id)) == 1
    # Second pass is 100% deduplicated
    prev2 = preview_venue_import(store, venue_id, files, tz_offset_hours=8)
    assert prev2["totals"]["new"] == 0
    # Rollback succeeds
    rb = rollback_import_batch(store, venue_id, res["batch_id"])
    assert rb["deleted_count"] == 1
    assert list_import_batches(store, venue_id) == []


def test_exchange_import_api_endpoints(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path)
    client = TestClient(app)
    # Skip auth setup so local test client is authorized
    client.post("/api/v1/auth/skip")

    csv_b64 = base64.b64encode(
        "交易对,持仓方向,开仓时间,平仓时间,开仓均价,平仓均价,平仓数量,仓位盈亏,资金费用,开仓手续费,平仓手续费\n"
        "ETHUSDT,Long,2026-08-10 10:00:00,2026-08-10 12:00:00,3000,3050,2,96,0,-2,-2\n".encode("utf-8-sig")
    ).decode("ascii")
    body = {"tz_offset_hours": 8, "files": [{"name": "pos.csv", "content_b64": csv_b64}]}

    r_prev = client.post("/api/v1/exchanges/bitget/imports/preview", json=body)
    assert r_prev.status_code == 200
    assert r_prev.json()["totals"]["new"] == 1

    r_commit = client.post("/api/v1/exchanges/bitget/imports/commit", json=body)
    assert r_commit.status_code == 200
    batch_id = r_commit.json()["batch_id"]
    assert batch_id

    r_list = client.get("/api/v1/exchanges/bitget/imports")
    assert r_list.status_code == 200
    assert len(r_list.json()["batches"]) == 1

    r_del = client.delete(f"/api/v1/exchanges/bitget/imports/{batch_id}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted_count"] == 1
