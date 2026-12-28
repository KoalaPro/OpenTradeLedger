"""Venue-agnostic ledger aggregation service: aggregates standardized `VenueLedgerBundle`s across all active adapters."""

from __future__ import annotations

import logging
import copy
import threading
import time
from collections import OrderedDict, defaultdict
from decimal import Decimal
from typing import Any

from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.adapters.stock_flows import ordered_stock_flows, unique_stock_flows
from opentradeledger.config import UserPreferences
from opentradeledger.core.account_ledgers import AccountLedgerBuilder
from opentradeledger.core.account_partition import (
    format_account_display_names,
    mask_uid,
    stamp_fee_row_for_account,
)
from opentradeledger.core.ai_reviewer import reconcile_review_transmission
from opentradeledger.core.dashboard_labels import (
    _collect_venue_warnings,
    _format_numbered_reconcile_items,
    _summarize_venue_warnings,
)
from opentradeledger.core.dashboard_metrics import (
    build_calendar,
    build_equity_curve,
    build_symbol_attribution,
    date_matches_range,
)
from opentradeledger.core.dashboard_summary import (
    equity_breakdown,
    goal_progress,
    review_for_range,
    trade_summary,
)
from opentradeledger.core.demo_provider import build_demo_dashboard
from opentradeledger.core.rebate_audit import audit_rebates
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_primitives import dec, f2, fmt_bj
from opentradeledger.security.vault import CredentialVault

logger = logging.getLogger("opentradeledger.ledger")


def _set_receipt_account_label(row, names):
    labels = names.get(row.get("recipient_account_id"))
    if labels:
        row["recipient_label"] = labels[0]
        if labels[1] != labels[0]:
            row["recipient_label_en"] = labels[1]


def _trade_matches_range(close_time_ms: int, close_date: str, range_key: str, now_s: float) -> bool:
    rk = (range_key or "all").strip().lower()
    if rk == "all" or not rk:
        return True
    if rk == "7d":
        return close_time_ms >= int((now_s - 7 * 86400) * 1000)
    if rk == "30d":
        return close_time_ms >= int((now_s - 30 * 86400) * 1000)
    if len(rk) == 7 and rk[4] == "-" and rk[:4].isdigit() and rk[5:].isdigit():
        return (close_date or "").startswith(rk)
    return True


class LedgerService:
    """Produces unified dashboard payloads by aggregating independent `BaseExchangeAdapter` modules."""

    def __init__(
        self,
        store: LedgerStore,
        vault: CredentialVault,
        registry: AdapterRegistry,
        *,
        default_demo_mode: bool = False,
    ) -> None:
        self.store = store
        self.vault = vault
        self.registry = registry
        saved_demo = self.store.get_meta("demo_mode_override", None)
        self.demo_mode = bool(saved_demo) if isinstance(saved_demo, bool) else default_demo_mode
        self.syncing = False
        self.last_sync_ms = 0
        self._dash_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._dash_cache_lock = threading.Lock()
        self._dash_cache_max = 16

    def set_demo_mode(self, enabled: bool) -> None:
        self.demo_mode = bool(enabled)
        self.store.set_meta("demo_mode_override", self.demo_mode)

    def has_live_data(self) -> bool:
        vault_creds = self.vault.list_decrypted()
        if vault_creds:
            return True
        return any(
            adapter.has_venue_data(self.store.for_account(acct_id, adapter.meta.venue_id))
            for adapter, acct_id in AccountLedgerBuilder(self.store, self.vault, self.registry).iter_account_targets(vault_creds)
        )

    def is_demo_active(self) -> bool:
        return self.demo_mode

    def get_preferences(self) -> UserPreferences:
        return self.store.get_preferences()

    def update_preferences(self, patch: dict[str, Any]) -> UserPreferences:
        current = self.store.get_preferences().model_dump()
        for key, value in patch.items():
            if key in {"modules", "notifications"} and isinstance(value, dict):
                current[key] = {**current.get(key, {}), **value}
            elif key in current:
                current[key] = value
        updated = UserPreferences.model_validate(current)
        return self.store.save_preferences(updated)

    def save_journal(self, trade_id: str, tags: list[str], note: str) -> None:
        self.store.save_journal(trade_id, tags, note, demo_mode=self.is_demo_active())

    def get_dashboard(
        self,
        *,
        range_key: str = "all",
        venue_filter: str = "ALL",
        symbol_filter: str = "ALL",
        force_demo: bool | None = None,
    ) -> dict[str, Any]:
        use_demo = force_demo if force_demo is not None else self.is_demo_active()
        if not use_demo:
            rk_norm = (range_key or "all").strip().lower()
            vf_norm = (venue_filter or "ALL").strip().lower()
            sf_norm = (symbol_filter or "ALL").strip().upper()
            now_s = time.time()
            time_bucket = int(now_s // 60) if rk_norm in ("7d", "30d") else fmt_bj(now_s, "%Y-%m-%d")
            adapter_sig = tuple(
                (a.meta.venue_id, tuple((k, id(v)) for k, v in vars(a).items()))
                for a in self.registry.iter_adapters()
            )
            cache_key = (
                self.store.state_revision(),
                self.vault.accounts_revision(),
                adapter_sig,
                bool(self.demo_mode),
                bool(self.syncing),
                int(self.last_sync_ms),
                rk_norm,
                vf_norm,
                sf_norm,
                time_bucket,
            )
            with self._dash_cache_lock:
                cached = self._dash_cache.get(cache_key)
                if cached is not None:
                    self._dash_cache.move_to_end(cache_key)
                    return copy.deepcopy(cached)
        else:
            cache_key = None

        prefs = self.get_preferences()
        journals = self.store.load_journals(demo_mode=use_demo)
        latest_ai = self.store.load_latest_ai_review(range_key, demo_mode=use_demo)
        if latest_ai is not None:
            latest_ai = reconcile_review_transmission(latest_ai)
        if use_demo:
            payload = build_demo_dashboard(
                range_key=range_key,
                venue_filter=venue_filter,
                symbol_filter=symbol_filter,
                prefs=prefs,
                journals=journals,
                latest_ai_review=latest_ai,
            )
            payload["explicit_demo_mode"] = bool(self.demo_mode)
            payload["has_live_data"] = self.has_live_data()
            return payload
        with self.store.read_connection():
            live_payload = self._build_live_dashboard(
                range_key=range_key,
                venue_filter=venue_filter,
                symbol_filter=symbol_filter,
                prefs=prefs,
                journals=journals,
                latest_ai_review=latest_ai,
            )
        live_payload["explicit_demo_mode"] = bool(self.demo_mode)
        if cache_key is not None:
            with self._dash_cache_lock:
                self._dash_cache[cache_key] = copy.deepcopy(live_payload)
                self._dash_cache.move_to_end(cache_key)
                while len(self._dash_cache) > self._dash_cache_max:
                    self._dash_cache.popitem(last=False)
        return live_payload

    def _build_live_dashboard(
        self,
        *,
        range_key: str,
        venue_filter: str,
        symbol_filter: str,
        prefs: UserPreferences,
        journals: dict[str, dict[str, Any]],
        latest_ai_review: dict[str, Any] | None,
    ) -> dict[str, Any]:
        now_s = time.time()
        today_bj_str = fmt_bj(now_s, "%Y-%m-%d")
        rk_norm = (range_key or "all").strip().lower()
        vf_norm = (venue_filter or "ALL").strip().lower()
        sf_norm = (symbol_filter or "ALL").strip().upper()

        cutoff_sec = 0.0
        if rk_norm == "7d":
            cutoff_sec = now_s - 7 * 86400
        elif rk_norm == "30d":
            cutoff_sec = now_s - 30 * 86400
        cutoff_day_bj = fmt_bj(cutoff_sec, "%Y-%m-%d") if cutoff_sec > 0 else ""

        accounts = AccountLedgerBuilder(self.store, self.vault, self.registry).build(journals, now_s)
        active_entries = accounts.active_entries
        rebate_audit = audit_rebates(active_entries, vf_norm, accounts.evidence_warnings)
        dashboard_warnings = accounts.dashboard_warnings
        isolated_build_errors = accounts.isolated_build_errors
        venue_health_map = self.store.get_meta("venue_health", {})
        if not isinstance(venue_health_map, dict):
            venue_health_map = {}
        configured_vids = accounts.configured_vids

        exchanges: list[dict[str, Any]] = []
        all_open_positions: list[dict[str, Any]] = []
        spot_wallet_balances: list[dict[str, Any]] = []
        spot_holdings: list[dict[str, Any]] = []
        fee_matrix: list[dict[str, Any]] = []
        all_trades_unfiltered: list[dict[str, Any]] = []
        venue_scoped_all_time_trades: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        unassigned_rebate_receipts = []
        recipient_labels = {
            b.venue_id: (b.exchange_card["display_name_zh"], b.exchange_card["display_name"]) for _, b in active_entries
        }

        copy_platforms: list[dict[str, Any]] = []
        custody_copy_equity = Decimal("0")
        copy_transfers: list[dict[str, Any]] = []
        copy_rebates: list[dict[str, Any]] = []
        total_copy_invested = Decimal("0")
        total_copy_equity = Decimal("0")
        total_copy_book = Decimal("0")
        total_copy_reb = Decimal("0")
        total_copy_comb = Decimal("0")

        stock_holdings: list[dict[str, Any]] = []
        stock_cash_ledger: list[dict[str, Any]] = []
        stock_perpetuals: list[dict[str, Any]] = []
        stock_venue_fee_rates: list[dict[str, Any]] = []
        total_stocks_eq = Decimal("0")
        total_stocks_upnl = Decimal("0")
        total_stocks_fees = Decimal("0")
        total_stocks_rebates = Decimal("0")
        total_stocks_rebate_count = 0
        native_stock_fees: dict[str, Decimal] = defaultdict(Decimal)

        range_trades_by_vid: dict[str, list[dict[str, Any]]] = {}

        for adapter, bundle in active_entries:
            vid = bundle.venue_id
            vh = venue_health_map.get(vid) if isinstance(venue_health_map.get(vid), dict) else {}
            is_conf = vid in configured_vids
            is_err = is_conf and (vh.get("status") == "error")
            raw_sc = self.store.venue_scope(vid)
            w_list = _collect_venue_warnings(raw_sc, vh)
            if vid in accounts.evidence_warnings:
                dashboard_warnings.append({
                    "venue_id": vid, "display_name": bundle.exchange_card["display_name"],
                    "display_name_zh": bundle.exchange_card["display_name_zh"],
                    "summary": "Some rebate receipts could not be verified.",
                    "summary_zh": "部分返佣流水缺少可核对的信息。", "warnings": ["rebate_receipts"],
                })

            ex_card = dict(bundle.exchange_card)
            ex_card["connected"] = is_conf and (not is_err)
            ex_card["health_status"] = (
                "archived" if not is_conf else ("error" if is_err else "connected")
            )
            ex_card["error_reason"] = str(vh.get("error_reason") or "") if is_err else ""
            ex_card["error_reason_zh"] = str(vh.get("error_reason_zh") or "") if is_err else ""
            ex_card["warnings"] = w_list

            if w_list:
                sum_en, sum_zh = _summarize_venue_warnings(w_list, adapter.sync_warning_labels)
                dashboard_warnings.append(
                    {
                        "venue_id": vid,
                        "display_name": str(ex_card.get("display_name") or adapter.meta.display_name),
                        "display_name_zh": str(
                            ex_card.get("display_name_zh") or adapter.meta.display_name_zh or adapter.meta.display_name
                        ),
                        "warnings": w_list,
                        "summary": sum_en,
                        "summary_zh": sum_zh,
                    }
                )

            all_open_positions.extend(bundle.open_positions)
            spot_holdings.extend(bundle.spot_holdings)
            spot_wallet_balances.extend(bundle.spot_wallet_balances or bundle.spot_holdings)

            if vf_norm in ("all", vid) and sf_norm in ("ALL", ""):
                for receipt in bundle.fee_context.get("unassigned_rebate_receipts", []):
                    timestamp = receipt["time_ms"]
                    if _trade_matches_range(timestamp, fmt_bj(timestamp / 1000, "%Y-%m-%d"), rk_norm, now_s):
                        row = dict(receipt)
                        _set_receipt_account_label(row, recipient_labels)
                        unassigned_rebate_receipts.append(row)

            # Trades & range filtering
            v_range_trades: list[dict[str, Any]] = []
            v_range_sym_trades: list[dict[str, Any]] = []
            for tr in bundle.trades:
                for origin in tr.get("rebate_attributions", []):
                    _set_receipt_account_label(origin, recipient_labels)
                all_trades_unfiltered.append(tr)
                if vf_norm in ("all", vid):
                    venue_scoped_all_time_trades.append(tr)
                in_range = _trade_matches_range(tr["close_time_ms"], tr["close_date"], rk_norm, now_s)
                if in_range:
                    v_range_trades.append(tr)
                    if sf_norm in ("ALL", "", str(tr["symbol"]).upper()):
                        v_range_sym_trades.append(tr)
                        if vf_norm in ("all", vid):
                            trades.append(tr)

            range_trades_by_vid[vid] = v_range_trades
            if rk_norm != "all" and vf_norm == "all" and sf_norm in ("ALL", ""):
                ex_card["trade_count"] = len(v_range_trades)
            exchanges.append(ex_card)

            try:
                raw_fee_row = adapter.build_fee_matrix_row(bundle, v_range_sym_trades)
            except Exception as exc:
                logger.warning("Isolated fee matrix build error for %s: %s", vid, exc)
                raw_fee_row = None
            fee_row = stamp_fee_row_for_account(raw_fee_row, bundle)
            if fee_row is not None:
                fee_row["total_fee_known"] = not ex_card.get("trade_history_incomplete") and all(t.get("total_fee_known", True) for t in v_range_sym_trades)
                fee_row["pending_rebate_usd"] = f2(sum(dec(t.get("pending_rebate_usd")) for t in v_range_sym_trades), 8)
                fee_matrix.append(fee_row)

            # Copy Trading aggregation
            if bundle.copy_trading.has_copy_trading:
                custody_copy_equity += dec(bundle.copy_trading.active_equity_usd)
            ct = bundle.copy_statement or bundle.copy_trading
            if ct.has_copy_trading:
                total_copy_invested += dec(ct.invested_usd)
                total_copy_equity += dec(ct.active_equity_usd)
                total_copy_book += dec(ct.book_pnl_usd)
                total_copy_reb += dec(ct.rebate_usd)
                total_copy_comb += dec(ct.combined_pnl_usd)
                if ct.platform is not None:
                    copy_platforms.append(ct.platform)
                copy_transfers.extend(ct.transfers)
                copy_rebates.extend(ct.rebates)

            # Stocks & Commodities aggregation
            st = bundle.stocks
            total_stocks_eq += dec(st.equity_usd)
            total_stocks_upnl += dec(st.unrealized_pnl_usd)
            total_stocks_fees += dec(st.non_perp_fees_usd)
            total_stocks_rebates += dec(st.stock_rebates_usd)
            total_stocks_rebate_count += int(st.stock_rebate_count or 0)
            for currency, fee in st.non_perp_fee_unconverted.items():
                native_stock_fees[currency] += dec(fee)
            stock_holdings.extend(st.holdings)
            stock_cash_ledger.extend(unique_stock_flows(st.cash_ledger))
            stock_perpetuals.extend(st.perpetuals)
            if st.venue_fee_rate is not None:
                stock_venue_fee_rates.append(st.venue_fee_rate)

        for err_adapter, err_vid, err_msg in isolated_build_errors:
            err_sc = self.store.venue_scope(err_vid)
            err_vh = venue_health_map.get(err_vid) if isinstance(venue_health_map.get(err_vid), dict) else {}
            err_cred = accounts.creds_by_acct.get(err_vid)
            err_uid = str((err_cred.remote_uid if err_cred else "") or err_sc.get_kv("account_uid") or "")
            err_role = str((err_cred.account_role if err_cred else "") or err_sc.get_kv("account_role") or "")
            err_lbl = str((err_cred.label if err_cred else "") or err_sc.get_kv("account_label") or "")
            disp_en_err, disp_zh_err = format_account_display_names(
                account_id=err_vid,
                meta=err_adapter.meta,
                custom_label=err_lbl,
                account_role=err_role,
                masked_uid=mask_uid(err_uid),
                sibling_count=1,
                ordinal=1,
            )
            err_w_list = _collect_venue_warnings(err_sc, err_vh, extra_errors=[err_msg])
            sum_en_err, sum_zh_err = _summarize_venue_warnings(err_w_list, err_adapter.sync_warning_labels)
            dashboard_warnings.append(
                {
                    "venue_id": err_vid,
                    "display_name": disp_en_err,
                    "display_name_zh": disp_zh_err,
                    "warnings": err_w_list,
                    "summary": sum_en_err,
                    "summary_zh": sum_zh_err,
                }
            )

        spot_holdings.sort(key=lambda x: float(x.get("market_value_usd") or 0.0), reverse=True)
        trades.sort(key=lambda t: (t["close_time_ms"], t["open_time_ms"], t["trade_id"]), reverse=True)
        copy_transfers.sort(key=lambda x: int(x.get("time_sec") or 0), reverse=True)
        copy_rebates.sort(key=lambda x: int(x.get("time_sec") or 0), reverse=True)

        open_positions = [
            p
            for p in all_open_positions
            if (vf_norm == "all" or str(p["venue_id"]).lower() == vf_norm)
            and (sf_norm in ("ALL", "") or str(p["symbol"]).upper() == sf_norm)
        ]

        # 3. Whole-account totals & closed-loop reconciliation (`0.00` residual)
        total_equity = round(sum(float(ex["equity_usd"]) for ex in exchanges), 2)
        recorded_buys = [dec(ex["fiat_buy_usd"]) for ex in exchanges if ex.get("fiat_buy_usd") is not None]
        total_fiat_buys = f2(sum(recorded_buys), 2) if recorded_buys else None
        accounted_ids = {ex["venue_id"] for ex in exchanges}
        missing_accounts = {vid for _, vid in accounts.account_targets if vid in configured_vids} - accounted_ids
        missing_accounts.update(vid for _, vid, _ in isolated_build_errors)
        partial_fiat = any(ex.get("fiat_buy_incomplete") for ex in exchanges) or any(
            adapter.reports_fiat_buys and vid in missing_accounts for adapter, vid in accounts.account_targets
        )
        incomplete_trade_accounts = missing_accounts | {
            ex["venue_id"] for ex in exchanges if ex.get("trade_history_incomplete")
        }
        trade_history_complete = not incomplete_trade_accounts if vf_norm == "all" else vf_norm not in incomplete_trade_accounts
        partial_principal = bool(missing_accounts) or any(ex.get("net_principal_incomplete") for ex in exchanges)
        total_principal = round(sum(float(ex["net_principal_usd"]) for ex in exchanges), 2)
        whole_net = round(sum(float(ex["net_pnl_usd"]) for ex in exchanges), 2)

        raw_reconcile_all = [s for _, b in active_entries for s in b.reconcile_streams]
        reconcile_items = _format_numbered_reconcile_items(raw_reconcile_all, target_total_2dp=whole_net)

        # 4. Calendar days (all-time whole-account daily PnL across all active venues)
        calendar_days, today_delta = build_calendar(active_entries, all_trades_unfiltered, today_bj_str)

        # 5. Equity curve & drawdown (strictly honoring BOTH `venue_filter` and `symbol_filter`!)
        range_comp_by_vid: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

        # Compute whole-account range_whole_net across all active venues for `summary.range_whole_net_pnl_usd`
        range_all_venues_cum = Decimal("0")
        for _, b in active_entries:
            for d_k, v_dec in b.daily_pnl.items():
                if date_matches_range(d_k, rk_norm, cutoff_day_bj):
                    range_all_venues_cum += v_dec
                    for ck, cv in (b.daily_components.get(d_k) or {}).items():
                        range_comp_by_vid[b.venue_id][ck] += cv

        equity_curve, max_dd_dec = build_equity_curve(
            active_entries, venue_scoped_all_time_trades, sf_norm=sf_norm, vf_norm=vf_norm,
            rk_norm=rk_norm, cutoff_day_bj=cutoff_day_bj, today_bj_str=today_bj_str,
        )

        # Range reconciliation items
        if rk_norm == "all":
            range_whole_net = whole_net
            range_reconcile_items = reconcile_items
        else:
            range_whole_net = f2(range_all_venues_cum, 2)
            is_month_rk = len(rk_norm) == 7 and rk_norm[4] == "-"
            period_lbl = f"{rk_norm} 月度" if is_month_rk else ("近 7 天" if rk_norm == "7d" else "近 30 天")
            raw_r_streams: list[dict[str, Any]] = []
            for adapter, b in active_entries:
                try:
                    raw_r_streams.extend(
                        adapter.build_range_reconcile_streams(
                            b,
                            period_label_zh=period_lbl,
                            comp_sums=range_comp_by_vid.get(b.venue_id, {}),
                            range_trades=range_trades_by_vid.get(b.venue_id, []),
                        )
                    )
                except Exception as exc:
                    logger.warning("Isolated range reconcile build error for %s: %s", b.venue_id, exc)
            range_reconcile_items = _format_numbered_reconcile_items(raw_r_streams, target_total_2dp=range_whole_net)

        # 6. Symbol attribution across matched `trades`
        symbol_attribution = build_symbol_attribution(trades, exchanges, self.registry, incomplete_trade_accounts)

        statistics = trade_summary(
            trades, fee_matrix=fee_matrix, vf_norm=vf_norm, trade_history_complete=trade_history_complete,
            all_time_count=len(venue_scoped_all_time_trades),
        )
        breakdown = equity_breakdown(
            exchanges, all_open_positions, custody_copy_equity=custody_copy_equity,
            total_stocks_eq=total_stocks_eq, total_equity=total_equity,
        )
        goal_info = goal_progress(prefs, total_equity, today_delta)
        ai_out = review_for_range(
            self.store, latest_ai_review, rk_norm=rk_norm, t_cnt=len(trades),
            total_equity=total_equity, all_time_cnt=len(all_trades_unfiltered),
        )

        all_months = sorted(
            {today_bj_str[:7]}
            | {t["close_date"][:7] for t in all_trades_unfiltered if len(t.get("close_date") or "") >= 7}
            | {c["date"][:7] for c in calendar_days if len(c.get("date") or "") >= 7},
            reverse=True,
        )

        merged_copy_inv_f = f2(total_copy_invested, 2)
        merged_copy_comb_f = f2(total_copy_comb, 2)
        merged_copy_roi = round((merged_copy_comb_f / merged_copy_inv_f) * 100.0, 2) if merged_copy_inv_f > 0 else 0.0

        rate_candidates = [
            float(x.get("maker_fee_pct") or 0.0) for x in stock_venue_fee_rates if x.get("maker_fee_pct") is not None
        ] + [
            float(x.get("taker_fee_pct") or 0.0) for x in stock_venue_fee_rates if x.get("taker_fee_pct") is not None
        ]
        fee_rate_range_str = (
            f"{min(rate_candidates):g}% ~ {max(rate_candidates):g}%"
            if rate_candidates and min(rate_candidates) != max(rate_candidates)
            else (f"{rate_candidates[0]:g}%" if rate_candidates else "0.1%")
        )

        return {
            "demo_mode": False,
            "has_live_data": accounts.has_live_data,
            "read_only": True,
            "last_sync_ms": self.last_sync_ms or int(self.store.get_meta("last_sync_ms", 0) or 0),
            "syncing": self.syncing,
            "range_key": range_key,
            "venue_filter": "ALL" if vf_norm in ("all", "") else vf_norm,
            "symbol_filter": "ALL" if sf_norm in ("ALL", "") else sf_norm,
            "warnings": dashboard_warnings,
            "available_months": all_months,
            "available_symbols": sorted({t["symbol"] for t in all_trades_unfiltered if t.get("symbol")}),
            "summary": {
                "total_equity_usd": total_equity,
                "fiat_buy_usd": total_fiat_buys,
                "fiat_buy_incomplete": partial_fiat,
                "net_principal_incomplete": partial_principal,
                "principal_missing_accounts": sorted(missing_accounts),
                "whole_net_pnl_known": not partial_principal,
                "net_principal_usd": total_principal,
                "whole_net_pnl_usd": whole_net,
                "range_whole_net_pnl_usd": range_whole_net,
                "whole_roi_pct": round((whole_net / total_principal) * 100.0, 2) if total_principal > 0 else 0.0,
                "range_whole_roi_pct": round((range_whole_net / total_principal) * 100.0, 2) if total_principal > 0 else 0.0,
                **statistics,
                "max_drawdown_usd": f2(max_dd_dec, 2),
            },
            "equity_breakdown": breakdown,
            "exchanges": exchanges,
            "open_positions": open_positions,
            "spot_holdings": spot_holdings,
            "spot_wallet_balances": sorted(spot_wallet_balances, key=lambda r: r["market_value_usd"] or 0, reverse=True),
            "trades": trades,
            "reconciliation": {
                "net_principal_usd": total_principal,
                "total_equity_usd": total_equity,
                "net_pnl_usd": whole_net,
                "residual_usd": f2(dec(whole_net) - sum(dec(row.get("amount_usd") or 0) for row in raw_reconcile_all), 2),
                "residual_verified": not partial_principal and not incomplete_trade_accounts,
                "items": reconcile_items,
                "range_items": range_reconcile_items,
            },
            "equity_curve": equity_curve,
            "calendar_days": calendar_days,
            "symbol_attribution": symbol_attribution,
            "fee_matrix": fee_matrix,
            "rebate_audit": rebate_audit,
            "unassigned_rebate_receipts": sorted(unassigned_rebate_receipts, key=lambda r: r["time_ms"], reverse=True),
            "goal": goal_info,
            "ai_review": ai_out,
            "extensions": {
                "copy_trading": {
                    "enabled": prefs.modules.copy_trading,
                    "total_invested_usd": merged_copy_inv_f,
                    "active_equity_usd": f2(total_copy_equity, 2),
                    "book_pnl_usd": f2(total_copy_book, 2),
                    "rebate_total_usd": f2(total_copy_reb, 2),
                    "combined_pnl_usd": merged_copy_comb_f,
                    "combined_roi_pct": merged_copy_roi,
                    "platforms": copy_platforms,
                    "transfers": [
                        {k: v for k, v in tr.items() if k != "time_sec"}
                        for tr in copy_transfers
                    ],
                    "rebates": [
                        {k: v for k, v in rb.items() if k != "time_sec"}
                        for rb in copy_rebates
                    ],
                },
                "stocks": {
                    "enabled": prefs.modules.stocks,
                    "equity_usd": f2(total_stocks_eq, 2),
                    "unrealized_pnl_usd": f2(total_stocks_upnl, 2),
                    "non_perp_fees_usd": f2(total_stocks_fees, 4),
                    **({"stock_rebates_usd": f2(total_stocks_rebates, 6), "stock_rebate_count": total_stocks_rebate_count}
                       if total_stocks_rebates > 0 else {}),
                    **({"non_perp_fee_unconverted": {ccy: float(fee) for ccy, fee in native_stock_fees.items()}}
                       if native_stock_fees else {}),
                    "fee_rate_range": fee_rate_range_str,
                    "venue_fee_rates": [
                        {
                            "venue_id": r["venue_id"],
                            "venue_name": r["venue_name"],
                            "venue_name_zh": r["venue_name_zh"],
                            "summary": r["summary"],
                            "summary_zh": r["summary_zh"],
                            **({"holding_channels": r["holding_channels"]} if r.get("holding_channels") else {}),
                        }
                        for r in stock_venue_fee_rates
                    ],
                    "holdings": stock_holdings,
                    "cash_ledger": ordered_stock_flows(stock_cash_ledger),
                    "perpetuals": stock_perpetuals,
                },
            },
        }
