"""Durable delivery of private Bark alerts derived from settled ledger rows."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import NamedTuple
from uuid import uuid4

from opentradeledger.adapters.base import BaseExchangeAdapter
from opentradeledger.config import BEIJING, NotificationPolicy, NotificationSettings
from opentradeledger.core.account_partition import AccountScopedStore
from opentradeledger.core.notifier import bark_destination, bark_number, dispatch_notification, with_order_details
from opentradeledger.core.store import PRIVATE_CLOSE_ALERTS_KEY, LedgerStore

logger = logging.getLogger("opentradeledger.sync")


class ExitReceipt(NamedTuple):
    trade_id: str
    opened_ms: int
    time_ms: int


ExitKey = tuple[str, str, str, str]
ExitReceipts = dict[ExitKey, ExitReceipt]


def _booked_exits(
    adapter: BaseExchangeAdapter, scoped_store: AccountScopedStore, now_s: int,
    details: dict[ExitKey, list[dict]] | None = None,
) -> ExitReceipts | None:
    """Read the same settled trades as the dashboard; only exit orders or statements count."""
    try:
        if not adapter.has_venue_data(scoped_store):
            return None
        bundle = adapter.build_venue_ledger(scoped_store, journals={}, now_s=now_s)
        if bundle is None:
            return None
        receipts = {}
        for trade in bundle.trades:
            symbol, side = trade["symbol"], trade["side"]
            opened_ms = int(trade.get("open_time_ms") or 0)
            exits = [e for e in trade.get("position_events") or [] if e["action"] in {"REDUCE", "CLOSE"}]
            for event in exits or trade.get("exit_batches") or []:
                order = str(event.get("order_id") or "")
                when = int(event.get("time_ms") or 0)
                key = (symbol, side, "order", order) if order else (symbol, side, "time", f"{trade['trade_id']}:{when}")
                if key in receipts:
                    when = max(when, receipts[key].time_ms)
                receipts[key] = ExitReceipt(trade["trade_id"], opened_ms, when)
                if details is not None:
                    details.setdefault(key, []).append(event)
            if not exits and not trade.get("exit_batches"):
                key = (symbol, side, "statement", trade["trade_id"])
                receipts[key] = ExitReceipt(
                    trade["trade_id"], opened_ms, trade["close_time_ms"]
                )
                if details is not None:
                    details[key] = [{
                        **(trade.get("exit_leg") or {}), "qty": trade.get("qty"), "contract_count": trade.get("contract_count"),
                        "action": "REDUCE" if trade.get("is_partial_close") else "CLOSE",
                        "gross_pnl_usd": trade.get("gross_pnl_usd"),
                    }]
        return receipts
    except Exception:
        logger.exception("Could not read %s settlements for Bark", adapter.meta.venue_id)
        return None


def _new_booked_exits(previous: ExitReceipts, current: ExitReceipts, policy: NotificationPolicy | None = None) -> list[ExitKey]:
    # A statement may acquire fill evidence later. Previously booked parts do not ring again.
    previous_trade_ids = {r.trade_id for r in previous.values()}
    previous_statements = {r.trade_id: r.time_ms for key, r in previous.items() if key[2] == "statement"}
    old_statement_times = {
        (key[0], key[1], r.opened_ms, r.time_ms)
        for key, r in previous.items() if key[2] == "statement" and r.opened_ms and r.time_ms
    }
    # Some venue statement IDs include their latest close time. Match an actual
    # exit at the old statement boundary before treating earlier fills as covered.
    for key, receipt in current.items():
        if (key[0], key[1], receipt.opened_ms, receipt.time_ms) in old_statement_times:
            previous_statements[receipt.trade_id] = max(
                previous_statements.get(receipt.trade_id, 0), receipt.time_ms
            )
    return [
        key for key, receipt in current.items()
        if key not in previous
        and (policy is None or policy.allows("account_close", at_ms=receipt.time_ms or None))
        and not (key[2] == "statement" and receipt.trade_id in previous_trade_ids)
        and not (receipt.trade_id in previous_statements and receipt.time_ms <= previous_statements[receipt.trade_id])
    ]


def _exit_detail(key: ExitKey, receipt: ExitReceipt, rows: list[dict]) -> str:
    symbol, side, _, _ = key
    actions = {r.get("action") for r in rows}
    action = "平仓" if "CLOSE" in actions else "减仓" if "REDUCE" in actions else "平仓成交"
    when = datetime.fromtimestamp(receipt.time_ms / 1000, BEIJING).strftime("%m-%d %H:%M:%S") if receipt.time_ms else ""
    parts = [f"{when} {symbol} {'多' if side == 'LONG' else '空'}仓{action}"]
    quantities = [r.get("qty") or r.get("contract_count") for r in rows]
    prices = [r.get("price") or r.get("avg_price") for r in rows]
    if all(q is not None and q > 0 for q in quantities):
        qty = sum(quantities)
        contracts = rows[0].get("qty_unit") == "contracts" or not rows[0].get("qty")
        parts.append(f"数量 {bark_number(qty)}{' 张' if contracts else ''}")
        if all(p is not None and p > 0 for p in prices):
            parts.append(f"均价 {bark_number(sum(q * p for q, p in zip(quantities, prices)) / qty)}")
    elif len(prices) == 1 and prices[0] and prices[0] > 0:
        parts.append(f"均价 {bark_number(prices[0])}")
    for label, amounts in (
        ("毛收益", [r.get("gross_pnl_usd") for r in rows]),
        ("平仓手续费", [r.get("fee_usd", r.get("gross_fee_usd")) if r.get("fee_known", True) else None for r in rows]),
    ):
        if all(v is not None for v in amounts):
            parts.append(f"{label} {bark_number(sum(amounts))} USD")
    return " · ".join(parts)


class BookedCloseAlerts:
    """Keep the settlement cursor and its pending batches in one account-scoped transaction."""

    def __init__(self, store: LedgerStore, account_id: str, settings: NotificationSettings) -> None:
        self.store = store
        self.scope = store.venue_scope(account_id)
        self.destination = bark_destination(settings)
        self.subscription = ""

    @staticmethod
    def reset_baseline(store: LedgerStore, account_id: str) -> None:
        with store.venue_scope(account_id).edit_kv_dict(PRIVATE_CLOSE_ALERTS_KEY) as state:
            state.pop("receipts", None)

    def prepare(self, adapter: BaseExchangeAdapter, scoped_store: AccountScopedStore, now_s: int) -> None:
        if not self.destination:
            return
        state = self.scope.get_kv(PRIVATE_CLOSE_ALERTS_KEY, {})
        if state.get("destination") == self.destination and "receipts" in state:
            self.subscription = state["subscription"]
            return
        # Seed before the adapter writes. First import has no prior history to compare.
        with self.store.read_connection():
            baseline = _booked_exits(adapter, scoped_store, now_s)
        with self.scope.edit_kv_dict(PRIVATE_CLOSE_ALERTS_KEY) as state:
            if self.destination != bark_destination(self.store.get_preferences().notifications):
                return
            if state.get("destination") != self.destination:
                state.clear()
                state.update(destination=self.destination, subscription=uuid4().hex, pending=[])
            if "receipts" not in state:
                state["receipts"] = None if baseline is None else [[*k, *r] for k, r in baseline.items()]
            self.subscription = state["subscription"]

    def observe(
        self, adapter: BaseExchangeAdapter, scoped_store: AccountScopedStore, now_s: int, account_title: str, equity: float
    ) -> None:
        if not self.subscription:
            return
        details: dict[ExitKey, list[dict]] = {}
        with self.store.read_connection():
            current = _booked_exits(adapter, scoped_store, now_s, details)
        if current is None:
            return
        with self.scope.edit_kv_dict(PRIVATE_CLOSE_ALERTS_KEY) as state:
            if self.subscription != state.get("subscription"):
                return
            saved = state.get("receipts")
            if saved is not None:
                previous = {tuple(row[:4]): ExitReceipt(*row[4:]) for row in saved}
                policy = self.store.get_preferences().notifications.policy
                fresh = _new_booked_exits(previous, current, policy) if policy.allows("account_close") else []
                if fresh:
                    fresh.sort(key=lambda key: current[key].time_ms, reverse=True)
                    summary = f"{account_title} 新增 {len(fresh)} 笔减仓或平仓入账记录，当前权益 {equity:.2f} USDT（北京时间）"
                    lines = (_exit_detail(k, current[k], details[k]) for k in fresh)
                    state["pending"].append({
                        "title": f"OpenTradeLedger · {account_title} 新平仓入账",
                        "body": with_order_details(summary, lines, len(fresh)),
                    })
                # A truncated response or an older concurrent sync cannot unbook an exit.
                current = {**previous, **current}
            state["receipts"] = [[*k, *r] for k, r in current.items()]

    async def deliver(self) -> None:
        if not self.destination:
            return
        while True:
            with self.scope.edit_kv_dict(PRIVATE_CLOSE_ALERTS_KEY) as state:
                if self.destination != state.get("destination") or not state["pending"]:
                    return
                batch = state["pending"][0]
                if batch.get("lease_until", 0) > time.time():
                    return
                claim = uuid4().hex
                batch.update(claim=claim, lease_until=time.time() + 60)
            acknowledged = False
            try:
                # Bound the entire request below the lease, including a slow streaming response.
                async with asyncio.timeout(30):
                    settings = self.store.get_preferences().notifications
                    if bark_destination(settings) != self.destination:
                        return
                    result = await dispatch_notification(settings, category="account_close", title=batch["title"], body=batch["body"])
                acknowledged = result["ok"] or result.get("skipped", False)
            except Exception:
                logger.exception("Could not deliver private Bark notification for %s", self.scope.venue_id)
            finally:
                with self.scope.edit_kv_dict(PRIVATE_CLOSE_ALERTS_KEY) as state:
                    queue = state.get("pending")
                    if queue and queue[0].get("claim") == claim:
                        if acknowledged:
                            queue.pop(0)
                        else:
                            queue[0].pop("claim", None)
                            queue[0].pop("lease_until", None)
            if not acknowledged:
                return
