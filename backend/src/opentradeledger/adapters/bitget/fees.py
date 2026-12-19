from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from opentradeledger.core.venue_primitives import (
    TZ_BEIJING,
    f2,
    fmt_bj,
)

BG_PENDING_REBATE_WINDOW_SEC = 86_400


def _classify_bg_leg_mode(flist: list[dict[str, Any]], is_exit: bool, order_by_id: Mapping) -> tuple[str, str]:
    if is_exit and flist:
        for fx in flist:
            ord_obj = order_by_id.get(fx["order_id"]) or {}
            del_tp = str(ord_obj.get("delegateType") or "").lower()
            if "pos_loss" in del_tp or "stop_loss" in del_tp:
                return ("STOP_LIMIT", "止损限价") if "limit" in del_tp else ("STOP_MARKET_TAKER", "止损市价")
            if "pos_profit" in del_tp or "take_profit" in del_tp:
                return ("TP_LIMIT", "止盈限价") if "limit" in del_tp else ("TP_MARKET_TAKER", "止盈市价")
            if "reverse" in del_tp:
                return "REVERSE_MARKET", "反手市价"
    roles = {x["role"] for x in flist} if flist else {"taker"}
    if roles == {"maker"}:
        return "LIMIT_MAKER", "限价挂单"
    if len(roles) > 1:
        return "MIXED", "混合成交"
    return "MARKET_TAKER", "市价吃单"


def allocate_rebates(
    drafts, rebate_events, *, total_rebate_pool_usd: Decimal, latest_rebate_sec: float,
    now_f: float, has_native_transfers: bool,
):
    leg_slots: list[dict[str, Any]] = []
    for d_idx, dr in enumerate(drafts):
        leg_slots.append({"d_idx": d_idx, "side": "en", "ts": dr["t_open"], "fee": dr["en_fee"], "reb": Decimal("0"), "reb_ts": 0})
        leg_slots.append({"d_idx": d_idx, "side": "ex", "ts": dr["t_close"], "fee": dr["ex_fee"], "reb": Decimal("0"), "reb_ts": 0})

    def _bj_day_start_sec(ts_val: float) -> float:
        dt_bj = datetime.fromtimestamp(ts_val, TZ_BEIJING)
        return dt_bj.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    claimed_rebate_total = Decimal("0")
    for r_idx, (reb_ts, reb_amt) in enumerate(rebate_events):
        reb_day_start = _bj_day_start_sec(reb_ts)
        prev_day_start = _bj_day_start_sec(rebate_events[r_idx - 1][0]) if r_idx > 0 else (reb_day_start - 96 * 3600)
        cand_slots = [
            s
            for s in leg_slots
            if s["fee"] > 0 and s["reb"] == 0 and (prev_day_start - 5.0) <= s["ts"] < reb_day_start and (reb_day_start - s["ts"]) <= 120 * 3600
        ]
        if not cand_slots and not has_native_transfers:
            prev_raw = rebate_events[r_idx - 1][0] if r_idx > 0 else (reb_ts - 96 * 3600)
            cand_slots = [
                s
                for s in leg_slots
                if s["fee"] > 0 and s["reb"] == 0 and (prev_raw - 60.0) < s["ts"] <= (reb_ts + 5.0) and (reb_ts - s["ts"]) <= 96 * 3600
            ]
        if not cand_slots:
            continue
        cand_fee_sum = sum((s["fee"] for s in cand_slots), Decimal("0"))
        if cand_fee_sum <= 0:
            continue
        alloc_total = min(reb_amt, cand_fee_sum * Decimal("0.95"))
        rem_alloc = alloc_total
        for s_i, sl in enumerate(cand_slots):
            part = max(Decimal("0"), rem_alloc) if s_i == len(cand_slots) - 1 else (alloc_total * (sl["fee"] / cand_fee_sum))
            rem_alloc -= part
            sl["reb"] += part
            sl["reb_ts"] = int(reb_ts)
        claimed_rebate_total += alloc_total

    matched_fee_denom = sum((s["fee"] for s in leg_slots if s["reb"] > 0), Decimal("0"))
    all_draft_fees = sum((dr["en_fee"] + dr["ex_fee"] for dr in drafts), Decimal("0"))
    if matched_fee_denom > 0 and claimed_rebate_total > 0:
        uta_covered_fees = sum(
            (s["fee"] for s in leg_slots if s["fee"] > 0 and (now_f - s["ts"]) > BG_PENDING_REBATE_WINDOW_SEC),
            Decimal("0"),
        )
        denom_use = uta_covered_fees if uta_covered_fees >= matched_fee_denom else matched_fee_denom
        bg_live_rebate_rate = min(Decimal("0.95"), claimed_rebate_total / denom_use)
    elif all_draft_fees > 0 and total_rebate_pool_usd > 0 and not has_native_transfers:
        alloc_fb = min(total_rebate_pool_usd, all_draft_fees * Decimal("0.95"))
        bg_live_rebate_rate = alloc_fb / all_draft_fees
        for sl in leg_slots:
            if sl["fee"] > 0:
                sl["reb"] = sl["fee"] * bg_live_rebate_rate
                sl["reb_ts"] = latest_rebate_sec
        claimed_rebate_total = alloc_fb
    else:
        bg_live_rebate_rate = Decimal("0")

    slot_lookup: dict[tuple[int, str], dict[str, Any]] = {(s["d_idx"], s["side"]): s for s in leg_slots}
    return slot_lookup, bg_live_rebate_rate, claimed_rebate_total


def _finalize_bg_leg(
    flist: list[dict[str, Any]],
    *,
    order_by_id: Mapping,
    is_fresh: bool,
    bg_live_rebate_rate: Decimal,
    latest_rebate_sec: float,
    is_exit: bool,
    qty_leg: Decimal,
    px_leg: Decimal,
    not_leg: Decimal,
    fee_leg: Decimal,
    ts_leg: float,
    bgb_q_leg: Decimal,
    bgb_sav_leg: Decimal,
    share_leg: Decimal,
    sl_info: Mapping[str, Any],
) -> tuple[dict[str, Any], Decimal, Decimal]:
    mode_c, mode_z = _classify_bg_leg_mode(flist, is_exit, order_by_id)
    m_not = sum((x["notional"] for x in flist if x["role"] == "maker"), Decimal("0")) * (Decimal("1") if is_exit else share_leg)
    t_not = sum((x["notional"] for x in flist if x["role"] != "maker"), Decimal("0")) * (Decimal("1") if is_exit else share_leg)
    if not flist and not_leg > 0:
        t_not = not_leg
    m_fee = sum((x["fee_usd"] for x in flist if x["role"] == "maker"), Decimal("0")) * (Decimal("1") if is_exit else share_leg)
    t_fee = max(Decimal("0"), fee_leg - m_fee)

    s_r = sl_info["reb"]
    p_r = (fee_leg * bg_live_rebate_rate) if (s_r == 0 and fee_leg > 0 and is_fresh) else Decimal("0")
    eff_r = s_r + p_r
    m_sh = (m_fee / fee_leg) if fee_leg > 0 else Decimal("0")
    bps = (fee_leg / not_leg * Decimal("10000")) if not_leg > 0 else Decimal("0")
    r_st = "PENDING" if (p_r > 0 and s_r == 0) else ("PARTIAL_PENDING" if p_r > 0 else ("SETTLED" if s_r > 0 else "NONE"))
    r_ts = int(sl_info["reb_ts"] or latest_rebate_sec)
    return (
        {
            "mode": mode_c,
            "mode_zh": mode_z,
            "fill_count": max(1, len(flist)),
            "qty_base": f2(qty_leg, 6),
            "avg_price": f2(px_leg, 6),
            "notional_usd": f2(not_leg, 2),
            "maker_notional_usd": f2(m_not, 2),
            "taker_notional_usd": f2(t_not, 2),
            "time_sec": int(ts_leg),
            "time_bj": fmt_bj(ts_leg, "%m-%d %H:%M:%S") if ts_leg > 0 else "—",
            "gross_fee_usd": float(fee_leg),
            "maker_fee_usd": float(m_fee),
            "taker_fee_usd": float(t_fee),
            "maker_rebate_usd": float(eff_r * m_sh),
            "taker_rebate_usd": float(eff_r * (Decimal("1") - m_sh)),
            "fee_bps": f2(bps, 2),
            "fee_asset": "BGB" if bgb_q_leg > 0 else "USDT",
            "bnb_fee_qty": float(bgb_q_leg),
            "bnb_discount_saved_usd": float(bgb_sav_leg),
            "settled_rebate_usd": float(s_r),
            "pending_rebate_usd": float(p_r),
            "net_fee_usd": float(fee_leg - eff_r),
            "rebate_pct": f2((eff_r / fee_leg * Decimal("100")), 2) if fee_leg > 0 else 0.0,
            "rebate_status": r_st,
            "rebate_settled_bj": fmt_bj(r_ts, "%m-%d %H:%M") if (s_r > 0 and r_ts > 0) else "",
        },
        s_r,
        p_r,
    )
