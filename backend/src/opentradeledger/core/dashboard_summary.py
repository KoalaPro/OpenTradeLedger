"""Compose the trade summary, balances, goal and saved review for one dashboard read."""
from __future__ import annotations

from decimal import Decimal

from opentradeledger.config import UserPreferences
from opentradeledger.core.ai_reviewer import build_zero_trade_texts
from opentradeledger.core.dashboard_metrics import (
    win_statistics,
)
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_primitives import dec, f2, realized_trade_net, settled_trade_rebate


def trade_summary(trades, *, fee_matrix, vf_norm, trade_history_complete, all_time_count):
    # Unified summary stats with exact 4-decimal intermediate precision
    t_cnt = len(trades)
    known_count, sum_win_rate = win_statistics(trades)
    fee_dec = sum((dec(t["total_fee_usd"]) for t in trades), Decimal("0"))
    reb_dec = sum((settled_trade_rebate(t) for t in trades), Decimal("0"))
    disc_dec = sum((dec(t["total_discount_saved_usd"]) for t in trades), Decimal("0"))
    net_fee_dec = fee_dec - reb_dec
    base_fee_dec = fee_dec + disc_dec
    relief_pct_dec = (
        ((reb_dec + disc_dec) / base_fee_dec * Decimal("100"))
        if base_fee_dec > 0
        else ((reb_dec / fee_dec * Decimal("100")) if fee_dec > 0 else Decimal("0"))
    )
    fut_net_dec = sum((realized_trade_net(t) for t in trades), Decimal("0"))
    fut_book_dec = sum((dec(t["book_pnl_usd"]) for t in trades), Decimal("0"))

    scoped_fee_rows = (
        fee_matrix if vf_norm == "all" else [r for r in fee_matrix if str(r["venue_id"]).lower() == vf_norm]
    )
    total_maker_savings = round(sum(float(r.get("potential_maker_savings_usd") or 0.0) for r in scoped_fee_rows), 2)

    return {
        "futures_net_pnl_usd": f2(fut_net_dec, 2),
        "futures_book_pnl_usd": f2(fut_book_dec, 2),
        "trade_count": t_cnt,
        "net_pnl_known": trade_history_complete and known_count == t_cnt,
        "total_fee_known": trade_history_complete and all(t.get("total_fee_known", True) for t in trades),
        "all_time_trade_count": all_time_count,
        "win_rate_pct": sum_win_rate,
        "total_fee_usd": f2(fee_dec, 2),
        "total_rebate_usd": f2(reb_dec, 2),
        "pending_rebate_usd": f2(sum(dec(t.get("pending_rebate_usd")) for t in trades), 2),
        "total_discount_saved_usd": f2(disc_dec, 2),
        "net_fee_usd": f2(net_fee_dec, 2),
        "combined_relief_pct": f2(relief_pct_dec, 1),
        "potential_maker_savings_usd": total_maker_savings,
    }


def equity_breakdown(exchanges, all_open_positions, *, custody_copy_equity, total_stocks_eq, total_equity):
    # Closed-loop 4-bucket equity breakdown (using each venue's actual futures equity rather than available-only)
    raw_futures_eq_sum = 0.0
    for ex in exchanges:
        if ex.get("futures_equity_usd") is not None:
            raw_futures_eq_sum += max(0.0, float(ex["futures_equity_usd"]))
        else:
            ex_vid = str(ex.get("venue_id") or "").lower()
            v_locked = sum(
                max(0.0, float(p["notional_usd"]) / max(1.0, float(p["leverage"])) + float(p["unrealized_pnl_usd"]))
                for p in all_open_positions
                if str(p.get("venue_id") or "").lower() == ex_vid and p.get("notional_usd") is not None
            )
            raw_futures_eq_sum += max(0.0, float(ex.get("available_margin_usd") or 0.0)) + v_locked

    copy_bucket_usd = round(max(0.0, float(custody_copy_equity)), 2)
    stocks_bucket_usd = round(max(0.0, float(total_stocks_eq)), 2)
    futures_bucket_usd = round(
        min(max(0.0, total_equity - copy_bucket_usd - stocks_bucket_usd), round(raw_futures_eq_sum, 2)),
        2,
    )
    spot_and_dust_bucket_usd = round(
        max(0.0, total_equity - futures_bucket_usd - copy_bucket_usd - stocks_bucket_usd),
        2,
    )

    return {
        "futures_margin_usd": futures_bucket_usd,
        "copy_equity_usd": copy_bucket_usd,
        "stocks_equity_usd": stocks_bucket_usd,
        "spot_and_other_usd": spot_and_dust_bucket_usd,
    }


def goal_progress(prefs: UserPreferences, total_equity: float, today_delta):
    goal_info = None
    goal_target = prefs.goal_target_usd if (prefs.goal_enabled and prefs.goal_target_usd) else None
    if goal_target and goal_target > 0:
        eq_dec = dec(total_equity)
        tgt_dec = dec(goal_target)
        rem = max(0.0, f2(tgt_dec - eq_dec, 2))
        surp = max(0.0, f2(eq_dec - tgt_dec, 2))
        prog_dec = min(Decimal("100"), (eq_dec / tgt_dec) * Decimal("100"))
        need_dec = (dec(rem) / eq_dec * Decimal("100")) if eq_dec > 0 and rem > 0 else Decimal("0")
        goal_info = {
            "enabled": True,
            "label": prefs.goal_label or "",
            "target_usd": goal_target,
            "current_equity_usd": total_equity,
            "remaining_usd": rem,
            "surplus_usd": surp,
            "is_reached": total_equity >= goal_target,
            "progress_pct": f2(prog_dec, 1),
            "needed_gain_pct": f2(need_dec, 2) if eq_dec > 0 and rem > 0 else 0.0,
            "today_delta_usd": f2(today_delta, 2),
        }

    return goal_info


def review_for_range(store: LedgerStore, latest_ai_review, *, rk_norm: str, t_cnt: int, total_equity: float, all_time_cnt: int):
    ai_out = latest_ai_review
    if ai_out is not None:
        rk_lbl_en = str(
            ai_out.get("range_label")
            or ("Last 7 Days" if rk_norm == "7d" else ("Last 30 Days" if rk_norm == "30d" else (rk_norm if rk_norm != "all" else "All-Time")))
        )
        rk_lbl_zh = str(
            ai_out.get("range_label_zh")
            or ("近 7 天" if rk_norm == "7d" else ("近 30 天" if rk_norm == "30d" else (f"{rk_norm} 月度" if rk_norm != "all" else "全部历史")))
        )
        saved_tc = ai_out.get("trade_count_snapshot")
        saved_eq = float(ai_out.get("equity_snapshot_usd") or 0.0)
        has_no_trades_card = any(
            isinstance(h, dict) and h.get("kind") == "no_trades" for h in (ai_out.get("highlights") or [])
        )
        if (
            ai_out.get("data_transmitted") is False and t_cnt == 0
            and (saved_tc is None or int(saved_tc) == 0) and not has_no_trades_card
        ):
            z_highlights, z_en, z_zh = build_zero_trade_texts(
                all_time_cnt=all_time_cnt,
                range_label_en=rk_lbl_en,
                range_label_zh=rk_lbl_zh,
            )
            ai_out = {
                **ai_out,
                "model": "local-actuarial",
                "execution_mode": "zero_trades_local",
                "data_transmitted": False,
                "transmission_status": "not_sent",
                "trade_count_snapshot": 0,
                "highlights": z_highlights,
                "markdown_commentary": z_en,
                "markdown_commentary_zh": z_zh,
                "ai_error": "",
                "ai_error_zh": "",
                "context_preview": None,
            }
            saved_tc = 0
            store.save_ai_review(ai_out, total_equity)
        stale_flag = False
        stale_en = ""
        stale_zh = ""
        if saved_tc is not None and int(saved_tc) != t_cnt:
            stale_flag = True
            stale_en = (
                f"This {rk_lbl_en} report was generated across {saved_tc} trades "
                f"(current period now has {t_cnt} trades) — regenerate to refresh."
            )
            stale_zh = (
                f"该「{rk_lbl_zh}」报告生成时包含 {saved_tc} 笔交割，当前同周期已变为 {t_cnt} 笔，建议点击右上角重新生成。"
            )
        elif abs(total_equity - saved_eq) >= 25.0:
            stale_flag = True
            stale_en = (
                f"This {rk_lbl_en} report was generated at {saved_eq:.2f} U equity "
                f"(now {total_equity:.2f} U) — regenerate to refresh."
            )
            stale_zh = (
                f"该「{rk_lbl_zh}」报告生成时总净资产为 {saved_eq:.2f} U（当前 {total_equity:.2f} U），可重新生成同步最新状态。"
            )
        ai_out = {
            **ai_out,
            "range_key": rk_norm,
            "range_label": rk_lbl_en,
            "range_label_zh": rk_lbl_zh,
            "stale": stale_flag,
            "stale_reason": stale_en,
            "stale_reason_zh": stale_zh,
        }

    return ai_out
