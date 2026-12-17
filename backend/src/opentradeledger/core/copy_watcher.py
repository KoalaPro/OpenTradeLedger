"""Built-in keyless public Copy-Trading slot & position radar (`CopyWatcherService`).

Security & Read-Only Guard:
- 100% keyless public queries; strictly forbids carrying any API key or authorization header.
- Enforces HTTP GET everywhere except the two explicitly whitelisted unauthenticated Binance
  public pagination endpoints (`order-history` and `position-history`).
- Zero personal defaults: fresh installations start with an empty target list (`[]`).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Callable, Sequence
from uuid import uuid4

import httpx

from opentradeledger.config import NotificationSettings, UserPreferences
from opentradeledger.core.copy_watcher_alerts import (
    build_close_cursor,
    position_messages,
    receipt_key,
    trade_kind,
)
from opentradeledger.core.copy_watcher_client import BINANCE_COPY_DETAIL_PATH as BINANCE_COPY_DETAIL_PATH
from opentradeledger.core.copy_watcher_client import (
    BINANCE_OPEN_POSITIONS_PATH as BINANCE_OPEN_POSITIONS_PATH,
)
from opentradeledger.core.copy_watcher_client import (
    BINANCE_ORDER_HISTORY_PATH as BINANCE_ORDER_HISTORY_PATH,
)
from opentradeledger.core.copy_watcher_client import (
    BINANCE_POSITION_HISTORY_PATH as BINANCE_POSITION_HISTORY_PATH,
)
from opentradeledger.core.copy_watcher_client import (
    DEFAULT_BINANCE_FAPI_BASE_URL as DEFAULT_BINANCE_FAPI_BASE_URL,
)
from opentradeledger.core.copy_watcher_client import (
    DEFAULT_BINANCE_WEB_BASE_URL as DEFAULT_BINANCE_WEB_BASE_URL,
)
from opentradeledger.core.copy_watcher_client import DEFAULT_HTTP_HEADERS as DEFAULT_HTTP_HEADERS
from opentradeledger.core.copy_watcher_client import (
    WATCHER_META_KEY,
    IncompleteOrderHistory,
    LeadTradeActivity,
    PortfolioSlotSnapshot,
    PublicCopyWatcherClient,
    _watch_target_inputs,
    extract_portfolio_ids,
)
from opentradeledger.core.copy_watcher_client import CopyWatcherError as CopyWatcherError
from opentradeledger.core.copy_watcher_client import InferredOpenPosition as InferredOpenPosition
from opentradeledger.core.copy_watcher_client import LeadOrderRecord as LeadOrderRecord
from opentradeledger.core.copy_watcher_client import SharePageRequired as SharePageRequired
from opentradeledger.core.copy_watcher_closes import positions_with_leverage_estimates
from opentradeledger.core.copy_watcher_cursor import _advance_cursor
from opentradeledger.core.copy_watcher_demo import build_demo_copy_watcher_status
from opentradeledger.core.lead_performance import PerformanceCache
from opentradeledger.core.notifier import bark_configured, bark_destination, dispatch_notification

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


logger = logging.getLogger("opentradeledger.copy_watcher")


def humanize_watcher_error(exc: Exception) -> tuple[str, str]:
    raw = str(exc or "Failed to query Binance public copy-trading endpoint")
    low = raw.lower()
    if "position-history" in low:
        endpoint, label = "position-history", "持仓历史"
    elif "order-history" in low:
        endpoint, label = "order-history", "订单历史"
    else:
        endpoint, label = "portfolio details", "组合详情"
    if "incomplete" in low:
        return f"Binance public {endpoint} is incomplete. Retrying.", f"币安公开{label}未取全，等待重试"
    if any(marker in low for marker in ("code=-1003", "code=429", "http 429")):
        code = "-1003" if "-1003" in low else "429"
        return (
            f"Binance public {endpoint} rate limit ({code}). Try again later.",
            f"币安公开{label}请求受限（{code}），请稍后重试",
        )
    if "11012005" in low or "system is currently busy" in low:
        en_code, zh_code = (" (11012005)", "（11012005）") if "11012005" in low else ("", "")
        return (
            f"Binance public {endpoint} service is temporarily busy{en_code}. Try again later.",
            f"币安公开{label}服务繁忙{zh_code}，请稍后重试",
        )
    if any(k in low for k in ("network error", "timeout", "connect", "ssl", "eof")):
        return (
            f"Cannot reach Binance public copy-trading API ({raw}). If running on a NAS in mainland China, configure an HTTP proxy in Settings.",
            f"无法连接币安公开带单接口（{raw}）。若部署在国内 NAS，请在「设置与连接」底部填写局域网 HTTP 代理地址后重试。",
        )
    if "not found" in low or "invalid" in low:
        return (
            f"Lead trader portfolio not found or private: {raw}",
            f"未找到该币安公开带单组合（可能链接有误或交易员已关闭公开带单）：{raw}",
        )
    return raw, f"盯盘查询异常：{raw}"


class CopyWatcherService:
    """In-process async background service monitoring public copy-trading slots & open positions."""

    def __init__(
        self,
        *,
        store: "LedgerStore",
        interval_sec: float = 10.0,
        cooldown_sec: float = 180.0,
        trade_poll_every_n_cycles: int = 3,
        http_client: httpx.AsyncClient | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.interval_sec = max(3.0, float(interval_sec))
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self.trade_poll_every_n_cycles = max(1, int(trade_poll_every_n_cycles))
        self._injected_client = http_client
        self._clock_fn = clock_fn

        self._lock = asyncio.Lock()
        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._bg_task: asyncio.Task[None] | None = None
        self._cycles = 0
        self._consecutive_failures = 0
        self._last_trade_poll_mono: dict[str, float] = {}
        self._last_error: str = ""
        self._last_error_zh: str = ""
        self._updated_at_ms: int = 0

        self.performance = PerformanceCache(self._make_client)
        self._bootstrap_legacy_targets()

    def _effective_timings(self, prefs: UserPreferences | None = None) -> tuple[float, float, float]:
        if prefs is None:
            prefs = self.store.get_preferences()
        slot_s = float(max(3, min(300, int(prefs.watcher_interval_sec or self.interval_sec))))
        trade_s = float(max(10, min(600, int(prefs.watcher_trade_interval_sec or (self.interval_sec * self.trade_poll_every_n_cycles)))))
        cool_s = float(max(30, min(3600, int(prefs.watcher_cooldown_sec or self.cooldown_sec))))
        return slot_s, trade_s, cool_s

    def notify_config_changed(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def _load_state(self) -> dict[str, Any]:
        raw = self.store.get_meta(WATCHER_META_KEY, {})
        if not isinstance(raw, dict):
            raw = {}
        targets = raw.get("targets") if isinstance(raw.get("targets"), list) else []
        snapshots = raw.get("snapshots") if isinstance(raw.get("snapshots"), dict) else {}
        watermarks = raw.get("watermarks") if isinstance(raw.get("watermarks"), dict) else {}
        return {"targets": targets, "snapshots": snapshots, "watermarks": watermarks}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.store.set_meta(WATCHER_META_KEY, state)

    def _bootstrap_legacy_targets(self) -> None:
        state = self._load_state()
        if state["targets"]:
            return
        prefs = self.store.get_preferences()
        legacy_ids = extract_portfolio_ids(",".join(prefs.copy_watcher_targets or []))
        if not legacy_ids:
            return
        now_ms = int(time.time() * 1000)
        state["targets"] = [
            {
                "portfolio_id": pid,
                "venue": "binance",
                "nickname": pid,
                "enabled": True,
                "slot_alert": True,
                "trade_alert": True,
                "added_at_ms": now_ms,
            }
            for pid in legacy_ids
        ]
        self._save_state(state)

    def _sync_prefs_target_ids(self, targets: list[dict[str, Any]]) -> None:
        prefs = self.store.get_preferences()
        ids = [str(t.get("portfolio_id") or "") for t in targets if t.get("portfolio_id")]
        if prefs.copy_watcher_targets != ids:
            prefs.copy_watcher_targets = ids
            self.store.save_preferences(prefs)

    def _make_client(self) -> PublicCopyWatcherClient:
        prefs = self.store.get_preferences()
        return PublicCopyWatcherClient(
            client=self._injected_client,
            proxy_url=prefs.outbound_proxy_url,
        )

    async def start(self) -> None:
        if self._bg_task and not self._bg_task.done():
            return
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._bg_task = asyncio.create_task(self._watch_loop(), name="otl-copy-watcher")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None

    async def _watch_loop(self) -> None:
        assert self._stop_event is not None
        assert self._wake_event is not None
        while not self._stop_event.is_set():
            self._wake_event.clear()
            slot_s, _trade_s, _cool_s = self._effective_timings()
            delay = slot_s + random.uniform(-0.5, 0.5)
            try:
                state = self._load_state()
                has_enabled = any(bool(t.get("enabled", True)) for t in state["targets"])
                saved_demo = self.store.get_meta("demo_mode_override", None)
                if has_enabled and saved_demo is not True:
                    await self.poll_once(force_trades=False)
                    slot_s, _trade_s, _cool_s = self._effective_timings()
                    delay = slot_s + random.uniform(-0.5, 0.5)
                    if self._consecutive_failures > 0:
                        exp = min(5, self._consecutive_failures - 1)
                        delay = min(60.0, slot_s * (2**exp))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Copy watcher background tick error: %s", exc)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=max(3.0, delay))
            except asyncio.TimeoutError:
                continue

    def has_target(self, portfolio_id: str) -> bool:
        return any(t.get("portfolio_id") == portfolio_id for t in self._load_state()["targets"])

    def get_status(self, *, demo_mode: bool = False) -> dict[str, Any]:
        prefs = self.store.get_preferences()
        slot_s, trade_s, cool_s = self._effective_timings(prefs)
        notifications = prefs.notifications
        destination = bark_destination(notifications)
        has_bark = bool(destination)
        if demo_mode:
            return build_demo_copy_watcher_status(
                has_bark=has_bark,
                interval_sec=int(round(slot_s)),
                trade_poll_sec=int(round(trade_s)),
                cooldown_sec=int(round(cool_s)),
            )

        state = self._load_state()
        targets = state["targets"]
        snapshots = state["snapshots"]

        items: list[dict[str, Any]] = []
        open_slot_total = 0
        for t in targets:
            pid = str(t.get("portfolio_id") or "").strip()
            if not pid:
                continue
            cached = snapshots.get(pid) if isinstance(snapshots.get(pid), dict) else {}
            enabled = bool(t.get("enabled", True))
            has_open = bool(cached.get("has_open_slot", False)) and enabled and not cached.get("probe_error")
            avail = int(cached.get("available_slots") or 0) if enabled else 0
            if has_open:
                open_slot_total += avail
            lead_url = cached.get("lead_url") or f"https://www.binance.com/zh-CN/copy-trading/lead-details/{pid}"
            items.append(
                {
                    "portfolio_id": pid,
                    "venue": str(t.get("venue") or "binance"),
                    "nickname": str(cached.get("nickname") or t.get("nickname") or pid),
                    "status": str(cached.get("status") or ("PAUSED" if not enabled else "PENDING")),
                    "portfolio_type": str(cached.get("portfolio_type") or "PUBLIC"),
                    "enabled": enabled,
                    "slot_alert": has_bark and bool(t.get("slot_alert", True)),
                    "trade_alert": has_bark and bool(t.get("trade_alert", True)),
                    "current_copy_count": int(cached.get("current_copy_count") or 0),
                    "max_copy_count": int(cached.get("max_copy_count") or 0),
                    "available_slots": int(cached.get("available_slots") or 0),
                    "has_open_slot": bool(has_open),
                    "min_copy_usd": float(cached.get("min_copy_usd") or 0.0),
                    "aum_usd": cached.get("aum_usd"),
                    "copier_assets_usd": cached.get("copier_assets_usd"),
                    "leverage_lookup_failed": bool(cached.get("leverage_lookup_failed")),
                    "lead_margin_balance_usd": cached.get("lead_margin_balance_usd"),
                    "public_position_leverages": cached.get("public_position_leverages") or [],
                    "profit_sharing_rate": str(cached.get("profit_sharing_rate") or ""),
                    "lead_url": lead_url,
                    "app_deeplink": str(cached.get("app_deeplink") or ""),
                    "last_alert_ms": int(cached.get("last_alert_ms") or 0),
                    "slot_updated_at_ms": int(cached.get("slot_updated_at_ms") or 0),
                    "trade_updated_at_ms": int(cached.get("trade_updated_at_ms") or 0),
                    "trade_stale": bool(cached.get("trade_stale", not cached.get("trade_updated_at_ms"))),
                    "trade_error": cached.get("trade_error", ""),
                    "trade_error_zh": cached.get("trade_error_zh", ""),
                    "uncertain_symbols": cached.get("uncertain_symbols", []),
                    "pending_alert_count": (int(bool(cached.get("slot_pending"))) + len(cached.get("pending_trades", [])))
                                           if destination and destination == cached.get("pending_destination") else 0,
                    "inferred_positions": positions_with_leverage_estimates(cached),
                    "recent_orders": list(cached.get("recent_orders") or []),
                    "close_summary": cached.get("close_summary"),
                    "probe_error": str(cached.get("probe_error") or ""),
                    "probe_error_zh": str(cached.get("probe_error_zh") or ""),
                }
            )

        return {
            "demo_mode": False,
            "watcher_running": bool(self._bg_task and not self._bg_task.done()),
            "interval_sec": int(round(slot_s)),
            "trade_poll_sec": int(round(trade_s)),
            "cooldown_sec": int(round(cool_s)),
            "updated_at_ms": self._updated_at_ms,
            "last_error": self._last_error,
            "last_error_zh": self._last_error_zh,
            "open_slot_count": open_slot_total,
            "channels": {"bark": has_bark},
            "configured_targets": [str(t.get("portfolio_id")) for t in targets if t.get("portfolio_id")],
            "items": items,
        }

    async def add_targets(
        self,
        raw_input: str,
        *,
        slot_alert: bool = True,
        trade_alert: bool = True,
    ) -> list[dict[str, Any]]:
        inputs = _watch_target_inputs(raw_input)
        if not inputs:
            raise ValueError(
                "未识别到有效的带单员 ID。请粘贴币安带单员分享链接（含 lead-details/数字）或 15～22 位数字组合 ID。"
            )

        # Probes happen outside the polling lock. A later refresh or removal must win.
        initial = self._load_state()
        revisions = {
            row["portfolio_id"]: (
                row.get("added_at_ms"),
                initial["snapshots"].get(row["portfolio_id"], {}).get("revision", 0),
            )
            for row in initial["targets"]
        }
        watcher_client = self._make_client()
        try:
            probed: list[tuple[PortfolioSlotSnapshot, LeadTradeActivity | None, tuple[str, str] | None]] = []
            pids: list[str] = []
            for value in inputs:
                pid = value if value.isdigit() else await watcher_client.resolve_share_url(value)
                if pid not in pids:
                    pids.append(pid)
            for pid in pids:
                snap = await watcher_client.fetch_slot_snapshot(pid)
                history_error = None
                act: LeadTradeActivity | None = None
                try:
                    act = await watcher_client.fetch_trade_activity(pid)
                except Exception as exc:
                    history_error = humanize_watcher_error(exc)
                    logger.debug("Initial trade activity fetch skipped for %s: %s", pid, exc)
                probed.append((snap, act, history_error))
        finally:
            await watcher_client.aclose()

        async with self._lock:
            state = self._load_state()
            targets: list[dict[str, Any]] = list(state["targets"])
            snapshots: dict[str, Any] = dict(state["snapshots"])
            watermarks: dict[str, Any] = dict(state["watermarks"])
            now_ms = int(time.time() * 1000)

            has_bark = bark_configured(self.store.get_preferences().notifications)
            existing_by_id = {str(t.get("portfolio_id")): t for t in targets}
            added_rows: list[dict[str, Any]] = []
            for snap, act, history_error in probed:
                pid = snap.portfolio_id
                previous = snapshots.get(pid, {})
                existing = existing_by_id.get(pid)
                observed = (existing.get('added_at_ms'), previous.get('revision', 0)) if existing else None
                if observed != revisions.get(pid):
                    if existing:
                        added_rows.append(previous)
                    continue
                if pid not in watermarks:
                    if act is None:
                        watermarks[pid] = {"floor_ms": now_ms, "seen": {}}
                    else:
                        watermarks[pid], _ = _advance_cursor(None, act.orders, now_ms)

                if pid in existing_by_id:
                    existing_by_id[pid]["nickname"] = snap.nickname
                    existing_by_id[pid].setdefault("enabled", True)
                    existing_by_id[pid].setdefault("slot_alert", has_bark and bool(slot_alert))
                    existing_by_id[pid].setdefault("trade_alert", has_bark and bool(trade_alert))
                else:
                    row = {
                        "portfolio_id": pid,
                        "venue": "binance",
                        "nickname": snap.nickname,
                        "enabled": True,
                        "slot_alert": has_bark and slot_alert,
                        "trade_alert": has_bark and trade_alert,
                        "added_at_ms": now_ms,
                    }
                    targets.append(row)
                    existing_by_id[pid] = row

                snap_dict = self._snapshot(snap, act, snapshots.get(pid, {}), now_ms, history_error=history_error)
                if "close_alerts" not in snap_dict:
                    snap_dict["close_alerts"] = build_close_cursor(previous, initial["watermarks"].get(pid, {}), now_ms)
                snapshots[pid] = snap_dict
                added_rows.append(snap_dict)

            state["targets"] = targets
            state["snapshots"] = snapshots
            state["watermarks"] = watermarks
            self._save_state(state)
            self._sync_prefs_target_ids(targets)
            self._updated_at_ms = now_ms
            self._last_error = ""
            self._last_error_zh = ""
            return added_rows

    def set_target_ids_bulk(self, raw_targets: Sequence[str]) -> list[str]:
        pids = extract_portfolio_ids(",".join(str(x) for x in raw_targets))
        state = self._load_state()
        existing = {str(t.get("portfolio_id")): t for t in state["targets"]}
        now_ms = int(time.time() * 1000)
        has_bark = bark_configured(self.store.get_preferences().notifications)
        new_targets: list[dict[str, Any]] = []
        for pid in pids:
            if pid in existing:
                new_targets.append(existing[pid])
            else:
                new_targets.append(
                    {
                        "portfolio_id": pid,
                        "venue": "binance",
                        "nickname": pid,
                        "enabled": True,
                        "slot_alert": has_bark,
                        "trade_alert": has_bark,
                        "added_at_ms": now_ms,
                    }
                )
        state["targets"] = new_targets
        # Prune removed snapshots
        keep_set = set(pids)
        state["snapshots"] = {k: v for k, v in state["snapshots"].items() if k in keep_set}
        state["watermarks"] = {k: v for k, v in state["watermarks"].items() if k in keep_set}
        self._save_state(state)
        self._sync_prefs_target_ids(new_targets)
        return list(pids)

    def update_target(
        self,
        portfolio_id: str,
        *,
        enabled: bool | None = None,
        slot_alert: bool | None = None,
        trade_alert: bool | None = None,
    ) -> dict[str, Any]:
        pid = (portfolio_id or "").strip()
        state = self._load_state()
        found = None
        for t in state["targets"]:
            if str(t.get("portfolio_id")) == pid:
                if (slot_alert or trade_alert) and not bark_configured(self.store.get_preferences().notifications):
                    raise ValueError("请先配置 Bark，再开启手机提醒 / Configure Bark to enable mobile alerts")
                previous = state["snapshots"].get(pid, {})
                if enabled is False or trade_alert is False:
                    previous.pop("pending_trades", None)
                if enabled is False or slot_alert is False:
                    previous.pop("slot_pending", None)
                if (enabled is True and not t.get("enabled", True)) or (trade_alert is True and not t.get("trade_alert", True)):
                    resumed = int(time.time() * 1000)
                    state["watermarks"][pid] = {"floor_ms": resumed, "seen": {}}
                    previous["close_alerts"] = build_close_cursor({}, {}, resumed)
                if enabled is not None:
                    t["enabled"] = bool(enabled)
                if slot_alert is not None:
                    t["slot_alert"] = bool(slot_alert)
                if trade_alert is not None:
                    t["trade_alert"] = bool(trade_alert)
                found = t
                break
        if found is None:
            raise KeyError(f"Watched portfolio {pid} not found")
        self._save_state(state)
        return dict(found)

    def remove_target(self, portfolio_id: str) -> bool:
        pid = (portfolio_id or "").strip()
        state = self._load_state()
        before = len(state["targets"])
        state["targets"] = [t for t in state["targets"] if str(t.get("portfolio_id")) != pid]
        if len(state["targets"]) == before:
            return False
        state["snapshots"].pop(pid, None)
        state["watermarks"].pop(pid, None)
        self._last_trade_poll_mono.pop(pid, None)
        self._save_state(state)
        self._sync_prefs_target_ids(state["targets"])
        return True

    @staticmethod
    def _snapshot(
        snap: PortfolioSlotSnapshot,
        act: LeadTradeActivity | None,
        previous: dict,
        wall_ms: int,
        *,
        history_error: tuple[str, str] | None = None,
    ) -> dict:
        row = {
            **previous,
            **asdict(snap),
            "available_slots": snap.available_slots,
            "has_open_slot": snap.has_open_slot,
            "lead_url": snap.lead_url,
            "app_deeplink": snap.app_deeplink,
            "slot_updated_at_ms": wall_ms,
            "probe_error": "",
            "probe_error_zh": "",
            "revision": previous.get("revision", 0) + 1,
        }
        row.setdefault("last_alert_ms", 0)
        if snap.public_position_leverages is None:
            row["public_position_leverages"] = previous.get("public_position_leverages") or []
            row["leverage_lookup_failed"] = bool(previous.get("leverage_lookup_failed"))
        row.setdefault("inferred_positions", [])
        row.setdefault("recent_orders", [])
        row.setdefault("trade_updated_at_ms", 0)
        if not snap.has_open_slot:
            row.update(slot_reset=True, slot_pending=False, slot_blocked_until_ms=0)
        if act is not None:
            row.update(
                inferred_positions=[asdict(p) for p in act.inferred_positions],
                recent_orders=[asdict(o) for o in act.recent_orders],
                close_summary=act.close_summary,
                uncertain_symbols=list(act.uncertain_symbols),
                trade_updated_at_ms=wall_ms,
                trade_stale=False,
                trade_error="",
                trade_error_zh="",
            )
        elif history_error:
            row.update(trade_stale=True, trade_error=history_error[0], trade_error_zh=history_error[1])
        return row

    @staticmethod
    def _target(state: dict, original: dict) -> dict | None:
        return next(
            (
                row
                for row in state["targets"]
                if row["portfolio_id"] == original["portfolio_id"]
                and row.get("added_at_ms") == original.get("added_at_ms")
            ),
            None,
        )

    async def _send_pending(self, original: dict, message: dict, *, slot: bool = False) -> None:
        pid = original["portfolio_id"]
        state = self._load_state()
        target = self._target(state, original)
        setting = "slot_alert" if slot else "trade_alert"
        if not target or not target.get("enabled", True) or not target.get(setting, True):
            return
        row = state["snapshots"][pid]
        if not (row.get("slot_pending") if slot else message in row.get("pending_trades", [])):
            return
        notifications = self.store.get_preferences().notifications
        if row.get("pending_destination") != bark_destination(notifications):
            return
        # Queues created before categories were stored still obey the user's filters.
        category = "watch_slot" if slot else message.get("category") or trade_kind(message["title"].rsplit(" ", 1)[-1])
        result = await dispatch_notification(notifications, **{**message, "category": category}, client=self._injected_client)
        if not result["ok"] and not result.get("skipped"):
            return
        # A UI action may have removed or replaced the target during the HTTP request.
        state = self._load_state()
        if self._target(state, original) is None:
            return
        row = state["snapshots"][pid]
        if slot:
            row["slot_pending"] = False
            if result["ok"]:
                row.update(slot_reset=False, last_alert_ms=int(time.time() * 1000))
        elif message in row.get("pending_trades", []):
            row["pending_trades"].remove(message)
        self._save_state(state)

    @staticmethod
    def _bind_pending(row: dict, destination: str, wall_ms: int, cooldown_sec: float) -> None:
        if row.get("pending_destination") == destination:
            if "close_alerts" not in row and row.get("pending_trades"):
                # Collapse old per-poll exit messages before the first retry after upgrade.
                kept, exit_groups = [], set()
                for message in row["pending_trades"]:
                    words = str(message.get("title", "")).rsplit(" ", 2)
                    if len(words) == 3 and words[-1] in ("平多", "平空"):
                        group = tuple(words[-2:])
                        if group in exit_groups:
                            continue
                        exit_groups.add(group)
                    kept.append(message)
                row["pending_trades"] = kept
            for message in row.get("pending_trades", []):
                params = message.setdefault("bark_params", {})
                if not params.get("id"):
                    # Persist an ID before retrying a notification queued by an older release.
                    params["id"] = uuid4().hex
            return
        # A pending notification belongs to the device selected when the event was observed.
        if row.get("slot_pending"):
            row["slot_blocked_until_ms"] = wall_ms + int(cooldown_sec * 1000)
        row.update(pending_destination=destination, slot_pending=False, pending_trades=[])

    async def _poll_target(
        self,
        target: dict,
        client: PublicCopyWatcherClient,
        force_trades: bool,
        trade_sec: float,
        cooldown_sec: float,
    ) -> tuple[str, str] | None:
        pid = target["portfolio_id"]
        now = self._clock_fn()
        wall_ms = int(time.time() * 1000)
        last_trade = self._last_trade_poll_mono.get(pid)
        due = force_trades or last_trade is None or now - last_trade >= trade_sec
        try:
            snap = await client.fetch_slot_snapshot(pid, refresh_positions=due)
        except Exception as exc:
            error = humanize_watcher_error(exc)
            state = self._load_state()
            if self._target(state, target) is not None:
                row = state["snapshots"].setdefault(pid, {})
                row.update(
                    probe_error=error[0],
                    probe_error_zh=error[1],
                    trade_stale=True,
                    aum_usd=None,
                    copier_assets_usd=None,
                    leverage_lookup_failed=False,
                    lead_margin_balance_usd=None,
                    public_position_leverages=[],
                    revision=row.get("revision", 0) + 1,
                )
                self._bind_pending(
                    row, bark_destination(self.store.get_preferences().notifications), wall_ms, cooldown_sec
                )
                self._save_state(state)
                for msg in list(row.get("pending_trades", [])):
                    await self._send_pending(target, msg)
            return error

        current = self._target(self._load_state(), target)
        if current is None or not current.get("enabled", True):
            return None
        act = None
        history_error = None
        settlements = None
        if due:
            self._last_trade_poll_mono[pid] = now
            try:
                act = await client.fetch_trade_activity(pid, now_ms=wall_ms)
                settlements = act.close_summary
            except Exception as exc:
                if isinstance(exc, IncompleteOrderHistory):
                    settlements = exc.settlements
                history_error = humanize_watcher_error(exc)
                logger.debug("Trade activity fetch failed for %s: %s", pid, exc)

        state = self._load_state()
        current = self._target(state, target)
        if current is None:
            return None
        enabled = current.get("enabled", True)
        notifications = self.store.get_preferences().notifications
        destination = bark_destination(notifications)
        has_bark = bool(destination)
        row = self._snapshot(
            snap, act, state["snapshots"].get(pid, {}), wall_ms, history_error=history_error
        )
        self._bind_pending(row, destination, wall_ms, cooldown_sec)
        if settlements is not None:
            previous = state["snapshots"].get(pid, {})
            if act is None:
                cached = {receipt_key(p): p for p in (previous.get("close_summary") or {}).get("positions", [])}
                for pos in settlements["positions"]:
                    old = cached.get(receipt_key(pos))
                    if old and old["qty"] == pos["qty"] and old["closed_at_ms"] == pos["closed_at_ms"]:
                        pos.update(orders=old["orders"], orders_complete=old["orders_complete"])
                row["close_summary"] = settlements
            close_cursor = build_close_cursor(previous, state["watermarks"].get(pid), current.get("added_at_ms", wall_ms))
            row["close_alerts"] = close_cursor
            fresh = []
            if act is not None:
                cursor, fresh = _advance_cursor(
                    state["watermarks"].get(pid), act.orders, wall_ms, state["snapshots"].get(pid, {}).get("recent_orders", [])
                )
                state["watermarks"][pid] = cursor
            messages = position_messages(snap, settlements, act, fresh, close_cursor, wall_ms, notifications.policy)
            if enabled and has_bark and current.get("trade_alert", True):
                row.setdefault("pending_trades", []).extend(
                    m for m in messages if notifications.policy.allows(m["category"])
                )
        if not (enabled and has_bark and current.get("trade_alert", True)):
            row.pop("pending_trades", None)
        slot_due = (
            row.get("slot_reset")
            or not row["last_alert_ms"]
            or wall_ms - row["last_alert_ms"] >= cooldown_sec * 1000
        )
        row["slot_pending"] = bool(
            enabled
            and has_bark
            and current.get("slot_alert", True)
            and snap.has_open_slot
            and notifications.policy.allows("watch_slot")
            and slot_due
            and wall_ms >= row.get("slot_blocked_until_ms", 0)
        )
        state["snapshots"][pid] = row
        # Save the observation, cursor and pending notifications together before contacting Bark.
        self._save_state(state)
        if row["slot_pending"]:
            await self._send_pending(
                target,
                {
                    "title": f"🚨 {snap.nickname} 空出 {snap.available_slots} 个跟单名额！",
                    "body": f"当前 {snap.current_copy_count}/{snap.max_copy_count} (起跟 {snap.min_copy_usd:.0f} USDT)，点此通知直跳币安App秒抢",
                    "url": snap.app_deeplink,
                    "bark_params": {
                        "call": "1",
                        "sound": "alarm",
                        "level": "timeSensitive",
                        "group": "binance-copy-slot",
                    },
                },
                slot=True,
            )
        for message in list(row.get("pending_trades", [])):
            await self._send_pending(target, message)
        return None

    async def poll_once(self, *, force_trades: bool = False) -> dict[str, Any]:
        async with self._lock:
            targets = [t for t in self._load_state()["targets"] if t.get("enabled", True)]
            if not targets:
                return self.get_status(demo_mode=False)
            self._cycles += 1
            _, trade_sec, cooldown_sec = self._effective_timings()
            client = self._make_client()
            # Slow public endpoints or a Bark timeout for one trader must leave other probes running.
            limit = asyncio.Semaphore(4)

            async def check(target: dict) -> tuple[str, str] | None:
                async with limit:
                    current = self._target(self._load_state(), target)
                    if current is None or not current.get("enabled", True):
                        return None
                    return await self._poll_target(target, client, force_trades, trade_sec, cooldown_sec)

            try:
                results = await asyncio.gather(*(check(t) for t in targets))
                errors = [error for error in results if error]
            finally:
                await client.aclose()
            self._consecutive_failures = self._consecutive_failures + 1 if len(errors) == len(targets) else 0
            self._last_error, self._last_error_zh = errors[-1] if errors else ("", "")
            self._updated_at_ms = int(time.time() * 1000)
            return self.get_status(demo_mode=False)

    async def send_test_ring(
        self, portfolio_id: str = "", *, notifications: NotificationSettings | None = None
    ) -> dict[str, Any]:
        n = notifications or self.store.get_preferences().notifications
        state = self._load_state()
        pid = (portfolio_id or "").strip()

        cached = state["snapshots"].get(pid) if pid and isinstance(state["snapshots"].get(pid), dict) else None
        if cached:
            nick = str(cached.get("nickname") or pid)
            cur_c = int(cached.get("current_copy_count") or 0)
            max_c = int(cached.get("max_copy_count") or 0)
            avail = int(cached.get("available_slots") or 0)
            min_u = float(cached.get("min_copy_usd") or 0.0)
            title = f"[测试] 盯盘已就绪：{nick}"
            body = f"当前 {cur_c}/{max_c} (空位 {avail}｜起跟 {min_u:.0f}U)。实际空位提醒可点开币安跟单页。"
            return await dispatch_notification(
                n,
                title=title,
                body=body,
                bark_params={
                    "sound": "bell",
                    "level": "timeSensitive",
                    "group": "binance-copy-slot",
                },
                client=self._injected_client,
            )

        return await dispatch_notification(
            n,
            title="OpenTradeLedger · 推送通知已就绪",
            body="这是设备验证通知。账本会按账户汇总新平仓入账，并报告同步异常；公开盯盘提醒按交易员设置发送。",
            bark_params={"sound": "bell", "level": "timeSensitive"},
            client=self._injected_client,
        )
