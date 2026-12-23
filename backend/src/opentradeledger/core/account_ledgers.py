"""Resolve account ownership, archived trades and family receipts before aggregation."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from opentradeledger.adapters.base import BaseExchangeAdapter, VenueLedgerBundle
from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.adapters.stock_channels import promote_spot_stock_tokens_from_wallets
from opentradeledger.core.account_partition import (
    is_secondary_account_id,
    scope_journals_for_account,
    stamp_bundle_for_account,
)
from opentradeledger.core.perp_catalog import (
    collect_venue_perp_catalog,
    enrich_bundle_stock_perpetuals,
    merge_shared_perp_catalog,
)
from opentradeledger.core.rebate_evidence import annotate_rebate_recipients
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.subaccounts import consolidate_family_equity, owner_uid, verified_family_peers
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord

logger = logging.getLogger("opentradeledger.ledger")


@dataclass(repr=False)
class AccountLedgers:
    active_entries: list[tuple[BaseExchangeAdapter, VenueLedgerBundle]]
    dashboard_warnings: list[dict[str, Any]]
    evidence_warnings: set[str]
    isolated_build_errors: list[tuple[BaseExchangeAdapter, str, str]]
    creds_by_acct: dict[str, ExchangeCredentialRecord]
    configured_vids: set[str]
    account_targets: list[tuple[BaseExchangeAdapter, str]]
    has_live_data: bool


@dataclass(frozen=True, repr=False)
class AccountLedgerBuilder:
    """Resolve active and archived partitions once, then consolidate related accounts."""

    store: LedgerStore
    vault: CredentialVault
    registry: AdapterRegistry

    def iter_account_targets(
        self, vault_creds: list[ExchangeCredentialRecord],
    ) -> list[tuple[BaseExchangeAdapter, str]]:
        partitions = self.store.partition_accounts_by_adapter()
        targets: list[tuple[BaseExchangeAdapter, str]] = []
        for adapter in self.registry.iter_adapters():
            ad_id = adapter.meta.venue_id.lower()
            cand_ids: list[str] = [ad_id]
            for cred in vault_creds:
                cid = cred.venue_id.lower()
                if cred.effective_adapter_id == ad_id and cid not in cand_ids:
                    cand_ids.append(cid)
            for pid in partitions.get(ad_id, ()):
                if pid not in cand_ids:
                    cand_ids.append(pid)
            for acct_id in cand_ids:
                targets.append((adapter, acct_id))
        return targets

    def _apply_archived_trade_notes(
        self, adapter: BaseExchangeAdapter, archive_ids: list[str], bundle: VenueLedgerBundle,
        journals: dict[str, dict[str, Any]], current_journals: Mapping[str, Any],
        now_s: float, spot_prices: dict[str, float],
    ) -> None:
        """Show a corroborated archive note without rewriting its original journal key."""
        def trade_key(tr: dict[str, Any]) -> tuple[Any, ...]:
            return (
                tr.get("trade_id"), tr.get("symbol"), tr.get("side"), tr.get("open_time_ms"),
                tr.get("close_time_ms"), tr.get("qty"), tr.get("contract_count"),
                (tr.get("entry_leg") or {}).get("avg_price"), (tr.get("exit_leg") or {}).get("avg_price"),
            )

        eligible = {
            trade_key(tr): tr for tr in bundle.trades
            if tr.get("trade_id") and tr.get("symbol") and tr.get("close_time_ms")
            and tr["trade_id"] not in current_journals and not (tr.get("note") or tr.get("tags"))
        }
        if not eligible:
            return
        archive_notes: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
        for archive_id in archive_ids:
            scoped = scope_journals_for_account(journals, archive_id)
            if not scoped:
                continue
            try:
                archived = adapter.build_venue_ledger(
                    self.store.for_account(archive_id, adapter.meta.venue_id),
                    journals=scoped, now_s=now_s, global_spot_prices=spot_prices,
                )
            except Exception as exc:
                logger.warning("Could not read archived trades for %s: %s", archive_id, exc)
                continue
            for tr in archived.trades if archived else []:
                key = trade_key(tr)
                if key in eligible and (tr.get("note") or tr.get("tags")):
                    archive_notes[key].append(tr)
        for key, notes in archive_notes.items():
            if len(notes) == 1:
                eligible[key]["note"] = notes[0].get("note", "")
                eligible[key]["tags"] = list(notes[0].get("tags") or [])

    def build(self, journals: dict[str, dict[str, Any]], now_s: float) -> AccountLedgers:
        # 1. Gather cross-venue spot ticker fallback map uniformly across all active account partitions
        vault_creds = self.vault.list_decrypted()
        has_live_data = bool(vault_creds)
        creds_by_acct = {c.venue_id.lower(): c for c in vault_creds}
        candidate_targets: list[tuple[BaseExchangeAdapter, str]] = []
        active_accts_by_adapter: dict[str, list[tuple[BaseExchangeAdapter, str]]] = defaultdict(list)
        unattributed_archived_by_adapter: dict[str, list[tuple[BaseExchangeAdapter, str]]] = defaultdict(list)
        active_by_uid: dict[tuple[str, str], list[str]] = defaultdict(list)
        archived_uids: dict[str, tuple[str, str]] = {}

        for adapter, acct_id in self.iter_account_targets(vault_creds):
            ad_id = adapter.meta.venue_id.lower()
            scoped_check = self.store.for_account(acct_id, ad_id)
            try:
                has_data = bool(adapter.has_venue_data(scoped_check))
            except Exception:
                has_data = False
            has_live_data = has_live_data or has_data
            if acct_id in creds_by_acct and not creds_by_acct[acct_id].enabled:
                continue
            if is_secondary_account_id(acct_id) and bool(self.store.venue_scope(acct_id).get_kv("duplicate_uid_conflict")):
                continue
            candidate_targets.append((adapter, acct_id))
            credential = creds_by_acct.get(acct_id)
            if credential or has_data:
                uid = str(
                    (credential.remote_uid if credential else "")
                    or adapter.extract_cached_account_uid(scoped_check)
                    or ""
                ).strip().lower()
                if credential:
                    active_accts_by_adapter[ad_id].append((adapter, acct_id))
                    if uid:
                        active_by_uid[ad_id, uid].append(acct_id)
                elif uid:
                    archived_uids[acct_id] = (ad_id, uid)
                else:
                    unattributed_archived_by_adapter[ad_id].append((adapter, acct_id))

        dashboard_warnings: list[dict[str, Any]] = []
        suppressed_archived_ids: set[str] = set()
        journal_archives_by_owner: dict[str, list[str]] = defaultdict(list)
        for archive_id, uid_key in archived_uids.items():
            owners = active_by_uid.get(uid_key, [])
            if owners:
                suppressed_archived_ids.add(archive_id)
                if len(owners) == 1 and journals:
                    journal_archives_by_owner[owners[0]].append(archive_id)

        for ad_id, arch_list in unattributed_archived_by_adapter.items():
            active_fps_by_id: dict[str, set[str]] = {}
            for act_adapter, act_id in active_accts_by_adapter.get(ad_id, []):
                try:
                    active_fps_by_id[act_id] = act_adapter.extract_archive_record_fingerprints(
                        self.store.for_account(act_id, ad_id),
                        include_legacy_fallback=not is_secondary_account_id(act_id),
                    )
                except Exception:
                    continue
            if not active_accts_by_adapter.get(ad_id):
                continue
            for arch_adapter, arch_id in arch_list:
                try:
                    arch_fps = arch_adapter.extract_archive_record_fingerprints(
                        self.store.for_account(arch_id, ad_id),
                        include_legacy_fallback=not is_secondary_account_id(arch_id),
                    )
                except Exception:
                    arch_fps = set()
                matches = {}
                for aid, fps in active_fps_by_id.items():
                    shared = arch_fps & fps
                    if shared:
                        matches[aid] = shared
                if not matches and arch_adapter.meta.identity_mode not in ("probe", "sync_bound"):
                    continue
                suppressed_archived_ids.add(arch_id)
                if not matches:
                    label = self.store.venue_scope(arch_id).get_kv("account_label") or arch_id
                    en = f"Archived account {label} has no verified owner. Its history is kept and excluded from totals. Rebind the original account in Settings to verify its UID."
                    zh = f"封存账号「{label}」尚未确认归属，历史数据已保留，暂不计入汇总。请在设置中用原账户密钥重新绑定以确认 UID。"
                    dashboard_warnings.append({
                        "venue_id": arch_id,
                        "display_name": arch_adapter.meta.display_name,
                        "display_name_zh": arch_adapter.meta.display_name_zh,
                        "summary": en, "summary_zh": zh, "warnings": [en],
                    })
                if len(matches) == 1 and journals:
                    owner, shared = next(iter(matches.items()))
                    # A second distinct historical record corroborates ownership.
                    # The same record appearing in two streams is only one witness.
                    if len({fp.partition(":")[2] for fp in shared}) >= 2:
                        journal_archives_by_owner[owner].append(arch_id)

        account_targets: list[tuple[BaseExchangeAdapter, str]] = [
            (adapter, acct_id)
            for adapter, acct_id in candidate_targets
            if acct_id not in suppressed_archived_ids
        ]

        global_spot_prices: dict[str, float] = {}
        venue_perp_catalogs: dict[str, dict[str, str]] = {}
        for adapter, acct_id in account_targets:
            scoped_store = self.store.for_account(acct_id, adapter.meta.venue_id)
            try:
                spot_map = adapter.extract_spot_prices(scoped_store)
            except Exception as exc:
                logger.warning("Isolated spot price extraction error for %s: %s", acct_id, exc)
                spot_map = {}
            for sym, px in spot_map.items():
                if px > 0:
                    global_spot_prices.setdefault(sym, px)
            try:
                v_cat = collect_venue_perp_catalog(self.store.venue_scope(acct_id), adapter.meta.venue_id)
                if v_cat:
                    venue_perp_catalogs[acct_id] = v_cat
            except Exception as exc:
                logger.warning("Isolated perp catalog extraction error for %s: %s", acct_id, exc)
        shared_perp_catalog = merge_shared_perp_catalog(list(venue_perp_catalogs.values()))

        # 2. Compute each active account's self-contained ledger bundle independently
        family_peers = verified_family_peers(self.store, account_targets, creds_by_acct)
        peer_scopes = {
            (adapter.meta.venue_id, owner_uid(self.store, adapter, acct_id, creds_by_acct)): self.store.venue_scope(acct_id)
            for adapter, acct_id in account_targets
            if adapter.attach_peer_receipts and acct_id in creds_by_acct and family_peers.get(acct_id)
        }
        family_capital = {}
        capital_errors: dict[str, str] = {}
        family_receipts = {}
        evidence_warnings = set()
        ids_by_venue: dict[str, list[str]] = defaultdict(list)
        for adapter, acct_id in account_targets:
            ids_by_venue[adapter.meta.venue_id].append(acct_id)
        for adapter in self.registry.iter_adapters():
            account_ids = ids_by_venue.get(adapter.meta.venue_id, [])
            if account_ids:
                identities = {
                    key: (creds_by_acct[key].remote_uid, creds_by_acct[key].account_role)
                    if key in creds_by_acct else ("", "")
                    for key in account_ids
                }
                try:
                    capital = adapter.prepare_family_capital_context(self.store, identities)
                    family_capital.update({key: capital[key] for key in account_ids if key in capital})
                except Exception as exc:
                    # Do not count unverified internal transfers as new principal.
                    logger.warning("Family transfer evidence unavailable for %s: %s", adapter.meta.venue_id, type(exc).__name__)
                    capital_errors[adapter.meta.venue_id] = f"Family transfer evidence unavailable ({type(exc).__name__})"
                    continue
                try:
                    family_receipts.update(adapter.prepare_family_rebate_context(self.store, account_ids))
                except (ValueError, TypeError, ArithmeticError, KeyError) as exc:
                    logger.warning("Could not corroborate family rebate receipts for %s: %s", adapter.meta.venue_id, type(exc).__name__)
                    evidence_warnings.update(account_ids)

        raw_bundles: list[tuple[BaseExchangeAdapter, str, VenueLedgerBundle]] = []
        isolated_build_errors: list[tuple[BaseExchangeAdapter, str, str]] = []
        sibling_counts: dict[str, int] = defaultdict(int)
        for adapter, acct_id in account_targets:
            ad_id = adapter.meta.venue_id.lower()
            if ad_id in capital_errors:
                isolated_build_errors.append((adapter, acct_id, capital_errors[ad_id]))
                continue
            scoped_store = self.store.for_account(acct_id, adapter.meta.venue_id)
            scoped_store.family_peer_uids = family_peers.get(acct_id, set())
            scoped_store.family_rebate_context = family_receipts.get(acct_id, {})
            scoped_journals = scope_journals_for_account(journals, acct_id)
            try:
                if adapter.attach_peer_receipts and scoped_store.family_peer_uids:
                    scopes = [peer_scopes[(ad_id, uid)] for uid in scoped_store.family_peer_uids
                              if (ad_id, uid) in peer_scopes]
                    adapter.attach_peer_receipts(scoped_store, scopes)
                bundle = adapter.build_venue_ledger(
                    scoped_store,
                    journals=scoped_journals,
                    now_s=now_s,
                    global_spot_prices=global_spot_prices,
                    **({"family_capital": family_capital[acct_id]} if acct_id in family_capital else {}),
                )
            except Exception as exc:
                logger.warning("Isolated venue ledger build failure for %s: %s", acct_id, exc)
                isolated_build_errors.append(
                    (adapter, acct_id, f"Ledger computation failed ({type(exc).__name__}): {exc}")
                )
                continue
            if bundle is not None:
                archives = journal_archives_by_owner.get(acct_id)
                if archives:
                    self._apply_archived_trade_notes(
                        adapter, archives, bundle, journals, scoped_journals, now_s, global_spot_prices,
                    )
                raw_bundles.append((adapter, acct_id, bundle))
                sibling_counts[ad_id] += 1

        consolidate_family_equity(self.store, raw_bundles, creds_by_acct)
        ordinals: dict[str, int] = defaultdict(int)
        active_entries: list[tuple[BaseExchangeAdapter, VenueLedgerBundle]] = []
        for adapter, acct_id, bundle in raw_bundles:
            ad_id = adapter.meta.venue_id.lower()
            ordinals[ad_id] += 1
            cred_rec = creds_by_acct.get(acct_id)
            raw_sc = self.store.venue_scope(acct_id)
            scoped_for_uid = self.store.for_account(acct_id, ad_id)
            saved_uid = str(
                (cred_rec.remote_uid if cred_rec else "")
                or raw_sc.get_kv("account_uid")
                or adapter.extract_cached_account_uid(scoped_for_uid)
                or ""
            )
            saved_role = str((cred_rec.account_role if cred_rec else "") or raw_sc.get_kv("account_role") or "")
            saved_label = str((cred_rec.label if cred_rec else "") or raw_sc.get_kv("account_label") or "")
            try:
                annotate_rebate_recipients(ad_id, acct_id, saved_label, bundle, scoped_for_uid)
            except (ValueError, TypeError, ArithmeticError, KeyError) as exc:
                logger.warning("Incomplete rebate evidence for %s: %s", acct_id, type(exc).__name__)
                evidence_warnings.add(acct_id)
            promote_spot_stock_tokens_from_wallets(bundle, adapter_id=ad_id)
            enrich_bundle_stock_perpetuals(
                bundle,
                venue_name_en=adapter.meta.display_name,
                venue_name_zh=adapter.meta.display_name_zh or adapter.meta.display_name,
                venue_catalog=venue_perp_catalogs.get(acct_id),
                shared_catalog=shared_perp_catalog,
            )
            stamp_bundle_for_account(
                bundle,
                account_id=acct_id,
                meta=adapter.meta,
                cred=cred_rec,
                remote_uid=saved_uid,
                account_role=saved_role,
                custom_label=saved_label,
                sibling_count=sibling_counts[ad_id],
                ordinal=ordinals[ad_id],
                journals=journals,
            )
            active_entries.append((adapter, bundle))

        # Order exchange cards by descending equity, then descending principal, then venue_id
        active_entries.sort(
            key=lambda pair: (
                -float(pair[1].exchange_card.get("equity_usd") or 0.0),
                -float(pair[1].exchange_card.get("net_principal_usd") or 0.0),
                pair[1].venue_id,
            )
        )

        return AccountLedgers(
            active_entries=active_entries,
            dashboard_warnings=dashboard_warnings,
            evidence_warnings=evidence_warnings,
            isolated_build_errors=isolated_build_errors,
            creds_by_acct=creds_by_acct,
            configured_vids={c.venue_id.lower() for c in vault_creds if c.enabled},
            account_targets=account_targets,
            has_live_data=has_live_data or bool(raw_bundles),
        )
