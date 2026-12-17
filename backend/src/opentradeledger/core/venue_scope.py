from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.core.account_partition import is_secondary_account_id

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


_LEGACY_KV_TO_VENUE: tuple[tuple[str, str, str], ...] = (
    ("live_bundle", "gate", "live_bundle"),
    ("contract_specs", "gate", "contract_specs"),
    ("backfill_completed", "gate", "backfill_completed"),
    ("spot_window_backfill_v2", "gate", "spot_window_backfill_v2"),
    ("gate_decimal_trades_v2", "gate", "gate_decimal_trades_v2"),
    ("easicoin_live_bundle", "easicoin", "live_bundle"),
    ("easicoin_backfill_v1", "easicoin", "backfill_completed"),
    ("binance_live_bundle", "binance", "live_bundle"),
    ("binance_commission_rates", "binance", "commission_rates"),
    ("binance_cashflow_sync_sec", "binance", "cashflow_sync_sec"),
    ("binance_copy_cf_v1", "binance", "copy_cf_v1"),
    ("binance_bnb_prices", "binance", "bnb_prices"),
    ("binance_backfill_v2", "binance", "backfill_completed"),
    ("bitget_live_bundle", "bitget", "live_bundle"),
    ("bitget_fee_rates", "bitget", "fee_rates"),
    ("bitget_backfill_v3", "bitget", "backfill_completed"),
    ("mexc_live_bundle", "mexc", "live_bundle"),
    ("mexc_cashflow_sync_sec", "mexc", "cashflow_sync_sec"),
    ("mexc_contract_specs", "mexc", "contract_specs"),
    ("mexc_backfill_v1", "mexc", "backfill_completed"),
)
_VENUE_KV_FALLBACK: dict[tuple[str, str], str] = {
    (vid, vkey): lkey for lkey, vid, vkey in _LEGACY_KV_TO_VENUE
}
# (legacy_table, id_col, ts_col, venue_id, stream_name)
_LEGACY_TABLE_TO_VENUE_STREAM: tuple[tuple[str, str, str, str, str], ...] = (
    ("futures_closes", "close_key", "close_time", "gate", "futures_closes"),
    ("futures_trades", "trade_key", "create_time", "gate", "futures_trades"),
    ("futures_orders", "order_id", "create_time", "gate", "futures_orders"),
    ("partner_rebates", "rebate_uid", "commission_time", "gate", "partner_rebates"),
    ("spot_account_book", "entry_id", "entry_time", "gate", "spot_account_book"),
    ("stock_orders", "order_id", "create_time", "gate", "stock_orders"),
    ("stock_deals", "deal_key", "rowid", "gate", "stock_deals"),
    ("stock_transactions", "ref_key", "tx_time", "gate", "stock_transactions"),
    ("easicoin_closed_pnl", "close_key", "close_time", "easicoin", "closed_pnl"),
    ("easicoin_fills", "exec_id", "exec_time", "easicoin", "fills"),
    ("easicoin_orders", "order_id", "created_time", "easicoin", "orders"),
    ("easicoin_transfers", "tx_key", "tx_time", "easicoin", "transfers"),
    ("binance_income", "inc_key", "inc_time", "binance", "income"),
    ("binance_fills", "fill_key", "fill_time", "binance", "fills"),
    ("binance_orders", "ord_key", "ord_time", "binance", "orders"),
    ("binance_cashflows", "cf_key", "cf_time", "binance", "cashflows"),
    ("bitget_positions_history", "pos_key", "close_time", "bitget", "positions_history"),
    ("bitget_fills", "fill_key", "fill_time", "bitget", "fills"),
    ("bitget_orders", "ord_key", "ord_time", "bitget", "orders"),
    ("bitget_bills", "bill_key", "bill_time", "bitget", "bills"),
    ("mexc_positions_history", "pos_key", "close_time", "mexc", "positions_history"),
    ("mexc_deals", "deal_key", "deal_time", "mexc", "deals"),
    ("mexc_orders", "ord_key", "ord_time", "mexc", "orders"),
    ("mexc_funding", "fund_key", "settle_time", "mexc", "funding"),
    ("mexc_transfers", "tx_key", "tx_time", "mexc", "transfers"),
)


class VenueDataScope:
    """Isolated per-venue SQLite read/write partition (`venue_id`-scoped)."""

    def __init__(self, store: "LedgerStore", venue_id: str) -> None:
        self._store = store
        self.venue_id = venue_id.strip().lower()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._store.read_connection() as conn:
            row = conn.execute(
                "SELECT value_json FROM otl_venue_kv WHERE venue_id = ? AND key = ?",
                (self.venue_id, key),
            ).fetchone()
        if row is not None:
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default
        if key == "snapshot":
            snap = self._store.load_plugin_snapshots(self.venue_id).get(self.venue_id)
            return snap if snap is not None else default
        if is_secondary_account_id(self.venue_id):
            return default
        legacy_key = _VENUE_KV_FALLBACK.get((self.venue_id, key))
        if legacy_key:
            return self._store.legacy.get_meta(legacy_key, default)
        return default

    def set_kv(self, key: str, value: Any) -> None:
        now = int(time.time())
        raw = json.dumps(value, ensure_ascii=False)
        with self._store._connect() as conn:
            conn.execute(
                """
                INSERT INTO otl_venue_kv (venue_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(venue_id, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (self.venue_id, key, raw, now),
            )

    @contextmanager
    def edit_kv_dict(self, key: str) -> Iterator[dict[str, Any]]:
        """Atomically edit one partition's JSON object. Never hold this across a network call."""
        with self._store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value_json FROM otl_venue_kv WHERE venue_id = ? AND key = ?", (self.venue_id, key)
            ).fetchone()
            original = row["value_json"] if row else "{}"
            value = json.loads(original)
            yield value
            raw = json.dumps(value, ensure_ascii=False)
            if raw != original:
                conn.execute(
                    "INSERT OR REPLACE INTO otl_venue_kv (venue_id, key, value_json, updated_at) VALUES (?, ?, ?, ?)",
                    (self.venue_id, key, raw, int(time.time())),
                )

    def bind_account_uid(self, uid: str) -> bool:
        """Claim an unbound partition without overwriting a concurrent first binding."""
        raw = json.dumps(uid, ensure_ascii=False)
        with self._store._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO otl_venue_kv (venue_id, key, value_json, updated_at) "
                "VALUES (?, 'account_uid', ?, ?)", (self.venue_id, raw, int(time.time())),
            )
            row = conn.execute(
                "SELECT value_json FROM otl_venue_kv WHERE venue_id = ? AND key = 'account_uid'", (self.venue_id,),
            ).fetchone()
            return json.loads(row["value_json"]) == uid

    def upsert_records(
        self,
        stream: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        key_fn: Callable[[Mapping[str, Any], int], str] | Callable[[Mapping[str, Any]], str],
        ts_fn: Callable[[Mapping[str, Any]], float],
        keep_existing: bool = False,
    ) -> int:
        if not rows:
            return 0
        batch: list[tuple[str, str, str, float, str]] = []
        for idx, r in enumerate(rows):
            try:
                rec_id = str(key_fn(r, idx)).strip()  # type: ignore[call-arg]
            except TypeError:
                rec_id = str(key_fn(r)).strip()  # type: ignore[call-arg]
            if not rec_id:
                continue
            sort_ts = float(ts_fn(r) or 0.0)
            batch.append((self.venue_id, stream, rec_id, sort_ts, json.dumps(dict(r), ensure_ascii=False)))
        if not batch:
            return 0
        conflict = "DO NOTHING" if keep_existing else (
            "DO UPDATE SET sort_ts = excluded.sort_ts, payload_json = excluded.payload_json "
            "WHERE otl_venue_records.sort_ts IS NOT excluded.sort_ts "
            "OR otl_venue_records.payload_json IS NOT excluded.payload_json"
        )
        with self._store._connect() as conn:
            conn.executemany(
                f"""
                INSERT INTO otl_venue_records (venue_id, stream, record_id, sort_ts, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(venue_id, stream, record_id) {conflict}
                """,
                batch,
            )
        return len(batch)

    def delete_records(self, stream: str, record_ids: Sequence[str]) -> int:
        ids = [str(rid).strip() for rid in record_ids if str(rid).strip()]
        if not ids:
            return 0
        deleted = 0
        with self._store._connect() as conn:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM otl_venue_records WHERE venue_id = ? AND stream = ? AND record_id IN ({placeholders})",
                    (self.venue_id, stream, *chunk),
                )
                deleted += max(0, int(cur.rowcount or 0))
        return deleted

    def count_records(self, stream: str) -> int:
        with self._store.read_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM otl_venue_records WHERE venue_id = ? AND stream = ?",
                (self.venue_id, stream),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if cnt > 0:
            return cnt
        return len(self._load_legacy_stream_fallback(stream))

    def load_records(self, stream: str, *, desc: bool = False) -> list[dict[str, Any]]:
        order_sql = "DESC" if desc else "ASC"
        with self._store.read_connection() as conn:
            rows = conn.execute(
                f"SELECT payload_json FROM otl_venue_records WHERE venue_id = ? AND stream = ? ORDER BY sort_ts {order_sql}, record_id {order_sql}",
                (self.venue_id, stream),
            ).fetchall()
        if rows:
            return [json.loads(r["payload_json"]) for r in rows]
        return self._load_legacy_stream_fallback(stream)

    def _load_legacy_stream_fallback(self, stream: str) -> list[dict[str, Any]]:
        if is_secondary_account_id(self.venue_id):
            return []
        ls = self._store.legacy
        if self.venue_id == "gate":
            if stream == "futures_closes":
                return ls.load_futures_closes()
            if stream == "futures_trades":
                return ls.load_futures_trades()
            if stream == "futures_orders":
                return ls.load_futures_orders()
            if stream == "partner_rebates":
                return ls.load_partner_rebates()
            if stream == "spot_account_book":
                return ls.load_spot_account_book()
            if stream in ("stock_orders", "stock_deals", "stock_transactions"):
                so, sd, st = ls.load_stock_records()
                return so if stream == "stock_orders" else (sd if stream == "stock_deals" else st)
            if stream == "eod_snapshots":
                return [
                    s
                    for s in ls.load_equity_snapshots()
                    if abs(float(s.get("total_equity") or 0)) > 1e-9
                    or abs(float(s.get("quant_equity") or 0)) > 1e-9
                    or abs(float(s.get("stock_equity") or 0)) > 1e-9
                ]
        elif self.venue_id == "easicoin":
            if stream == "closed_pnl":
                return ls.load_easicoin_closed_pnl()
            if stream == "fills":
                return ls.load_easicoin_fills()
            if stream == "orders":
                return ls.load_easicoin_orders()
            if stream == "transfers":
                return ls.load_easicoin_transfers()
        elif self.venue_id == "binance":
            if stream == "income":
                return ls.load_binance_income()
            if stream == "fills":
                return ls.load_binance_fills()
            if stream == "orders":
                return ls.load_binance_orders()
            if stream == "cashflows":
                return ls.load_binance_cashflows()
        elif self.venue_id == "bitget":
            if stream == "positions_history":
                return ls.load_bitget_positions_history()
            if stream == "fills":
                return ls.load_bitget_fills()
            if stream == "orders":
                return ls.load_bitget_orders()
            if stream == "bills":
                return ls.load_bitget_bills()
        elif self.venue_id == "mexc":
            if stream == "positions_history":
                return ls.load_mexc_positions_history()
            if stream == "deals":
                return ls.load_mexc_deals()
            if stream == "orders":
                return ls.load_mexc_orders()
            if stream == "funding":
                return ls.load_mexc_funding()
            if stream == "transfers":
                return ls.load_mexc_transfers()
        return []
