from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.core.account_partition import (
    mask_uid,
    parse_adapter_id,
)
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.subaccounts import family_tree_links, family_view
from opentradeledger.core.sync_manager import SyncManager
from opentradeledger.core.venue_health import (
    VenueHealthTracker,
)
from opentradeledger.security.vault import (
    CredentialVault,
)


def register_account_list(
    *, app: FastAPI, store: LedgerStore, reg: AdapterRegistry, vault: CredentialVault,
    sync_manager: SyncManager, health_tracker: VenueHealthTracker,
) -> None:
    @app.get("/api/v1/exchanges")
    async def list_exchanges() -> dict[str, Any]:
        with store.read_connection():
            return build_exchange_list()

    def build_exchange_list() -> dict[str, Any]:
        credentials = {c.venue_id: c for c in vault.list_decrypted()}
        configured_list = [vault.mask_record(c) for c in credentials.values()]
        configured = {item["venue_id"]: item for item in configured_list}
        sched_venues = sync_manager.get_schedule_summary().get("venues") or {}
        health = health_tracker.get_all()
        partitions = store.partition_accounts_by_adapter()
        available = []
        error_count = 0
        for meta in reg.list_all():
            ad_id = meta.venue_id.lower()
            ad_obj = reg.get(ad_id)

            acct_ids: list[str] = [ad_id]
            for c_item in configured_list:
                cid = str(c_item.get("venue_id") or "").lower()
                if parse_adapter_id(cid) == ad_id and cid not in acct_ids:
                    acct_ids.append(cid)
            for pid in partitions.get(ad_id, ()):
                if pid not in acct_ids:
                    acct_ids.append(pid)

            accounts_out: list[dict[str, Any]] = []
            family_snapshots = {}
            owner_uids = {}
            for acct_id in acct_ids:
                c_item = configured.get(acct_id)
                is_c = c_item is not None
                is_en = bool(c_item.get("enabled", True)) if c_item else True
                has_d = bool(ad_obj and ad_obj.has_venue_data(store.for_account(acct_id, ad_id)))
                if not is_c and not has_d:
                    continue
                h_st = health_tracker.resolve_state(
                    acct_id,
                    configured=is_c,
                    enabled=is_en,
                    poll_state=sched_venues.get(acct_id),
                    health=health,
                )
                if not is_c and has_d:
                    h_st = {**h_st, "status": "archived"}
                if is_c and is_en and h_st.get("status") == "error":
                    error_count += 1
                raw_sc = store.venue_scope(acct_id)
                cached_uid_raw = (
                    ad_obj.extract_cached_account_uid(store.for_account(acct_id, ad_id))
                    if ad_obj is not None
                    else str(raw_sc.get_kv("account_uid") or "")
                )
                saved_uid = str((c_item.get("masked_uid") if c_item else "") or mask_uid(cached_uid_raw))
                saved_role = str((c_item.get("account_role") if c_item else "") or raw_sc.get_kv("account_role") or "")
                saved_label = str((c_item.get("label") if c_item else "") or raw_sc.get_kv("account_label") or "")
                eff_c_item = (
                    {**c_item, "masked_uid": saved_uid, "account_role": saved_role}
                    if c_item is not None
                    else None
                )
                credential = credentials.get(acct_id)
                owner_uids[acct_id] = str((credential.remote_uid if credential else "") or cached_uid_raw or "")
                snapshot = raw_sc.get_kv(f"{ad_id}_subaccounts") or {}
                if snapshot:
                    family_snapshots[acct_id] = snapshot
                accounts_out.append(
                    {
                        "account_id": acct_id,
                        "adapter_id": ad_id,
                        "label": saved_label,
                        "configured": is_c,
                        "has_archived_data": has_d,
                        "masked_uid": saved_uid,
                        "account_role": saved_role,
                        "credential": eff_c_item,
                        "poll_state": sched_venues.get(acct_id),
                        "health": h_st,
                    }
                )

            connected_uids = {
                uid.casefold() for account_id, uid in owner_uids.items()
                if uid and account_id in credentials and credentials[account_id].enabled
            }
            links = family_tree_links(family_snapshots, owner_uids)
            for account in accounts_out:
                acct_id = account["account_id"]
                if acct_id in family_snapshots:
                    family = family_view(store.venue_scope(acct_id), connected_uids, ad_id,
                                         meta=family_snapshots[acct_id], links=links.get(acct_id, {}))
                    if family:
                        account["subaccounts"] = family
                        if ad_obj and ad_obj.subaccounts_alias:
                            account[ad_obj.subaccounts_alias] = family

            primary_acct = next((a for a in accounts_out if a["configured"]), accounts_out[0] if accounts_out else None)
            if primary_acct is not None:
                is_conf = bool(primary_acct["configured"])
                has_data = bool(primary_acct["has_archived_data"])
                cred_item = primary_acct["credential"]
                poll_st = primary_acct["poll_state"]
                h_state = primary_acct["health"]
            else:
                is_conf = False
                has_data = False
                cred_item = None
                poll_st = None
                h_state = health_tracker.resolve_state(ad_id, configured=False, enabled=True)

            entry = meta.model_dump()
            entry["configured"] = is_conf
            entry["has_archived_data"] = has_data
            entry["credential"] = cred_item
            entry["poll_state"] = poll_st
            entry["health"] = h_state
            entry["accounts"] = accounts_out
            available.append(entry)
        return {
            "adapters": available,
            "configured": configured_list,
            "error_count": error_count,
        }
