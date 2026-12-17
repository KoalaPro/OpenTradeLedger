"""Synchronize one exchange, keeping related accounts in credential order."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from opentradeledger.adapters.base import BaseExchangeAdapter
from opentradeledger.core.account_partition import AccountIdentityError, is_secondary_account_id, mask_uid
from opentradeledger.core.booked_close_alerts import BookedCloseAlerts
from opentradeledger.core.notifier import bark_destination
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.sync_schedule import should_sync_venue, update_venue_schedule
from opentradeledger.core.venue_health import VenueHealthTracker
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord

logger = logging.getLogger("opentradeledger.sync")


@dataclass(frozen=True, repr=False)
class ExchangeSync:
    store: LedgerStore
    vault: CredentialVault
    health_tracker: VenueHealthTracker
    _maybe_notify: Callable[..., Awaitable[None]]

    async def run(
        self,
        adapter: BaseExchangeAdapter,
        credentials: list[ExchangeCredentialRecord],
        schedule: dict[str, Any],
        *,
        target_vid: str | None,
        force_all: bool,
        now_s: int,
        base_iv: int,
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        adapter_id = adapter.meta.venue_id
        results: dict[str, dict[str, Any]] = {}
        updated: set[str] = set()
        # A targeted sync still needs all siblings for UID ownership and priority.
        priority_order = {
            c.venue_id.lower(): (1 if is_secondary_account_id(c.venue_id.lower()) else 0, idx)
            for idx, c in enumerate(credentials)
        }
        for cred in credentials:
            acct_id = cred.venue_id.lower()
            if not cred.enabled or (target_vid and target_vid not in {acct_id, adapter_id}):
                continue
            notification_settings = self.store.get_preferences().notifications
            close_alerts = BookedCloseAlerts(self.store, acct_id, notification_settings)
            force_this = force_all or (target_vid in {acct_id, adapter_id})
            if not should_sync_venue(schedule, acct_id, now_s=now_s, force_run=force_this):
                st = schedule.get(acct_id) or {}
                results[acct_id] = {
                    "ok": True,
                    "mode": "skipped_idle_backoff",
                    "stage": int(st.get("stage") or 0),
                    "interval_sec": int(st.get("interval_sec") or base_iv),
                    "next_due_sec": int(st.get("next_due_sec") or 0),
                }
                await close_alerts.deliver()
                continue

            prev_entry = schedule.get(acct_id) if isinstance(schedule.get(acct_id), dict) else {}
            sched_fp_before = tuple(int(x) for x in (prev_entry.get("fingerprint") or []))
            scoped_store = self.store.for_account(acct_id, adapter_id)
            close_alerts.prepare(adapter, scoped_store, now_s)
            client: Any = None
            try:
                client = adapter.create_client(cred)
                outcome = await adapter.sync_with_subaccounts(
                    client,
                    scoped_store,
                    now_s=now_s,
                    force_full=force_this,
                    identity={"remote_uid": cred.remote_uid, "account_role": cred.account_role},
                )
                if outcome.mode == "custom_noop":
                    await adapter.test_connection(cred)
                raw_scope = self.store.venue_scope(acct_id)
                kv_uid = str(
                    raw_scope.get_kv("account_uid")
                    or adapter.extract_cached_account_uid(scoped_store)
                    or ""
                ).strip()
                kv_role = str(raw_scope.get_kv("account_role") or "").strip()
                probed_uid = kv_uid
                probed_role = kv_role
                known_uid = str(cred.remote_uid or kv_uid or "").strip()
                synced_role = adapter.synced_account_role(raw_scope, known_uid, now_s)
                need_uid = not known_uid
                need_role = not (synced_role or cred.account_role or kv_role) and not raw_scope.get_kv("identity_backfilled_v1")
                if need_uid or need_role:
                    info = await adapter.probe_identity(cred)
                    if isinstance(info, dict):
                        probed_uid = str(info.get("remote_uid") or probed_uid or "").strip()
                        probed_role = str(info.get("account_role") or probed_role or "").strip()
                eff_uid = str(cred.remote_uid or probed_uid or "").strip()
                eff_role = str(synced_role or cred.account_role or probed_role or "").strip()

                duplicate_owner = None
                if eff_uid:
                    my_prio = priority_order.get(acct_id, (1, 9999))
                    for other_c in self.vault.list_decrypted():
                        other_acct = other_c.venue_id.lower()
                        if other_acct == acct_id or other_c.effective_adapter_id != adapter_id or not other_c.enabled:
                            continue
                        other_uid = str(
                            other_c.remote_uid
                            or adapter.extract_cached_account_uid(self.store.for_account(other_acct, adapter_id))
                            or ""
                        ).strip()
                        if not other_uid or other_uid.lower() != eff_uid.lower():
                            continue
                        other_prio = priority_order.get(other_acct, (1, 9999))
                        if other_prio < my_prio:
                            duplicate_owner = other_c
                            break
                        if my_prio < other_prio and is_secondary_account_id(other_acct):
                            other_sc = self.store.venue_scope(other_acct)
                            other_sc.set_kv("duplicate_uid_conflict", True)
                            dup_err = AccountIdentityError(
                                "DUPLICATE_ACCOUNT_UID",
                                masked_uid=mask_uid(eff_uid),
                                existing_label=cred.label or acct_id,
                                exchange_name=adapter.meta.display_name,
                                exchange_name_zh=adapter.meta.display_name_zh,
                            )
                            o_err_state = self.health_tracker.record_error(other_acct, dup_err)
                            if other_acct in results:
                                results[other_acct] = {
                                    "ok": False,
                                    "error": o_err_state["error_reason"],
                                    "error_zh": o_err_state["error_reason_zh"],
                                    "error_code": o_err_state["error_code"],
                                    "raw_error": o_err_state["raw_error"],
                                }

                if duplicate_owner is not None:
                    raw_scope.set_kv("duplicate_uid_conflict", True)
                    dup_exc = AccountIdentityError(
                        "DUPLICATE_ACCOUNT_UID",
                        masked_uid=mask_uid(eff_uid),
                        existing_label=duplicate_owner.label or duplicate_owner.venue_id,
                        exchange_name=adapter.meta.display_name,
                        exchange_name_zh=adapter.meta.display_name_zh,
                    )
                    err_state = self.health_tracker.record_error(acct_id, dup_exc)
                    results[acct_id] = {
                        "ok": False,
                        "error": err_state["error_reason"],
                        "error_zh": err_state["error_reason_zh"],
                        "error_code": err_state["error_code"],
                        "raw_error": err_state["raw_error"],
                    }
                    continue

                if raw_scope.get_kv("duplicate_uid_conflict"):
                    raw_scope.set_kv("duplicate_uid_conflict", False)
                if eff_uid and not raw_scope.get_kv("identity_backfilled_v1"):
                    raw_scope.set_kv("identity_backfilled_v1", True)
                if eff_uid and eff_uid != str(raw_scope.get_kv("account_uid") or "").strip():
                    raw_scope.set_kv("account_uid", eff_uid)
                if eff_role and eff_role != kv_role:
                    raw_scope.set_kv("account_role", eff_role)
                if cred.label and cred.label != raw_scope.get_kv("account_label"):
                    raw_scope.set_kv("account_label", cred.label)
                if (eff_uid and eff_uid != cred.remote_uid) or (eff_role and eff_role != cred.account_role):
                    self.vault.upsert(
                        cred.model_copy(update={"remote_uid": eff_uid, "account_role": eff_role})
                    )
                acct_title = cred.label or acct_id.upper()
                close_alerts.observe(adapter, scoped_store, now_s, acct_title, outcome.equity_usd)
                eff_fp_before = outcome.fp_before if outcome.fp_before else (sched_fp_before or outcome.fp_after)
                sched = update_venue_schedule(
                    schedule,
                    acct_id,
                    now_s=now_s,
                    equity_usd=outcome.equity_usd,
                    has_open_activity=outcome.has_open_activity,
                    fp_before=eff_fp_before,
                    fp_after=outcome.fp_after,
                    base_interval_sec=base_iv,
                )
                res_row: dict[str, Any] = {
                    "ok": True,
                    "mode": outcome.mode,
                    "equity_usd": round(outcome.equity_usd, 2),
                    "poll_mode": sched["mode"],
                    "interval_sec": sched["interval_sec"],
                    "stage": sched["stage"],
                }
                if outcome.warnings:
                    res_row["warnings"] = list(outcome.warnings)
                results[acct_id] = res_row
                self.health_tracker.record_success(acct_id, warnings=outcome.warnings)
                updated.add(acct_id)
            except Exception as exc:
                diag, should_alert = self.health_tracker.record_sync_error(
                    acct_id, exc, poll_state=prev_entry, forced=force_this,
                )
                logger.warning("Sync failed for %s: %s", acct_id, diag["raw"])
                results[acct_id] = {
                    "ok": False,
                    "error": diag["reason"],
                    "error_zh": diag["reason_zh"],
                    "error_code": diag["code"],
                    "raw_error": diag["raw"],
                }
                if should_alert and bark_destination(self.store.get_preferences().notifications) == close_alerts.destination:
                    acct_title = cred.label or acct_id.upper()
                    await self._maybe_notify(
                        title=f"OpenTradeLedger · {acct_title} 同步异常",
                        body=diag["reason_zh"] or diag["reason"],
                    )
            finally:
                if client is not None and hasattr(client, "aclose"):
                    try:
                        await client.aclose()
                    except Exception:
                        pass
            await close_alerts.deliver()
        return results, updated
