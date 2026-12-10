"""One account's asynchronous USD-M order export, resumed by normal ledger sync."""

import csv
import gzip
import io
import tarfile
import zipfile
import zlib
from decimal import Decimal

import httpx

from opentradeledger.adapters.binance.client import BinanceApiError, _parse_utc_str_ms

MAX_REPORT_BYTES = 64 * 1024 * 1024
DAY = 86400
_COLUMNS = {
    "Order No": "orderId", "Symbol": "symbol", "Type": "type", "Side": "side",
    "Position Side": "positionSide", "Price": "price", "Average Price": "avgPrice",
    "Amount": "origQty", "Executed Amount": "executedQty", "Executed Quote Amount": "cumQuote",
    "Status": "status", "Client Order Id": "clientOrderId", "Time In Force": "timeInForce",
    "Stop Price": "stopPrice",
}


def _csv_parts(data):
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("order report too large")
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            members = [m for m in z.infolist() if not m.is_dir() and m.filename.lower().endswith(".csv")]
            if not members or sum(m.file_size for m in members) > MAX_REPORT_BYTES:
                raise ValueError("invalid order report ZIP")
            for m in members:
                yield z.read(m)
        return
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            data = gz.read(MAX_REPORT_BYTES + 1)
        if len(data) > MAX_REPORT_BYTES:
            raise ValueError("order report too large")
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
    except tarfile.ReadError:
        yield data
        return
    with tar:
        found = False
        total = 0
        for member in tar:
            if member.isfile() and member.name.lower().endswith(".csv"):
                total += member.size
                if total > MAX_REPORT_BYTES:
                    raise ValueError("order report too large")
                found = True
                yield tar.extractfile(member).read()
        if not found:
            raise ValueError("missing order report CSV")


def parse_report(data: bytes, uid: str) -> list[dict]:
    orders = []
    required = {"Uid", "Time(UTC)", "Update Time", "Order No", "Symbol", "Type", "Side",
                "Position Side", "Price", "Average Price", "Amount", "Executed Amount", "Status"}
    for part in _csv_parts(data):
        reader = csv.DictReader(io.StringIO(part.decode("utf-8-sig")), strict=True)
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("unexpected Binance order columns")
        for row in reader:
            if row["Uid"] != uid or not (row["Order No"] or "").isdigit() or not row["Symbol"]:
                raise ValueError("incorrect account or order ID")
            order = {field: row[key] for key, field in _COLUMNS.items() if row.get(key)}
            for field in ("origQty", "executedQty", "price", "avgPrice"):
                if field == "avgPrice" and not row["Average Price"] and Decimal(order["executedQty"]) == 0:
                    continue
                if not order.get(field) or not Decimal(order[field]).is_finite():
                    raise ValueError("invalid order quantity or price")
            order["time"] = _parse_utc_str_ms(row["Time(UTC)"])
            order["updateTime"] = _parse_utc_str_ms(row["Update Time"])
            if not order["time"] or not order["updateTime"]:
                raise ValueError("invalid order time")
            orders.append(order)
    return orders


async def sync_order_archive(scope, client, mode: str, uid: str, now_s: int) -> list[str]:
    path = "/papi/v1/um/order/asyn" if mode == "PAPI" else "/fapi/v1/order/asyn"
    key = "um_order_archive_v1_" + mode
    state = scope.get_kv(key, {})
    if state.get("uid") != uid:
        state = {"uid": uid}
    if state.get("complete") or now_s < state.get("next_check", 0):
        return [state["warning"]] if state.get("warning") else []
    try:
        if not state.get("id"):
            # The report request consumes monthly quota even when its response is lost.
            state.update(next_check=now_s + 7 * DAY, requested=now_s)
            scope.set_kv(key, state)
            job = await client.raw_get(path, [("startTime", (now_s - 365 * DAY) * 1000),
                                              ("endTime", now_s * 1000)])
            if not isinstance(job, dict) or not str(job.get("downloadId") or "").isdigit():
                raise ValueError("missing order report ID")
            state["id"] = str(job["downloadId"])
            state["next_check"] = now_s
            scope.set_kv(key, state)
        result = await client.raw_get(path + "/id", [("downloadId", state["id"])])
        if not isinstance(result, dict):
            raise ValueError("invalid report status")
        status = str(result.get("status") or "").lower()
        if status == "processing" and now_s - state["requested"] < 7 * DAY:
            state["next_check"] = now_s + 30
        elif status == "completed" and result.get("url"):
            link = str(result["url"]).strip()
            if link.lower() != "no data":
                orders = parse_report(await client.download_order_report(link), uid)
                scope.upsert_records("orders", orders, key_fn=lambda r: f"{r['symbol']}_{r['orderId']}",
                                     ts_fn=lambda r: r["updateTime"], keep_existing=True)
            state = {"uid": uid, "complete": True}
        else:
            if status in {"expired", "failed"} or now_s - state["requested"] >= 7 * DAY:
                state.pop("id", None)
            raise ValueError("order export unavailable")
        state.pop("warning", None)
    except (httpx.HTTPError, BinanceApiError, ValueError, ArithmeticError, EOFError, KeyError,
            OSError, csv.Error, tarfile.TarError, zipfile.BadZipFile, zlib.error) as exc:
        if state.get("id") and now_s - state["requested"] >= 7 * DAY:
            state.pop("id", None)
        state["next_check"] = now_s + (600 if state.get("id") else 7 * DAY)
        # Signed report URLs may contain credentials. Keep exceptions out of status payloads.
        state["warning"] = f"Binance historical order export unavailable ({type(exc).__name__})"
    scope.set_kv(key, state)
    return [state["warning"]] if state.get("warning") else []
