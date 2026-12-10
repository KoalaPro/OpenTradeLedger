import io
import zipfile
from unittest.mock import AsyncMock

import pytest

from opentradeledger.adapters.binance.order_archive import parse_report, sync_order_archive
from opentradeledger.core.store import LedgerStore

HEADER = "Uid,Time(UTC),Order No,Symbol,Type,Side,Position Side,Price,Average Price,Amount,Executed Amount,Executed Quote Amount,Status,Update Time\n"
ROW = "41,2026-08-01 00:00:00,123,ETHUSDT,MARKET,SELL,SHORT,0,100.00001234,1,1,100.00001234,FILLED,2026-08-01 00:00:01\n"
NOW = 1796880000


def report(rows):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("orders.csv", (HEADER + rows).encode("utf-8-sig"))
    return data.getvalue()


def test_signed_archive_validates_every_uid_and_price():
    order, = parse_report(report(ROW), "41")
    assert order["time"] == 1785542400000 and order["avgPrice"] == "100.00001234"
    assert order["orderId"] == "123" and order["positionSide"] == "SHORT"
    with pytest.raises(ValueError):
        parse_report(report(ROW + ROW.replace("41,", "42,", 1)), "41")
    with pytest.raises(ValueError):
        parse_report(b"not a Binance CSV", "41")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,api", [("PAPI", "/papi/v1/um"), ("FAPI", "/fapi/v1")])
async def test_archive_resumes_enriches_only_missing_orders_and_finishes_once(tmp_path, mode, api):
    db = LedgerStore(tmp_path)
    scope = db.for_account("binance__a1b2c3d4", "binance").venue_scope("binance")
    scope.upsert_records("orders", [{"orderId": "123", "symbol": "ETHUSDT", "precision": "original"}],
                         key_fn=lambda r: "ETHUSDT_123", ts_fn=lambda r: 1)
    client = AsyncMock()
    client.raw_get.side_effect = [{"downloadId": "987"}, {"status": "processing"},
                                  {"status": "completed", "url": "https://example.invalid/test"}]
    client.download_order_report.return_value = report(ROW + ROW.replace(",123,", ",124,"))
    await sync_order_archive(scope, client, mode, "41", NOW)
    assert scope.count_records("orders") == 1
    scope = LedgerStore(tmp_path).for_account("binance__a1b2c3d4", "binance").venue_scope("binance")
    await sync_order_archive(scope, client, mode, "41", NOW + 300)
    await sync_order_archive(scope, client, mode, "41", NOW + 600)
    assert [a.args[0] for a in client.raw_get.await_args_list] == [api + "/order/asyn", api + "/order/asyn/id", api + "/order/asyn/id"]
    by_id = {str(r["orderId"]): r for r in scope.load_records("orders")}
    assert by_id["123"]["precision"] == "original"
    assert by_id["124"]["executedQty"] == "1"
    assert LedgerStore(tmp_path).venue_scope("binance").count_records("orders") == 0


@pytest.mark.asyncio
async def test_corrupt_archive_retries_same_job_and_cannot_partially_commit(tmp_path):
    scope = LedgerStore(tmp_path).venue_scope("binance")
    client = AsyncMock()
    client.raw_get.side_effect = [{"downloadId": "111"}, {"status": "completed", "url": "https://example.invalid/report"},
                                  {"status": "completed", "url": "https://example.invalid/report"}]
    client.download_order_report.side_effect = [report(ROW + ROW.replace("41,", "77,", 1)), report(ROW)]
    assert await sync_order_archive(scope, client, "PAPI", "41", NOW)
    assert scope.count_records("orders") == 0
    await sync_order_archive(scope, client, "PAPI", "41", NOW + 7200)
    assert scope.count_records("orders") == 1


def test_unfilled_order_can_have_no_average_price_in_yearly_export():
    cancelled = ROW.replace("100.00001234,1,1,100.00001234,FILLED", ",1,0,0,CANCELED")
    order, = parse_report(report(cancelled), "41")
    assert order["status"] == "CANCELED" and order["executedQty"] == "0" and "avgPrice" not in order
    with pytest.raises(ValueError):
        parse_report(report(ROW.replace("100.00001234,1,1", ",1,1")), "41")
