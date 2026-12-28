"""Unified SQLite WAL store with strict per-venue partitioned archives (`otl_venue_kv` & `otl_venue_records`)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Mapping

from opentradeledger.config import UserPreferences
from opentradeledger.core.account_partition import AccountScopedStore, parse_adapter_id
from opentradeledger.core.legacy_store import GateManualStore
from opentradeledger.core.notifier import bark_destination, parse_bark_input
from opentradeledger.core.venue_scope import (
    _LEGACY_KV_TO_VENUE,
    _LEGACY_TABLE_TO_VENUE_STREAM,
    VenueDataScope,
)
from opentradeledger.security.vault import CredentialVault

PRIVATE_CLOSE_ALERTS_KEY = "bark_booked_closes"


def _chmod_private(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


class LedgerStore:
    """SQLite WAL store with per-venue isolated partitions (`VenueDataScope`) and auto-migration."""

    def __init__(self, data_dir: Path) -> None:
        self._reader: ContextVar[sqlite3.Connection | None] = ContextVar("ledger_reader", default=None)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        legacy_db = self.data_dir / "gate_manual.db"
        self.db_path = legacy_db if legacy_db.exists() else (self.data_dir / "opentradeledger.db")
        self._vault = CredentialVault(self.data_dir)
        self.legacy = GateManualStore(self.db_path)
        self._init_extra_tables()
        self._migrate_legacy_tables_to_partitions()
        self._harden_db_permissions()

    def venue_scope(self, venue_id: str) -> VenueDataScope:
        return VenueDataScope(self, venue_id)

    def for_account(self, account_id: str, adapter_id: str | None = None) -> AccountScopedStore:
        return AccountScopedStore(self, account_id, adapter_id)

    def partition_accounts_by_adapter(self) -> dict[str, list[str]]:
        # Read each index once, even when a dashboard includes all adapters.
        grouped: dict[str, set[str]] = {}
        with self.read_connection() as conn:
            for tbl in ("otl_venue_kv", "otl_venue_records", "otl_plugin_snapshots"):
                for row in conn.execute(f"SELECT DISTINCT venue_id FROM {tbl}"):
                    vid = str(row["venue_id"] or "").strip().lower()
                    base = parse_adapter_id(vid)
                    if base:
                        grouped.setdefault(base, set()).add(vid)
        return {base: sorted(ids) for base, ids in grouped.items()}

    def list_partition_account_ids(self, adapter_id: str) -> list[str]:
        return self.partition_accounts_by_adapter().get(parse_adapter_id(adapter_id), [])

    def _harden_db_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            _chmod_private(Path(f"{self.db_path}{suffix}"))

    def state_revision(self) -> tuple[Any, ...]:
        """Fast byte-header + stat fingerprint of SQLite main DB & WAL for zero-stale read caching."""
        db_sig: tuple[int, int, int, bytes] = (0, 0, 0, b"")
        wal_sig: tuple[int, int, int, bytes, bytes] = (0, 0, 0, b"", b"")
        try:
            st = self.db_path.stat()
            change_hdr = b""
            if st.st_size >= 40:
                with self.db_path.open("rb") as fh:
                    fh.seek(24)
                    change_hdr = fh.read(16)
            db_sig = (st.st_ino, st.st_size, st.st_mtime_ns, change_hdr)
        except OSError:
            pass
        wal_path = Path(f"{self.db_path}-wal")
        try:
            wst = wal_path.stat()
            head = b""
            tail = b""
            if wst.st_size >= 32:
                with wal_path.open("rb") as fh:
                    head = fh.read(32)
                    if wst.st_size >= 64:
                        fh.seek(max(32, wst.st_size - 32))
                        tail = fh.read(32)
            wal_sig = (wst.st_ino, wst.st_size, wst.st_mtime_ns, head, tail)
        except OSError:
            pass
        return (db_sig, wal_sig)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        self._harden_db_permissions()
        return conn

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Reuse a SELECT connection within one synchronous call, never across requests."""
        current = self._reader.get()
        if current is not None:
            yield current
            return
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA query_only=ON")
            token = self._reader.set(conn)
            try:
                yield conn
            finally:
                self._reader.reset(token)

    def _init_extra_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS otl_preferences (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload_json TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS otl_plugin_snapshots (
                    venue_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    synced_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS otl_ai_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    generated_at TEXT NOT NULL,
                    generated_ms INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    equity_snapshot_usd REAL NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_otl_review_mode_range
                    ON otl_ai_reviews(json_extract(payload_json, '$.ledger_mode'),
                                      json_extract(payload_json, '$.range_key'), id DESC)
                    WHERE json_valid(payload_json);
                CREATE TABLE IF NOT EXISTS otl_venue_kv (
                    venue_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (venue_id, key)
                );
                CREATE TABLE IF NOT EXISTS otl_venue_records (
                    venue_id TEXT NOT NULL,
                    stream TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    sort_ts REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (venue_id, stream, record_id)
                );
                CREATE INDEX IF NOT EXISTS idx_otl_venue_records_ts
                    ON otl_venue_records(venue_id, stream, sort_ts);
                """
            )
            # Remove retired destinations without decrypting or rewriting other preferences.
            conn.execute(
                """
                UPDATE otl_preferences
                SET payload_json = json_remove(payload_json, '$.notifications.webhook_url',
                    '$.notifications.telegram_bot_token', '$.notifications.telegram_chat_id')
                WHERE id = 1 AND json_valid(payload_json) AND (
                    json_type(payload_json, '$.notifications.webhook_url') IS NOT NULL OR
                    json_type(payload_json, '$.notifications.telegram_bot_token') IS NOT NULL OR
                    json_type(payload_json, '$.notifications.telegram_chat_id') IS NOT NULL
                )
                """
            )

    def _migrate_legacy_tables_to_partitions(self) -> None:
        """Idempotently migrate any pre-existing SQLite records into isolated `venue_id` partitions."""
        with self._connect() as conn:
            existing_tables = {
                r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "kv_meta" in existing_tables:
                for lkey, vid, vkey in _LEGACY_KV_TO_VENUE:
                    row = conn.execute(
                        "SELECT value_json, updated_at FROM kv_meta WHERE key = ?",
                        (lkey,),
                    ).fetchone()
                    if row is not None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO otl_venue_kv (venue_id, key, value_json, updated_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (vid, vkey, row["value_json"], int(row["updated_at"] or 0)),
                        )

            for tbl, id_col, ts_col, vid, stream in _LEGACY_TABLE_TO_VENUE_STREAM:
                if tbl not in existing_tables:
                    continue
                cnt_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
                if not cnt_row or int(cnt_row["cnt"]) == 0:
                    continue
                conn.execute(
                    f"""
                    INSERT OR IGNORE INTO otl_venue_records (venue_id, stream, record_id, sort_ts, payload_json)
                    SELECT ?, ?, CAST({id_col} AS TEXT), CAST({ts_col} AS REAL), payload_json
                    FROM {tbl}
                    """,
                    (vid, stream),
                )

            if "otl_plugin_snapshots" in existing_tables:
                snap_rows = conn.execute(
                    "SELECT venue_id, payload_json, synced_ms FROM otl_plugin_snapshots"
                ).fetchall()
                for srow in snap_rows:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO otl_venue_kv (venue_id, key, value_json, updated_at)
                        VALUES (?, 'snapshot', ?, ?)
                        """,
                        (str(srow["venue_id"]).lower(), srow["payload_json"], int(srow["synced_ms"]) // 1000),
                    )

    def get_preferences(self) -> UserPreferences:
        with self._connect() as conn:
            row = conn.execute("SELECT payload_json FROM otl_preferences WHERE id = 1").fetchone()
        if not row:
            return UserPreferences()
        try:
            raw = json.loads(row["payload_json"])
            if isinstance(raw, dict):
                if raw.get("ai_api_key"):
                    raw["ai_api_key"] = self._vault.decrypt_secret_str(str(raw["ai_api_key"]))
                notifs = raw.get("notifications")
                if isinstance(notifs, dict) and notifs.get("bark_push_key"):
                    notifs["bark_push_key"] = self._vault.decrypt_secret_str(str(notifs["bark_push_key"]))
            return UserPreferences.model_validate(raw)
        except Exception:
            return UserPreferences()

    def save_preferences(self, prefs: UserPreferences) -> UserPreferences:
        now_ms = int(time.time() * 1000)
        norm_srv, norm_key = parse_bark_input(
            prefs.notifications.bark_server_url,
            prefs.notifications.bark_push_key,
        )
        prefs.notifications.bark_server_url = norm_srv
        prefs.notifications.bark_push_key = norm_key

        disk_dict = prefs.model_dump()
        if disk_dict.get("ai_api_key"):
            disk_dict["ai_api_key"] = self._vault.encrypt_secret_str(str(disk_dict["ai_api_key"]))
        notifs = disk_dict.get("notifications")
        if notifs and notifs.get("bark_push_key"):
            notifs["bark_push_key"] = self._vault.encrypt_secret_str(str(notifs["bark_push_key"]))
        payload_str = json.dumps(disk_dict, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO otl_preferences (id, payload_json, updated_ms)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET payload_json = excluded.payload_json, updated_ms = excluded.updated_ms
                """,
                (payload_str, now_ms),
            )
            # Discard private alerts and their cursor as soon as the destination changes,
            # even when a device is cleared and rebound between two exchange syncs.
            conn.execute(
                "DELETE FROM otl_venue_kv WHERE key = ? AND json_extract(value_json, '$.destination') != ?",
                (PRIVATE_CLOSE_ALERTS_KEY, bark_destination(prefs.notifications)),
            )
        self._harden_db_permissions()
        return prefs

    @staticmethod
    def _merge_record_list(
        old_list: list[dict[str, Any]],
        new_list: list[dict[str, Any]],
        key_fn: Any,
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for item in old_list:
            if isinstance(item, dict):
                merged[str(key_fn(item))] = item
        for item in new_list:
            if isinstance(item, dict):
                merged[str(key_fn(item))] = item
        return list(merged.values())

    def upsert_plugin_snapshot(
        self,
        venue_id: str,
        payload: dict[str, Any],
        *,
        merge_history: bool = True,
        merge_specs: Mapping[str, Any] | None = None,
        validate: Callable[[dict[str, Any]], object] | None = None,
    ) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        now_ms = int(time.time() * 1000)
        final_payload = dict(payload)
        failed_fields = [
            str(x)
            for x in (final_payload.pop("_failed_fields", None) or ())
            if x
        ]

        if merge_history:
            existing = self.venue_scope(vid).get_kv("snapshot")
            if isinstance(existing, dict):
                for failed_key in failed_fields:
                    if failed_key in existing and existing[failed_key]:
                        final_payload[failed_key] = existing[failed_key]
                specs = dict(merge_specs) if merge_specs is not None else self._default_snapshot_merge_specs(vid)
                for field, kfn in specs.items():
                    old_rows = existing.get(field) if isinstance(existing.get(field), list) else []
                    new_rows = final_payload.get(field) if isinstance(final_payload.get(field), list) else []
                    if old_rows or new_rows:
                        final_payload[field] = self._merge_record_list(old_rows, new_rows, kfn)

        if validate is not None:
            validate(final_payload)

        final_payload["_last_sync_ms"] = now_ms
        final_payload["_synced_ms"] = now_ms
        raw_json = json.dumps(final_payload, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO otl_plugin_snapshots (venue_id, payload_json, synced_ms)
                VALUES (?, ?, ?)
                ON CONFLICT(venue_id) DO UPDATE SET payload_json = excluded.payload_json, synced_ms = excluded.synced_ms
                """,
                (vid, raw_json, now_ms),
            )
            conn.execute(
                """
                INSERT INTO otl_venue_kv (venue_id, key, value_json, updated_at)
                VALUES (?, 'snapshot', ?, ?)
                ON CONFLICT(venue_id, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (vid, raw_json, now_ms // 1000),
            )
        return final_payload

    @staticmethod
    def _default_snapshot_merge_specs(vid: str) -> dict[str, Any]:
        base_vid = parse_adapter_id(vid)
        if base_vid == "okx":
            from opentradeledger.adapters.okx.sync import OKX_MERGE_SPECS

            return OKX_MERGE_SPECS
        if base_vid == "bybit":
            return {
                "closed_pnl": lambda r: f"{r.get('orderId')}_{r.get('updatedTime')}_{r.get('symbol')}",
                "executions": lambda r: str(r.get("execId") or f"{r.get('orderId')}_{r.get('execTime')}"),
                "tx_logs": lambda r: str(r.get("id") or f"{r.get('transactionTime')}_{r.get('type')}_{r.get('symbol')}_{r.get('cashFlow')}"),
                "deposits": lambda r: str(r.get("id") or r.get("txID") or f"{r.get('successAt')}_{r.get('amount')}"),
                "internal_deposits": lambda r: str(r.get("id") or f"{r.get('createdTime')}_{r.get('amount')}"),
                "withdrawals": lambda r: str(r.get("withdrawId") or r.get("txID") or f"{r.get('createTime')}_{r.get('amount')}"),
            }
        if base_vid == "hyperliquid":
            from opentradeledger.adapters.hyperliquid.sync import HYPERLIQUID_MERGE_SPECS

            return HYPERLIQUID_MERGE_SPECS
        if base_vid == "kucoin":
            from opentradeledger.adapters.kucoin.client import kucoin_fill_key

            return {
                "history_positions": lambda r: str(
                    r.get("closeId")
                    or f"{r.get('positionId')}_{r.get('closeTime') or r.get('closeTimestamp') or r.get('updatedAt')}_{r.get('symbol')}"
                ),
                "fills": kucoin_fill_key,
                "tx_history": lambda r: str(r.get("offset") or f"{r.get('time')}_{r.get('type')}_{r.get('amount')}"),
                "deposits": lambda r: str(r.get("walletTxId") or f"{r.get('createdAt')}_{r.get('amount')}"),
                "withdrawals": lambda r: str(r.get("id") or r.get("walletTxId") or f"{r.get('createdAt')}_{r.get('amount')}"),
            }
        if base_vid == "bingx":
            from opentradeledger.adapters.bingx.sync import BINGX_MERGE_SPECS

            return BINGX_MERGE_SPECS
        if base_vid == "htx":
            from opentradeledger.adapters.htx.sync import HTX_MERGE_SPECS

            return HTX_MERGE_SPECS
        return {}

    def snapshot_sync_metadata(self) -> list[tuple[Any, ...]]:
        with self._connect() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT key, value_json, updated_at FROM kv_meta "
                "WHERE key IN ('sync_schedule', 'venue_health', 'last_sync_ms')"
            )]

    def snapshot_venue_partition(self, venue_id: str) -> dict[str, list[tuple[Any, ...]]]:
        """Capture an in-memory rollback point of a single venue's SQLite partition."""
        vid = (venue_id or "").strip().lower()
        with self._connect() as conn:
            kv_rows = [
                (r["venue_id"], r["key"], r["value_json"], r["updated_at"])
                for r in conn.execute(
                    "SELECT venue_id, key, value_json, updated_at FROM otl_venue_kv WHERE venue_id = ?",
                    (vid,),
                ).fetchall()
            ]
            rec_rows = [
                (r["venue_id"], r["stream"], r["record_id"], r["sort_ts"], r["payload_json"])
                for r in conn.execute(
                    "SELECT venue_id, stream, record_id, sort_ts, payload_json FROM otl_venue_records WHERE venue_id = ?",
                    (vid,),
                ).fetchall()
            ]
            snap_rows = [
                (r["venue_id"], r["payload_json"], r["synced_ms"])
                for r in conn.execute(
                    "SELECT venue_id, payload_json, synced_ms FROM otl_plugin_snapshots WHERE venue_id = ?",
                    (vid,),
                ).fetchall()
            ]
        return {"kv": kv_rows, "records": rec_rows, "snapshots": snap_rows}

    def restore_venue_partition(self, venue_id: str, snap: dict[str, list[tuple[Any, ...]]]) -> None:
        """Atomically restore a single venue's SQLite partition to a prior snapshot."""
        vid = (venue_id or "").strip().lower()
        with self._connect() as conn:
            if "sync_metadata" in snap:
                conn.execute("DELETE FROM kv_meta WHERE key IN ('sync_schedule', 'venue_health', 'last_sync_ms')")
                conn.executemany(
                    "INSERT INTO kv_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
                    snap["sync_metadata"],
                )
            conn.execute("DELETE FROM otl_venue_kv WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_venue_records WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_plugin_snapshots WHERE venue_id = ?", (vid,))
            if snap.get("kv"):
                conn.executemany(
                    "INSERT INTO otl_venue_kv (venue_id, key, value_json, updated_at) VALUES (?, ?, ?, ?)",
                    snap["kv"],
                )
            if snap.get("records"):
                conn.executemany(
                    "INSERT INTO otl_venue_records (venue_id, stream, record_id, sort_ts, payload_json) VALUES (?, ?, ?, ?, ?)",
                    snap["records"],
                )
            if snap.get("snapshots"):
                conn.executemany(
                    "INSERT INTO otl_plugin_snapshots (venue_id, payload_json, synced_ms) VALUES (?, ?, ?)",
                    snap["snapshots"],
                )

    def clear_venue_partition_only(self, venue_id: str) -> None:
        """Clear ONLY `otl_venue_kv`, `otl_venue_records`, and `otl_plugin_snapshots` for `venue_id` (leaving legacy shared tables untouched)."""
        vid = (venue_id or "").strip().lower()
        with self._connect() as conn:
            conn.execute("DELETE FROM otl_venue_kv WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_venue_records WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_plugin_snapshots WHERE venue_id = ?", (vid,))

    def load_partition_records_only(self, venue_id: str) -> dict[str, list[dict[str, Any]]]:
        """Load records strictly from `otl_venue_records` for `venue_id` without legacy shared-table fallback."""
        vid = (venue_id or "").strip().lower()
        out: dict[str, list[dict[str, Any]]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT stream, payload_json FROM otl_venue_records WHERE venue_id = ? ORDER BY stream ASC, sort_ts ASC, record_id ASC",
                (vid,),
            ).fetchall()
        for r in rows:
            try:
                out.setdefault(str(r["stream"]), []).append(json.loads(r["payload_json"]))
            except Exception:
                continue
        return out

    def load_partition_kv_only(self, venue_id: str, key: str, default: Any = None) -> Any:
        """Load a KV entry strictly from `otl_venue_kv` / `otl_plugin_snapshots` without legacy `kv_meta` fallback."""
        vid = (venue_id or "").strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM otl_venue_kv WHERE venue_id = ? AND key = ?",
                (vid, key),
            ).fetchone()
        if row is not None:
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default
        if key == "snapshot":
            snap = self.load_plugin_snapshots(vid).get(vid)
            return snap if snap is not None else default
        return default

    def purge_venue_data(self, venue_id: str) -> None:
        vid = (venue_id or "").strip().lower()
        with self._connect() as conn:
            conn.execute("DELETE FROM otl_venue_kv WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_venue_records WHERE venue_id = ?", (vid,))
            conn.execute("DELETE FROM otl_plugin_snapshots WHERE venue_id = ?", (vid,))
        self.legacy.purge_venue(vid)
        sched = self.get_meta("sync_schedule", {})
        if isinstance(sched, dict) and vid in sched:
            sched = {k: v for k, v in sched.items() if k != vid}
            self.set_meta("sync_schedule", sched)

    def load_plugin_snapshots(self, venue_id: str | None = None) -> dict[str, dict[str, Any]]:
        query = "SELECT venue_id, payload_json, synced_ms FROM otl_plugin_snapshots"
        with self.read_connection() as conn:
            if venue_id is None:
                rows = conn.execute(query).fetchall()
            else:
                rows = conn.execute(query + " WHERE venue_id = ?", (venue_id,)).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                data = json.loads(row["payload_json"])
                data["_synced_ms"] = int(row["synced_ms"])
                out[row["venue_id"]] = data
            except Exception:
                continue
        return out

    def save_journal(self, trade_id: str, tags: list[str], note: str, *, demo_mode: bool = False) -> None:
        self.legacy.save_journal(trade_id, tags=tags, note=note, demo_mode=demo_mode)

    def load_journals(self, *, demo_mode: bool = False) -> dict[str, dict[str, Any]]:
        return self.legacy.load_journals(demo_mode=demo_mode)

    def migrate_account_journal_prefix(self, old_acct_id: str, new_acct_id: str) -> int:
        """Migrate trade journal keys prefixed with `{old_acct_id}__` to `{new_acct_id}__`."""
        old_id = (old_acct_id or "").strip().lower()
        new_id = (new_acct_id or "").strip().lower()
        if not old_id or not new_id or old_id == new_id:
            return 0
        old_pref = f"{old_id}__"
        new_pref = f"{new_id}__"
        migrated = 0
        with self.legacy._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ledger_mode, record_key, tags_json, note, updated_at
                FROM otl_trade_journals
                WHERE substr(lower(record_key), 1, ?) = ?
                """,
                (len(old_pref), old_pref),
            ).fetchall()
            for r in rows:
                mode = str(r["ledger_mode"])
                old_key = str(r["record_key"])
                raw_tid = old_key[len(old_pref) :]
                if not raw_tid:
                    continue
                new_key = f"{new_pref}{raw_tid}"
                existing = conn.execute(
                    "SELECT tags_json, note FROM otl_trade_journals WHERE ledger_mode = ? AND record_key = ?",
                    (mode, new_key),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO otl_trade_journals (ledger_mode, record_key, tags_json, note, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (mode, new_key, r["tags_json"], r["note"], int(r["updated_at"] or 0)),
                    )
                    migrated += 1
                elif not str(existing["note"] or "").strip() and str(existing["tags_json"] or "[]") == "[]":
                    conn.execute(
                        """
                        UPDATE otl_trade_journals
                        SET tags_json = ?, note = ?, updated_at = ?
                        WHERE ledger_mode = ? AND record_key = ?
                        """,
                        (r["tags_json"], r["note"], int(r["updated_at"] or 0), mode, new_key),
                    )
                    migrated += 1
                elif (existing["note"], existing["tags_json"]) != (r["note"], r["tags_json"]):
                    # Both keys contain user-authored content. Keep both originals.
                    continue
                conn.execute(
                    "DELETE FROM otl_trade_journals WHERE ledger_mode = ? AND record_key = ?",
                    (mode, old_key),
                )

            legacy_rows = conn.execute(
                """
                SELECT record_key, tags_json, note, updated_at
                FROM trade_journals
                WHERE substr(lower(record_key), 1, ?) = ?
                """,
                (len(old_pref), old_pref),
            ).fetchall()
            for lr in legacy_rows:
                old_key = str(lr["record_key"])
                raw_tid = old_key[len(old_pref) :]
                if not raw_tid:
                    continue
                new_key = f"{new_pref}{raw_tid}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO trade_journals (record_key, tags_json, note, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (new_key, lr["tags_json"], lr["note"], int(lr["updated_at"] or 0)),
                )
                conn.execute(
                    """DELETE FROM trade_journals WHERE record_key = ?
                       AND EXISTS (SELECT 1 FROM trade_journals
                                   WHERE record_key = ? AND tags_json = ? AND note = ?)""",
                    (old_key, new_key, lr["tags_json"], lr["note"]),
                )
        return migrated

    def save_ai_review(self, review: dict[str, Any], equity_usd: float, *, demo_mode: bool = False) -> None:
        review = {
            **review,
            "ledger_mode": "demo" if demo_mode else "live",
            "range_key": str(review.get("range_key") or "all").strip().lower(),
        }
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO otl_ai_reviews (generated_at, generated_ms, model, equity_snapshot_usd, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(review.get("generated_at") or ""),
                    int(review.get("generated_ms") or now_ms),
                    str(review.get("model") or "local-actuarial"),
                    float(equity_usd),
                    json.dumps(review, ensure_ascii=False),
                ),
            )

    def load_latest_ai_review(self, range_key: str | None = None, *, demo_mode: bool = False) -> dict[str, Any] | None:
        # Unscoped historical reports can contain either ledger's notes. Leave them archived.
        query = """SELECT payload_json, generated_ms, equity_snapshot_usd FROM otl_ai_reviews
                   WHERE json_valid(payload_json) AND json_extract(payload_json, '$.ledger_mode') = ?"""
        params = ["demo" if demo_mode else "live"]
        if range_key is not None:
            query += " AND json_extract(payload_json, '$.range_key') = ?"
            params.append((range_key or "all").strip().lower())
        with self._connect() as conn:
            row = conn.execute(query + " ORDER BY id DESC LIMIT 1", params).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload_json"])
        data.setdefault("generated_ms", row["generated_ms"])
        data.setdefault("equity_snapshot_usd", row["equity_snapshot_usd"])
        return data

    def get_meta(self, key: str, default: Any = None) -> Any:
        return self.legacy.get_meta(key, default)

    def set_meta(self, key: str, value: Any) -> None:
        self.legacy.set_meta(key, value)
