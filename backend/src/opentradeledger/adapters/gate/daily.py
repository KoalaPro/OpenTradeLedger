"""Daily Gate profit attribution from realized cash flows and equity snapshots."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from opentradeledger.adapters.gate.cashflows import (
    external_flow_kind,
)
from opentradeledger.core.position_lifecycle import trade_daily_amounts
from opentradeledger.core.venue_primitives import (
    dec,
    fmt_bj,
    norm_sec,
)


@dataclass(frozen=True, kw_only=True)
class GateDailyTotals:
    """Current balances and cumulative amounts for reconciling the snapshot series."""

    gate_total_equity_usd: Decimal
    quant_equity_usd: Decimal
    stock_equity_usd: Decimal
    gate_only_net_pnl_usd: Decimal
    gate_manual_net_usd: Decimal
    gate_stock_net_usd: Decimal
    other_rebates_received: Decimal
    gate_open_upl: Decimal
    gate_spot_stk_net: Decimal
    earn_all_usd: Decimal
    non_usdt_tokens_usd: Decimal
    copy_book_pnl: Decimal
    has_valid_total_equity: bool = False


def _realized_flows(spot_account_book, wallet_receipts, internal_records, rebate_context):
    daily_realized_ledger: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp_realized: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    daily_copy_prin_flow: dict[str, Decimal] = defaultdict(Decimal)
    daily_lp_flow: dict[str, Decimal] = defaultdict(Decimal)
    has_spot_settle = any(
        str(r.get("type") or "") in ("spot_settle_in", "spot_settle_out") for r in spot_account_book
    )
    lent_principal_run = Decimal("0")
    fx_pending_run = Decimal("0")

    for sb_row in sorted(spot_account_book, key=lambda x: norm_sec(x.get("time"))):
        ccy_d = str(sb_row.get("currency") or "").strip().upper()
        tp = str(sb_row.get("type") or "")
        cd = str(sb_row.get("code") or "")
        chg = dec(sb_row.get("change"))
        ts_sb = norm_sec(sb_row.get("time"))
        if ts_sb <= 0:
            continue
        day_sb = fmt_bj(ts_sb, "%Y-%m-%d")

        if external_flow_kind(tp, cd, chg):
            continue

        if ccy_d != "USDT":
            continue
        if tp in ("fct_out", "fct_in", "fct_refund"):
            daily_copy_prin_flow[day_sb] += -chg
        elif cd in ("150222", "150223", "150256", "150258"):
            daily_lp_flow[day_sb] += chg
        elif tp in ("spot_settle_in", "spot_settle_out"):
            daily_realized_ledger[day_sb] += chg
            daily_comp_realized[day_sb]["manual_futures"] += chg
        elif cd in ("688", "150349"):
            daily_realized_ledger[day_sb] += chg
            daily_comp_realized[day_sb]["earn"] += chg
        elif tp == "lend" and chg < 0:
            lent_principal_run += abs(chg)
        elif tp == "redeem" and chg > 0:
            used_p = min(lent_principal_run, chg)
            interest_part = chg - used_p
            lent_principal_run -= used_p
            if interest_part != 0:
                daily_realized_ledger[day_sb] += interest_part
                daily_comp_realized[day_sb]["earn"] += interest_part
        elif tp == "cv_sell" and chg < 0:
            fx_pending_run += chg
        elif tp == "cv_buy" and chg > 0:
            fx_diff = fx_pending_run + chg
            daily_realized_ledger[day_sb] += fx_diff
            daily_comp_realized[day_sb]["fx_voucher_adj"] += fx_diff
            fx_pending_run = Decimal("0")

    for receipt in wallet_receipts:
        day = fmt_bj(norm_sec(receipt["time_ms"]), "%Y-%m-%d")
        daily_realized_ledger[day] += receipt["amount"]
        key = "manual_futures" if receipt["own_fill"] else "gate_rebate_receipts"
        daily_comp_realized[day][key] += receipt["amount"]

    if not has_spot_settle:
        for rec in internal_records:
            m_val = dec(rec["gate_book_pnl_usd"])
            if not rebate_context:
                m_val += dec(rec["settled_rebate_usd"])
            for day, amount in trade_daily_amounts(rec, m_val, include_rebates=not rebate_context).items():
                daily_realized_ledger[day] += amount
                daily_comp_realized[day]["manual_futures"] += amount

    return daily_realized_ledger, daily_comp_realized, daily_copy_prin_flow, daily_lp_flow


def build_gate_daily_pnl(
    totals: GateDailyTotals, *, today_bj_str: str, spot_account_book, wallet_receipts, internal_records,
    rebate_context, eod_snapshots, daily_ext_flow, copy_deposit_days, stock_deals,
    has_launchpad_flow: bool, incomplete_internal_basis: bool,
) -> tuple[dict[str, Decimal], dict[str, dict[str, Decimal]]]:
    """Reconcile realized flows to each end-of-day snapshot and the current account."""
    daily_realized_ledger, daily_comp_realized, daily_copy_prin_flow, daily_lp_flow = _realized_flows(
        spot_account_book, wallet_receipts, internal_records, rebate_context,
    )
    eod_snap_by_day: dict[str, dict[str, Decimal]] = {}
    for snap in sorted(eod_snapshots, key=lambda s: float(dec(s.get("ts_sec")))):
        ts_sn = float(dec(snap.get("ts_sec")))
        eq_sn = dec(snap.get("total_equity"))
        if ts_sn > 0 and (eq_sn > 0 or (eq_sn == 0 and (bool(snap.get("verified_zero")) or bool(eod_snap_by_day)))):
            eod_snap_by_day[fmt_bj(ts_sn, "%Y-%m-%d")] = {
                "total": eq_sn,
                "quant": dec(snap.get("quant_equity")),
                "stock": dec(snap.get("stock_equity")),
            }
    if totals.gate_total_equity_usd > 0 or (
        totals.has_valid_total_equity and (bool(eod_snap_by_day) or any(daily_ext_flow.values()))
    ):
        eod_snap_by_day[today_bj_str] = {
            "total": totals.gate_total_equity_usd,
            "quant": totals.quant_equity_usd,
            "stock": totals.stock_equity_usd,
        }

    snap_days = sorted(eod_snap_by_day.keys())
    anchor_day = snap_days[0] if snap_days else today_bj_str

    all_gate_hist_days = [
        d
        for d in (
            set(daily_ext_flow.keys())
            | set(daily_realized_ledger.keys())
            | set(daily_copy_prin_flow.keys())
            | set(daily_lp_flow.keys())
            | {r["close_date_bj"] for r in internal_records if r.get("close_date_bj")}
        )
        if d and d <= anchor_day
    ]
    gate_first_day = min(all_gate_hist_days) if all_gate_hist_days else anchor_day
    copy_origin_day = min(
        (d for d in daily_copy_prin_flow.keys() if d and d <= anchor_day),
        default=gate_first_day,
    )
    lp_days_pre = [d for d in daily_lp_flow.keys() if d and d <= anchor_day]
    stk_deal_days_pre = [
        fmt_bj(norm_sec(sd.get("time") or sd.get("create_time")), "%Y-%m-%d")
        for sd in stock_deals
        if norm_sec(sd.get("time") or sd.get("create_time")) > 0
    ]
    stk_deal_days_pre = [d for d in stk_deal_days_pre if d and d <= anchor_day]
    stock_origin_day = (
        max(lp_days_pre)
        if lp_days_pre
        else (min(stk_deal_days_pre) if stk_deal_days_pre else gate_first_day)
    )

    whole_daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for d_key, val in daily_realized_ledger.items():
        if d_key <= anchor_day and val != 0:
            whole_daily_pnl[d_key] += val
            for c_k, c_v in daily_comp_realized[d_key].items():
                daily_comp[d_key][c_k] += c_v

    cum_prin_at_anchor = sum((v for d_k, v in daily_ext_flow.items() if d_k <= anchor_day), Decimal("0"))
    if incomplete_internal_basis:
        later_realized = sum(value for day, value in daily_realized_ledger.items() if anchor_day < day <= today_bj_str)
        target_cum_at_anchor = totals.gate_only_net_pnl_usd - later_realized
    elif anchor_day in eod_snap_by_day and any(day <= anchor_day for day in daily_ext_flow):
        target_cum_at_anchor = eod_snap_by_day[anchor_day]["total"] - cum_prin_at_anchor
    else:
        target_cum_at_anchor = totals.gate_only_net_pnl_usd

    if anchor_day == today_bj_str or len(snap_days) <= 1:
        anchor_targets = {
            "manual_futures": totals.gate_manual_net_usd,
            "copy_trading": totals.copy_book_pnl,
            "gate_rebate_receipts": totals.other_rebates_received,
            "stock": totals.gate_stock_net_usd,
            "earn": totals.earn_all_usd,
            "airdrop_tokens": totals.non_usdt_tokens_usd,
        }
    else:
        a_snap = eod_snap_by_day[anchor_day]
        copy_prin_anchor = sum((v for d_k, v in daily_copy_prin_flow.items() if d_k <= anchor_day), Decimal("0"))
        lp_anchor = sum((v for d_k, v in daily_lp_flow.items() if d_k <= anchor_day), Decimal("0"))
        anchor_targets = {
            "manual_futures": sum(
                (daily_comp_realized[d_k]["manual_futures"] for d_k in daily_comp_realized if d_k <= anchor_day), Decimal("0")
            ),
            "copy_trading": (a_snap["quant"] - copy_prin_anchor) if any(day <= anchor_day for day in copy_deposit_days) else Decimal("0"),
            "gate_rebate_receipts": sum(
                daily_comp_realized[day]["gate_rebate_receipts"] for day in daily_comp_realized if day <= anchor_day
            ),
            "stock": (lp_anchor + a_snap["stock"]) if has_launchpad_flow else Decimal("0"),
            "earn": sum(
                (daily_comp_realized[d_k]["earn"] for d_k in daily_comp_realized if d_k <= anchor_day), Decimal("0")
            ),
            "airdrop_tokens": totals.non_usdt_tokens_usd,
        }

    for c_k, t_val in anchor_targets.items():
        realized_c = sum((daily_comp[d_k][c_k] for d_k in list(daily_comp.keys()) if d_k <= anchor_day), Decimal("0"))
        gap_c = t_val - realized_c
        if gap_c == 0:
            continue
        if c_k == "manual_futures":
            if anchor_day == today_bj_str and totals.gate_open_upl != 0:
                whole_daily_pnl[today_bj_str] += totals.gate_open_upl
                daily_comp[today_bj_str]["manual_futures"] += totals.gate_open_upl
                rem_m = gap_c - totals.gate_open_upl
                if rem_m != 0:
                    whole_daily_pnl[gate_first_day] += rem_m
                    daily_comp[gate_first_day]["manual_futures"] += rem_m
            else:
                whole_daily_pnl[gate_first_day] += gap_c
                daily_comp[gate_first_day]["manual_futures"] += gap_c
        elif c_k == "copy_trading":
            whole_daily_pnl[copy_origin_day] += gap_c
            daily_comp[copy_origin_day]["copy_trading"] += gap_c
        elif c_k == "stock":
            whole_daily_pnl[stock_origin_day] += gap_c
            daily_comp[stock_origin_day]["stock"] += gap_c
        else:
            whole_daily_pnl[gate_first_day] += gap_c
            daily_comp[gate_first_day][c_k] += gap_c

    fx_gap = target_cum_at_anchor - sum(
        (whole_daily_pnl[d_k] for d_k in list(whole_daily_pnl.keys()) if d_k <= anchor_day),
        Decimal("0"),
    )
    if fx_gap != 0:
        whole_daily_pnl[gate_first_day] += fx_gap
        daily_comp[gate_first_day]["fx_voucher_adj"] += fx_gap

    for idx_s in range(1, len(snap_days)):
        prev_d = snap_days[idx_s - 1]
        cur_d = snap_days[idx_s]
        flow_between = sum((v for d_k, v in daily_ext_flow.items() if prev_d < d_k <= cur_d), Decimal("0"))
        whole_daily_pnl[cur_d] = (eod_snap_by_day[cur_d]["total"] - eod_snap_by_day[prev_d]["total"]) - flow_between
        if incomplete_internal_basis:
            whole_daily_pnl[cur_d] = sum(value for day, value in daily_realized_ledger.items() if prev_d < day <= cur_d)

        m_between = sum(
            (daily_comp_realized[d_k]["manual_futures"] for d_k in daily_comp_realized if prev_d < d_k <= cur_d), Decimal("0")
        )
        e_between = sum(
            (daily_comp_realized[d_k]["earn"] for d_k in daily_comp_realized if prev_d < d_k <= cur_d), Decimal("0")
        )
        c_prin_between = sum((v for d_k, v in daily_copy_prin_flow.items() if prev_d < d_k <= cur_d), Decimal("0"))
        wallet_reb_between = sum(
            (daily_comp_realized[d_k]["gate_rebate_receipts"] for d_k in daily_comp_realized if prev_d < d_k <= cur_d), Decimal("0")
        )
        lp_between = sum((v for d_k, v in daily_lp_flow.items() if prev_d < d_k <= cur_d), Decimal("0"))

        daily_comp[cur_d]["manual_futures"] = m_between
        daily_comp[cur_d]["copy_trading"] = (
            eod_snap_by_day[cur_d]["quant"] - eod_snap_by_day[prev_d]["quant"] - c_prin_between
        )
        daily_comp[cur_d]["gate_rebate_receipts"] = wallet_reb_between
        daily_comp[cur_d]["stock"] = (
            eod_snap_by_day[cur_d]["stock"]
            - eod_snap_by_day[prev_d]["stock"]
            + lp_between
            + (totals.gate_spot_stk_net if cur_d == today_bj_str else Decimal("0"))
        )
        daily_comp[cur_d]["earn"] = e_between
        daily_comp[cur_d]["airdrop_tokens"] = Decimal("0")
        daily_comp[cur_d]["fx_voucher_adj"] = whole_daily_pnl[cur_d] - sum(
            (daily_comp[cur_d][k] for k in ("manual_futures", "gate_rebate_receipts", "copy_trading", "stock", "earn", "airdrop_tokens")),
            Decimal("0"),
        )

    return whole_daily_pnl, daily_comp
