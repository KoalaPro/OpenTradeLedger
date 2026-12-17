"""Universal read-only-safe historical file importer for all 11 OpenTradeLedger exchanges.

Supports CSV, TSV, XLSX, and nested ZIP archives (including Bitget's full multi-file
export bundle), automatic UID ownership verification, two-layer deduplication
(exact ID + semantic fingerprint with API-records-first priority), preview before
commit, and one-click per-batch rollback without touching API-synced data.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from opentradeledger.core.account_partition import parse_adapter_id
from opentradeledger.core.import_columns import ExtractedTable as ExtractedTable
from opentradeledger.core.import_columns import (
    _classify_table,
    _fingerprint_symbol,
    _fmt_bj_ms,
    _normalize_side_and_action,
)
from opentradeledger.core.import_records import _VENUE_TARGET_BUCKETS, ParsedRecord, _build_venue_record
from opentradeledger.core.import_tables import MAX_ARCHIVE_DEPTH as MAX_ARCHIVE_DEPTH
from opentradeledger.core.import_tables import MAX_EXTRACTED_BYTES as MAX_EXTRACTED_BYTES
from opentradeledger.core.import_tables import MAX_EXTRACTED_FILES as MAX_EXTRACTED_FILES
from opentradeledger.core.import_tables import extract_tabular_files
from opentradeledger.core.store import LedgerStore

IMPORT_BATCHES_KV_KEY = "file_import_batches_v1"
STREAM_VENUES = frozenset({"bitget", "binance", "gate", "mexc", "easicoin"})
SNAPSHOT_VENUES = frozenset({"okx", "bybit", "hyperliquid", "kucoin", "bingx", "htx"})


@dataclass
class FilePreviewSummary:
    filename: str
    status: str  # parsed | skipped | error
    category: str = ""
    category_zh: str = ""
    total_rows: int = 0
    parsed_rows: int = 0
    new_rows: int = 0
    duplicate_rows: int = 0
    skipped_rows: int = 0
    reason: str = ""
    detected_uid: str = ""
    min_time_bj: str = ""
    max_time_bj: str = ""


_CATEGORY_ZH = {
    "positions": "合约历史仓位",
    "fills": "合约逐笔成交",
    "orders": "合约历史委托",
    "bills": "资金与账单流水",
    "transfers": "外部充提记录",
}


def _extract_existing_index(
    store: LedgerStore,
    account_id: str,
    adapter_id: str,
) -> tuple[dict[str, set[str]], set[tuple[Any, ...]]]:
    """Build exact-ID index and semantic-fingerprint index of existing records (API + prior imports)."""
    existing_ids: dict[str, set[str]] = {}
    fingerprints: set[tuple[Any, ...]] = set()

    if adapter_id in STREAM_VENUES:
        buckets = set(_VENUE_TARGET_BUCKETS[adapter_id].values())
        with store._connect() as conn:
            for stream in buckets:
                rows = conn.execute(
                    "SELECT record_id, payload_json FROM otl_venue_records WHERE venue_id = ? AND stream = ?",
                    (account_id, stream),
                ).fetchall()
                id_set: set[str] = set()
                for r in rows:
                    id_set.add(str(r["record_id"]))
                    try:
                        payload = json.loads(r["payload_json"])
                    except Exception:
                        continue
                    _index_payload_fingerprints(stream, payload, fingerprints, id_set)
                existing_ids[stream] = id_set
        return existing_ids, fingerprints

    # Snapshot venues
    snap = store.venue_scope(account_id).get_kv("snapshot") or {}
    if isinstance(snap, dict):
        specs = store._default_snapshot_merge_specs(account_id)
        for field_name, rows in snap.items():
            if not isinstance(rows, list):
                continue
            id_set = existing_ids.setdefault(field_name, set())
            kfn = specs.get(field_name)
            for item in rows:
                if not isinstance(item, dict):
                    continue
                if kfn:
                    try:
                        id_set.add(str(kfn(item)))
                    except Exception:
                        pass
                for key_cand in ("id", "positionId", "posId", "execId", "tradeId", "orderId", "ordId", "closeId", "txId", "txID"):
                    if item.get(key_cand):
                        id_set.add(str(item[key_cand]))
                _index_payload_fingerprints(field_name, item, fingerprints, id_set)
    return existing_ids, fingerprints


def _index_payload_fingerprints(
    bucket: str,
    p: Mapping[str, Any],
    fingerprints: set[tuple[Any, ...]],
    id_set: set[str],
) -> None:
    """Register fuzzy/semantic fingerprints so CSV/XLSX rows matching existing API rows are skipped."""
    is_fill_bucket = bucket in ("fills", "futures_trades", "executions", "deals", "match_results")
    id_keys = (
        ("execId", "tradeId", "id")
        if is_fill_bucket
        else ("positionId", "posId", "execId", "tradeId", "orderId", "ordId", "billId", "cf_key", "id", "txId", "txID")
    )
    for id_k in id_keys:
        v = p.get(id_k)
        if v:
            id_set.add(str(v))
    sym = _fingerprint_symbol(str(p.get("symbol") or p.get("contract") or p.get("instId") or ""))

    if bucket in ("positions_history", "futures_closes", "closed_pnl", "history_positions", "closed_positions"):
        raw_side = p.get("posSide") or p.get("holdSide") or p.get("side")
        if raw_side is not None and str(raw_side).strip():
            pos_side, _, _ = _normalize_side_and_action(str(raw_side))
        elif p.get("positionType") is not None:
            try:
                pos_side = "short" if int(float(p["positionType"])) == 2 else "long"
            except (TypeError, ValueError):
                pos_side = "long"
        else:
            pos_side = "long"
        ts_raw = p.get("updatedTime") or p.get("uTime") or p.get("utime") or p.get("closeTime") or p.get("time") or p.get("updateTime") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        qty_raw = p.get("closeTotalPos") or p.get("openTotalPos") or p.get("closedSize") or p.get("closed_size") or p.get("accum_size") or p.get("max_size") or p.get("closeVol") or p.get("size") or 0
        try:
            qty = round(abs(float(qty_raw)), 6)
        except (TypeError, ValueError):
            qty = 0.0
        if sym and t_sec > 0:
            # Allow +/- 3 seconds skew between API ms timestamp and CSV second timestamp
            for dt in (-3, -2, -1, 0, 1, 2, 3):
                fingerprints.add(("pos", sym, pos_side, t_sec + dt, qty))
        return

    if is_fill_bucket:
        ord_id = str(p.get("orderId") or p.get("ordId") or p.get("order_id") or "")
        side_raw = str(p.get("side") or "buy").lower()
        ord_side = "sell" if "sell" in side_raw else "buy"
        ts_raw = p.get("createdTime") or p.get("execTime") or p.get("cTime") or p.get("ts") or p.get("time") or p.get("create_time") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        qty_raw = p.get("execQty") or p.get("baseVolume") or p.get("fillSz") or p.get("qty") or p.get("size") or 0
        px_raw = p.get("execPrice") or p.get("fillPx") or p.get("price") or 0
        try:
            qty = round(abs(float(qty_raw)), 6)
            px = round(abs(float(px_raw)), 6)
        except (TypeError, ValueError):
            qty, px = 0.0, 0.0
        if sym and t_sec > 0 and qty > 0:
            for dt in (-2, -1, 0, 1, 2):
                fingerprints.add(("fill", ord_id or sym, sym, ord_side, t_sec + dt, qty, px))
        return

    if bucket in ("orders", "futures_orders"):
        oid = str(p.get("orderId") or p.get("ordId") or p.get("id") or "")
        if oid:
            fingerprints.add(("order", oid))
        return

    # Binance cashflows & income
    if bucket == "cashflows" or p.get("cf_type"):
        cf_type = str(p.get("cf_type") or "").upper()
        asset = str(p.get("asset") or p.get("coin") or "USDT").upper()
        ts_raw = p.get("time_ms") or p.get("ts") or p.get("time") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        try:
            amt = round(abs(float(p.get("amount") or 0)), 6)
        except (TypeError, ValueError):
            amt = 0.0
        if cf_type and t_sec > 0:
            t_min = t_sec // 60
            for dm in (-2, -1, 0, 1, 2):
                fingerprints.add(("bn_cf", cf_type, asset, t_min + dm, amt))
        return

    if bucket == "income" or p.get("incomeType"):
        inc_type = str(p.get("incomeType") or "").upper()
        asset = str(p.get("asset") or "USDT").upper()
        ts_raw = p.get("time") or p.get("ts") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        try:
            amt = round(float(p.get("income") or p.get("amount") or 0), 6)
        except (TypeError, ValueError):
            amt = 0.0
        if inc_type and t_sec > 0:
            for dt in (-2, -1, 0, 1, 2):
                fingerprints.add(("bn_inc", inc_type, asset, t_sec + dt, amt))
        return

    # Transfers & bills
    src = str(p.get("_source") or "")
    coin = str(p.get("coin") or p.get("currency") or p.get("ccy") or p.get("asset") or "USDT").upper()
    ts_raw = p.get("createdTime") or p.get("ts") or p.get("cTime") or p.get("time") or p.get("time_ms") or p.get("createTime") or p.get("successAt") or 0
    try:
        t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
    except (TypeError, ValueError):
        t_sec = 0
    amt_raw = p.get("size") or p.get("amount") or p.get("amt") or p.get("change") or 0
    try:
        amt = round(float(amt_raw), 6)
    except (TypeError, ValueError):
        amt = 0.0
    if src in ("v3_deposit", "v3_withdraw") or bucket in ("deposits", "withdrawals"):
        direction = "deposit" if (src == "v3_deposit" or bucket == "deposits") else "withdraw"
        t_min = t_sec // 60
        for dm in (-1, 0, 1):
            fingerprints.add(("transfer", direction, coin, t_min + dm, abs(amt)))
    elif t_sec > 0:
        b_type = str(p.get("type") or p.get("businessType") or "").lower()
        for dt in (-1, 0, 1):
            fingerprints.add(("bill", coin, t_sec + dt, amt, b_type))


def _resolve_account_uid(store: LedgerStore, account_id: str) -> str:
    scope = store.venue_scope(account_id)
    uid = str(scope.get_kv("account_uid") or "").strip()
    if uid:
        return uid
    lb = scope.get_kv("live_bundle")
    if isinstance(lb, dict):
        uid = str(lb.get("uid") or "").strip()
        if uid:
            return uid
    snap = scope.get_kv("snapshot")
    if isinstance(snap, dict):
        uid = str(snap.get("uid") or "").strip()
    return uid


def _analyze_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
    batch_id: str = "",
) -> dict[str, Any]:
    adapter_id = parse_adapter_id(account_id)
    if adapter_id not in _VENUE_TARGET_BUCKETS:
        raise ValueError(f"Unsupported exchange adapter: {adapter_id}")

    tables = extract_tabular_files(files)
    account_uid = _resolve_account_uid(store, account_id)
    detected_uids = sorted({t.detected_uid for t in tables if t.detected_uid})
    uid_mismatch = bool(account_uid and detected_uids and any(u != account_uid for u in detected_uids))

    existing_ids, existing_fps = _extract_existing_index(store, account_id, adapter_id)
    seen_batch_ids: dict[str, set[str]] = {}

    file_summaries: list[FilePreviewSummary] = []
    new_records: list[ParsedRecord] = []
    totals = {"files": len(tables), "parsed": 0, "new": 0, "duplicates": 0, "skipped_files": 0}
    category_counts: dict[str, dict[str, int]] = {}

    for table in tables:
        cat, skip_reason = _classify_table(table)
        if cat == "skipped":
            totals["skipped_files"] += 1
            file_summaries.append(
                FilePreviewSummary(
                    filename=table.source_name,
                    status="skipped",
                    total_rows=table.raw_row_count,
                    reason=skip_reason,
                    detected_uid=table.detected_uid,
                )
            )
            continue

        f_parsed = 0
        f_new = 0
        f_dup = 0
        f_skipped = 0
        min_ms = 0
        max_ms = 0

        for idx, row in enumerate(table.rows):
            rec = _build_venue_record(
                adapter_id,
                cat,
                row,
                tz_offset_hours=tz_offset_hours,
                batch_id=batch_id,
                source_file=table.source_name,
                row_idx=idx,
            )
            if rec is None:
                f_skipped += 1
                continue
            f_parsed += 1
            ms_val = int(rec.sort_ts * 1000) if rec.sort_ts < 1e11 else int(rec.sort_ts)
            if ms_val > 0:
                min_ms = ms_val if min_ms == 0 else min(min_ms, ms_val)
                max_ms = max(max_ms, ms_val)

            bucket_existing = existing_ids.get(rec.target_bucket, set())
            bucket_seen = seen_batch_ids.setdefault(rec.target_bucket, set())
            if rec.category == "fills":
                raw_inner_id = str(
                    rec.payload.get("execId")
                    or rec.payload.get("tradeId")
                    or rec.payload.get("id")
                    or ""
                )
            elif rec.category == "orders":
                raw_inner_id = str(rec.payload.get("orderId") or rec.payload.get("ordId") or "")
            elif rec.category == "positions":
                raw_inner_id = str(rec.payload.get("positionId") or rec.payload.get("posId") or "")
            else:
                raw_inner_id = str(
                    rec.payload.get("cf_key")
                    or rec.payload.get("txId")
                    or rec.payload.get("billId")
                    or ""
                )

            is_dup = (
                rec.record_id in bucket_existing
                or rec.record_id in bucket_seen
                or (bool(raw_inner_id) and raw_inner_id in bucket_existing)
                or (rec.fingerprint is not None and rec.fingerprint in existing_fps)
            )
            if is_dup:
                f_dup += 1
                continue

            f_new += 1
            bucket_seen.add(rec.record_id)
            new_records.append(rec)

        totals["parsed"] += f_parsed
        totals["new"] += f_new
        totals["duplicates"] += f_dup
        # Note: mixed files (e.g. Binance 交易流水) may emit both bills and transfers
        cat_stat = category_counts.setdefault(cat, {"label_zh": _CATEGORY_ZH.get(cat, cat), "new": 0, "duplicates": 0})
        cat_stat["new"] += f_new
        cat_stat["duplicates"] += f_dup

        file_summaries.append(
            FilePreviewSummary(
                filename=table.source_name,
                status="parsed",
                category=cat,
                category_zh=_CATEGORY_ZH.get(cat, cat),
                total_rows=table.raw_row_count,
                parsed_rows=f_parsed,
                new_rows=f_new,
                duplicate_rows=f_dup,
                skipped_rows=f_skipped,
                detected_uid=table.detected_uid,
                min_time_bj=_fmt_bj_ms(min_ms),
                max_time_bj=_fmt_bj_ms(max_ms),
            )
        )

    return {
        "account_id": account_id,
        "adapter_id": adapter_id,
        "account_uid": account_uid,
        "detected_uids": detected_uids,
        "uid_mismatch": uid_mismatch,
        "uid_error": (
            f"检测到导出文件 UID（{', '.join(detected_uids)}）与当前账号 UID（{account_uid}）不一致，已拦截导入以防串账。"
            if uid_mismatch
            else ""
        ),
        "tz_offset_hours": tz_offset_hours,
        "totals": totals,
        "categories": category_counts,
        "files": [vars(s) for s in file_summaries],
        "_new_records": new_records,
    }


def preview_venue_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
) -> dict[str, Any]:
    res = _analyze_import(store, account_id, files, tz_offset_hours=tz_offset_hours)
    res.pop("_new_records", None)
    return res


def commit_venue_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
) -> dict[str, Any]:
    batch_id = f"imp_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    res = _analyze_import(store, account_id, files, tz_offset_hours=tz_offset_hours, batch_id=batch_id)
    if res["uid_mismatch"]:
        raise ValueError(res["uid_error"])

    new_records: list[ParsedRecord] = res.pop("_new_records")
    adapter_id = res["adapter_id"]
    written_by_bucket: dict[str, list[str]] = {}

    if new_records:
        if adapter_id in STREAM_VENUES:
            scope = store.venue_scope(account_id)
            grouped: dict[str, list[ParsedRecord]] = {}
            for rec in new_records:
                grouped.setdefault(rec.target_bucket, []).append(rec)
            for stream, recs in grouped.items():
                scope.upsert_records(
                    stream,
                    [r.payload for r in recs],
                    key_fn=lambda _payload, idx, _recs=recs: _recs[idx].record_id,
                    ts_fn=lambda _payload, _map={id(r.payload): r.sort_ts for r in recs}: _map.get(id(_payload), 0.0),
                    keep_existing=True,
                )
                written_by_bucket[stream] = [r.record_id for r in recs]
        else:
            # Snapshot venues: append deduplicated records to snapshot arrays without overwriting API data
            scope = store.venue_scope(account_id)
            snap = scope.get_kv("snapshot")
            snap_dict = dict(snap) if isinstance(snap, dict) else {"_imported_only": True}
            for rec in new_records:
                arr = list(snap_dict.get(rec.target_bucket) or [])
                arr.append(rec.payload)
                snap_dict[rec.target_bucket] = arr
                written_by_bucket.setdefault(rec.target_bucket, []).append(rec.record_id)
            store.upsert_plugin_snapshot(account_id, snap_dict, merge_history=False)

        batch_meta = {
            "batch_id": batch_id,
            "created_at_sec": int(time.time()),
            "created_at_bj": _fmt_bj_ms(int(time.time() * 1000)),
            "tz_offset_hours": tz_offset_hours,
            "file_count": res["totals"]["files"],
            "new_count": len(new_records),
            "duplicate_count": res["totals"]["duplicates"],
            "categories": res["categories"],
            "source_files": sorted({r.source_file for r in new_records})[:20],
            "written_by_bucket": written_by_bucket,
        }
        scope = store.venue_scope(account_id)
        batches = list(scope.get_kv(IMPORT_BATCHES_KV_KEY, []) or [])
        batches.insert(0, batch_meta)
        scope.set_kv(IMPORT_BATCHES_KV_KEY, batches[:50])

    res["batch_id"] = batch_id if new_records else ""
    res["committed"] = True
    return res


def list_import_batches(store: LedgerStore, account_id: str) -> list[dict[str, Any]]:
    batches = store.venue_scope(account_id).get_kv(IMPORT_BATCHES_KV_KEY, []) or []
    out: list[dict[str, Any]] = []
    for b in batches:
        if not isinstance(b, dict):
            continue
        out.append(
            {
                "batch_id": b.get("batch_id", ""),
                "created_at_sec": b.get("created_at_sec", 0),
                "created_at_bj": b.get("created_at_bj", ""),
                "file_count": b.get("file_count", 0),
                "new_count": b.get("new_count", 0),
                "duplicate_count": b.get("duplicate_count", 0),
                "categories": b.get("categories") or {},
                "source_files": b.get("source_files") or [],
            }
        )
    return out


def rollback_import_batch(store: LedgerStore, account_id: str, batch_id: str) -> dict[str, Any]:
    adapter_id = parse_adapter_id(account_id)
    scope = store.venue_scope(account_id)
    batches = list(scope.get_kv(IMPORT_BATCHES_KV_KEY, []) or [])
    target = next((b for b in batches if isinstance(b, dict) and b.get("batch_id") == batch_id), None)
    if target is None:
        raise KeyError(f"Import batch not found: {batch_id}")

    deleted_total = 0
    written_by_bucket: Mapping[str, list[str]] = target.get("written_by_bucket") or {}
    if adapter_id in STREAM_VENUES:
        for stream, rec_ids in written_by_bucket.items():
            deleted_total += scope.delete_records(stream, rec_ids)
    else:
        snap = scope.get_kv("snapshot")
        if isinstance(snap, dict):
            snap_dict = dict(snap)
            for field_name in written_by_bucket:
                old_arr = snap_dict.get(field_name)
                if isinstance(old_arr, list):
                    kept = [x for x in old_arr if not (isinstance(x, dict) and x.get("_import_batch_id") == batch_id)]
                    deleted_total += len(old_arr) - len(kept)
                    snap_dict[field_name] = kept
            store.upsert_plugin_snapshot(account_id, snap_dict, merge_history=False)

    remaining = [b for b in batches if not (isinstance(b, dict) and b.get("batch_id") == batch_id)]
    scope.set_kv(IMPORT_BATCHES_KV_KEY, remaining)
    return {"batch_id": batch_id, "deleted_count": deleted_total, "remaining_batches": len(remaining)}
