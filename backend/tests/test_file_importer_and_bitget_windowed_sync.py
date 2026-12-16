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


def _build_minimal_xlsx(rows_by_col: list[dict[str, str]]) -> bytes:
    """Create a valid minimal .xlsx archive in memory without openpyxl."""
    from xml.sax.saxutils import escape

    sheet_rows: list[str] = []
    for r_idx, col_map in enumerate(rows_by_col, start=1):
        cells: list[str] = []
        for col_letter, val in col_map.items():
            cells.append(f'<c r="{col_letter}{r_idx}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData>'
        "</worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_binance_xlsx_fills_and_statement_zero_dep_and_dedup(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    scope.set_kv("account_uid", "9988776655")
    # Seed 1 existing API fill & 1 existing API cashflow
    scope.upsert_records(
        "fills",
        [
            {
                "symbol": "ETHUSDT",
                "id": 10001,
                "orderId": 888001,
                "side": "BUY",
                "price": "3000",
                "qty": "1",
                "quoteQty": "3000",
                "commission": "0.6",
                "commissionAsset": "USDT",
                "realizedPnl": "0",
                "time": 1782466334000,
                "positionSide": "BOTH",
                "maker": False,
                "buyer": True,
            }
        ],
        key_fn=lambda r: f"{r['symbol']}_{r['id']}",
        ts_fn=lambda r: float(r["time"]),
    )
    scope.upsert_records(
        "cashflows",
        [
            {
                "cf_key": "c2c_22900000000000000001",
                "cf_type": "C2C_BUY",
                "time_ms": 1782217969000,
                "asset": "USDT",
                "amount": "100",
                "fee": "0",
            }
        ],
        key_fn=lambda r: r["cf_key"],
        ts_fn=lambda r: float(r["time_ms"]),
    )

    # Binance futures fills export with 9-row banner + offset columns (C..O)
    # Two fills share the same orderId 888001: 10001 is duplicate, 10002 must be imported!
    fills_xlsx = _build_minimal_xlsx(
        [
            {"C": "合约交易历史记录"},
            {"C": "姓名", "D": "TestUser", "F": "邮箱", "G": "test@example.com"},
            {"C": "用户 ID", "D": "9988776655", "F": "周期(UTC+8)", "G": "2026-06-26"},
            {},
            {
                "C": "用户ID", "D": "时间", "E": "代币名称/币种名称/币对", "F": "方向",
                "G": "价格", "H": "数量", "I": "金额", "J": "手续费",
                "K": "已实现利润", "L": "买家", "M": "做市商", "N": "交易 ID", "O": "订单编号",
            },
            {
                "C": "9988776655", "D": "2026-06-26 17:32:14", "E": "ETHUSDT", "F": "BUY",
                "G": "3000", "H": "1", "I": "3000", "J": "0.6 USDT",
                "K": "0", "L": "true", "M": "false", "N": "10001", "O": "888001",
            },
            {
                "C": "9988776655", "D": "2026-06-26 17:32:15", "E": "ETHUSDT", "F": "BUY",
                "G": "3000", "H": "0.5", "I": "1500", "J": "0.0005 BNB",
                "K": "0", "L": "true", "M": "true", "N": "10002", "O": "888001",
            },
        ]
    )

    # Binance mixed statement export (P2P + Deposit + Fee + Funding Fee + internal Transfer)
    stmt_xlsx = _build_minimal_xlsx(
        [
            {"C": "交易流水"},
            {"C": "用户 ID", "D": "9988776655"},
            {"C": "用户 ID", "D": "时间", "E": "账户", "F": "操作", "G": "币种", "H": "变更", "I": "备注"},
            {"C": "9988776655", "D": "2026-06-23 20:32:49", "E": "Funding", "F": "P2P Trading", "G": "USDT", "H": "100", "I": "P2P - 22900000000000000001"},
            {"C": "9988776655", "D": "2026-07-04 10:00:25", "E": "Spot", "F": "Deposit", "G": "USDT", "H": "50.5", "I": ""},
            {"C": "9988776655", "D": "2026-06-26 20:00:00", "E": "USD-M Futures", "F": "Funding Fee", "G": "USDT", "H": "-0.12", "I": ""},
            {"C": "9988776655", "D": "2026-06-26 20:01:00", "E": "Spot", "F": "Transfer Between Spot and UM Futures", "G": "USDT", "H": "-100", "I": ""},
        ]
    )

    res = commit_venue_import(
        store,
        "binance",
        [("Binance-合约交易历史记录.xlsx", fills_xlsx), ("Binance-交易流水.xlsx", stmt_xlsx)],
        tz_offset_hours=8,
    )
    assert res["uid_mismatch"] is False
    assert res["detected_uids"] == ["9988776655"]
    # 1 new fill (10002), 1 dup fill (10001); 2 new statement rows (Deposit + Funding Fee), 1 dup P2P, 1 skipped internal transfer
    assert res["totals"]["new"] == 3
    assert res["totals"]["duplicates"] == 2
    fills = scope.load_records("fills")
    assert len(fills) == 2
    new_fill = next(f for f in fills if str(f["id"]) == "10002")
    assert new_fill["positionSide"] == "BOTH"
    assert new_fill["commissionAsset"] == "BNB"
    assert new_fill["maker"] is True
    assert len(scope.load_records("cashflows")) == 2
    assert len(scope.load_records("income")) == 1


def test_mexc_xlsx_positions_uid_priority_and_short_dedup(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("account_uid", "55667788")
    # Seed 1 existing API short position (BTC_USDT) and 1 stock-futures long position (SPCXSTOCK_USDT)
    scope.upsert_records(
        "positions_history",
        [
            {
                "positionId": 1524532446,
                "symbol": "BTC_USDT",
                "positionType": 2,
                "openType": 1,
                "closeVol": 17,
                "openAvgPrice": 83506.7,
                "closeAvgPrice": 80703,
                "realised": 4.6931,
                "createTime": 1792584151000,
                "updateTime": 1792797441000,
            },
            {
                "positionId": 1498029813,
                "symbol": "SPCXSTOCK_USDT",
                "positionType": 1,
                "openType": 2,
                "closeVol": 1300,
                "openAvgPrice": 100.0,
                "closeAvgPrice": 99.0,
                "realised": -10.53,
                "createTime": 1789479868000,
                "updateTime": 1789480234000,
            },
        ],
        key_fn=lambda r: str(r["positionId"]),
        ts_fn=lambda r: float(r["updateTime"]),
    )

    mexc_xlsx = _build_minimal_xlsx(
        [
            {
                "A": "UID", "B": "合约", "C": "开仓时间(UTC+08:00)", "D": "平仓时间",
                "E": "保证金模式", "F": "开仓均价", "G": "平仓均价", "H": "方向",
                "I": "平仓数量（张）", "J": "手续费", "K": "已实现盈亏", "L": "状态",
            },
            {
                "A": "55667788", "B": "BTCUSDT", "C": "2026-10-21 20:02:31", "D": "2026-10-24 07:17:21",
                "E": "逐仓", "F": "83506.7", "G": "80703", "H": "空",
                "I": "17", "J": "0.1116USDT", "K": "4.6931USDT", "L": "全部平仓",
            },
            {
                "A": "55667788", "B": "SPCXUSDT", "C": "2026-09-15 21:44:28", "D": "2026-09-15 21:50:34",
                "E": "全仓", "F": "100.0", "G": "99.0", "H": "多",
                "I": "1300", "J": "0.2USDT", "K": "-10.53USDT", "L": "全部平仓",
            },
            {
                "A": "55667788", "B": "ETHUSDT", "C": "2026-07-01 10:00:00", "D": "2026-07-01 11:00:00",
                "E": "全仓", "F": "3000", "G": "3100", "H": "多",
                "I": "10", "J": "0.5USDT", "K": "100USDT", "L": "全部平仓",
            },
        ]
    )

    # Filename contains 8-digit dates 20260619-20261216; in-file UID 55667788 must win!
    res = commit_venue_import(
        store,
        "mexc",
        [("历史仓位-20260619-20261216_1797393588031.xlsx", mexc_xlsx)],
        tz_offset_hours=8,
    )
    assert res["uid_mismatch"] is False
    assert res["detected_uids"] == ["55667788"]
    assert res["totals"]["new"] == 1
    assert res["totals"]["duplicates"] == 2
    rows = scope.load_records("positions_history")
    assert len(rows) == 3
    eth_row = next(r for r in rows if r["symbol"] == "ETH_USDT")
    assert eth_row["positionType"] == 1
    assert eth_row["openType"] == 2


def test_gate_csv_futures_positions_chinese_unit_and_dedup(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.upsert_records(
        "futures_closes",
        [
            {
                "contract": "BTC_USDT",
                "side": "long",
                "first_open_time": 1796275256,
                "time": 1796275974,
                "accum_size": "2116",
                "max_size": "2116",
                "long_price": "58149.5",
                "short_price": "57684.0",
                "pnl": "-107.07",
            }
        ],
        key_fn=lambda r: f"{r['contract']}_{r['first_open_time']}_{r['time']}_{r['side']}",
        ts_fn=lambda r: float(r["time"]),
    )
    gate_csv = (
        "合约,保证金模式,杠杆倍数,方向,状态,开仓时间,开仓均价,平仓均价,累计平均量,最大持仓量,已实现收益,已实现收益率,全部平仓时间\n"
        "BTC/USDT,全仓,200\t,多,全部平仓,2026-12-03 13:20:56,58149.5\t,57684.0\t,2116 张,2116 张,-107.07USDT,-151.34%,2026-12-03 13:32:54\n"
        "ETH/USDT,全仓,200\t,空,全部平仓,2026-11-27 23:11:31,1650.00\t,1670.17\t,1490.9 张,-1490.9 张,-318.08USDT,-224.72%,2026-11-27 23:36:16\n"
    ).encode("utf-8-sig")
    res = commit_venue_import(store, "gate", [("Futures_Position_2026-12-16 12_28_43.csv", gate_csv)], tz_offset_hours=8)
    assert res["totals"]["parsed"] == 2
    assert res["totals"]["new"] == 1
    assert res["totals"]["duplicates"] == 1
    rows = scope.load_records("futures_closes")
    eth = next(r for r in rows if r["contract"] == "ETH_USDT")
    assert eth["accum_size"] == "1490.9"
    assert eth["pnl"] == "-318.08"


@pytest.mark.parametrize(
    ("venue_id", "filename", "csv_text", "expected_cat"),
    [
        (
            "okx",
            "okx_fills_en.csv",
            "Instrument,Order ID,Trade ID,Time(UTC+0),Side,Filled Price,Filled Amount,Fee,Fee Currency,Realized PnL\n"
            "BTC-USDT-SWAP,5001,9001,2026-09-01 10:00:00,buy,60000,0.5,-15,USDT,0\n",
            "fills",
        ),
        (
            "okx",
            "okx_fills_zh.csv",
            "交易品种,订单ID,成交ID,成交时间,方向,成交价格,成交数量,手续费,手续费币种,收益\n"
            "ETH-USDT-SWAP,5002,9002,2026-09-01 11:00:00,卖出,3000,2,-3,USDT,50\n",
            "fills",
        ),
        (
            "bybit",
            "Bybit_Closed_PnL.csv",
            "Contracts,Closing Direction,Qty,Entry Price,Exit Price,Closed P&L,Exit Type,Trade Time(UTC+0)\n"
            "BTCUSDT,Sell,0.2,60000,62000,395.5,Trade,2026-09-02 12:00:00\n",
            "positions",
        ),
        (
            "kucoin",
            "kucoin_futures_trades.csv",
            "Trade ID,Order ID,Symbol,Side,Deal Price,Filled Size,Funds,Fee,Fee Currency,Realized PNL,Trade Time(UTC+8)\n"
            "kc1,kco1,XBTUSDTM,Buy,61000,10,6100,3.05,USDT,0,2026-09-03 08:00:00\n",
            "fills",
        ),
        (
            "bingx",
            "bingx_positions.csv",
            "Position ID,Symbol,Side,Average Open Price,Average Close Price,Closed Volume,Realized PnL,Transaction Fee,Creation Time,Close Time\n"
            "bx1,ETH-USDT,Open Long,3000,3100,5,495,-5,2026-09-04 08:00:00,2026-09-04 09:00:00\n",
            "positions",
        ),
        (
            "htx",
            "htx_futures_fills.csv",
            "Order ID,Contract Code,Direction,Offset,Trade Price,Trade Volume,Realized Profit and Loss,Fee,Created Time\n"
            "htx1,BTC-USDT,sell,close,63000,2,120,-2.5,2026-09-05 14:00:00\n",
            "fills",
        ),
        (
            "hyperliquid",
            "hyperliquid_trade_history.csv",
            "time,coin,dir,px,sz,ntl,fee,closedPnl\n"
            "2026-09-06 15:00:00,HYPE,Close Long,25.5,100,2550,0.89,142.3\n",
            "fills",
        ),
    ],
)
def test_public_exchange_csv_formats_parse_and_dedup(
    tmp_path: Path,
    venue_id: str,
    filename: str,
    csv_text: str,
    expected_cat: str,
) -> None:
    store = LedgerStore(tmp_path)
    files = [(filename, csv_text.encode("utf-8-sig"))]
    res1 = commit_venue_import(store, venue_id, files, tz_offset_hours=8)
    assert res1["totals"]["new"] == 1
    assert res1["files"][0]["category"] == expected_cat
    # Re-importing the exact same file is 100% deduplicated
    res2 = preview_venue_import(store, venue_id, files, tz_offset_hours=8)
    assert res2["totals"]["new"] == 0
    assert res2["totals"]["duplicates"] == 1
