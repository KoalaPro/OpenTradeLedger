from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    norm_ms,
    norm_sec,
)


def _enrich_mx_deal(
    dl: Mapping[str, Any], *, mult: Decimal, order_by_id: Mapping, dlist_map: Mapping, avg_mx_fee_px: Decimal,
) -> dict[str, Any]:
    vol = abs(dec(dl.get("vol")))
    px = dec(dl.get("price"))
    notional = vol * mult * px
    is_taker = bool(dl.get("taker", True))
    is_maker = not is_taker
    oid = str(dl.get("orderId") or "").strip()
    ord_obj = order_by_id.get(oid) or {}
    ext_oid = str(ord_obj.get("externalOid") or "").strip().lower()
    ord_tp = int(float(ord_obj.get("orderType") or (5 if is_taker else 1)))
    cat_tp = int(float(ord_obj.get("category") or dl.get("category") or 1))
    rate_ord = abs(dec(ord_obj.get("makerFeeRate" if is_maker else "takerFeeRate")))
    nom_fee = notional * rate_ord

    fcur = str(dl.get("feeCurrency") or ord_obj.get("feeCurrency") or "USDT").strip().upper()
    fval = abs(dec(dl.get("fee")))
    fee_usd = Decimal("0")
    reb_usd = Decimal("0")
    mx_saved = Decimal("0")
    mx_qty = Decimal("0")
    f_asset = "USDT"
    if fval > 0:
        if fcur == "MX":
            dm, cu = dlist_map.get("MX", (Decimal("0"), Decimal("0")))
            fee_usd = (fval / dm * cu) if dm > 0 else (fval * avg_mx_fee_px)
            mx_saved = max(Decimal("0"), nom_fee - fee_usd)
            mx_qty = fval
            f_asset = "MX"
        elif fcur == "MXPOINT":
            dm, cu = dlist_map.get("MXPOINT", (Decimal("0"), Decimal("0")))
            fee_usd = (fval / dm * cu) if dm > 0 else Decimal("0")
            reb_usd = fee_usd
            f_asset = "MXPOINT"
        else:
            fee_usd = dec(dl.get("fee"))
            f_asset = "USDT"

    ts_ms = norm_ms(dl.get("timestamp"))
    return {
        "order_id": oid,
        "side_code": int(float(dl.get("side") or 0)),
        "vol": vol,
        "px": px,
        "notional": notional,
        "is_maker": is_maker,
        "event_role": ("maker" if is_maker else "taker") if dl.get("taker") is not None else "",
        "ord_type": ord_tp,
        "category": cat_tp,
        "ext_oid": ext_oid,
        "fee_usd": fee_usd,
        "reb_usd": reb_usd,
        "mx_saved": mx_saved,
        "mx_qty": mx_qty,
        "fee_asset": f_asset,
        "profit": reported_amount(dl.get("profit")),
        "fill_id": str(dl.get("id") or ""),
        "fee_known": reported_amount(dl.get("fee")) is not None and (
            fcur in {"USD", "USDT", "USDC"} or fval == 0 or
            (fcur in {"MX", "MXPOINT"} and all(dlist_map.get(fcur, (0, 0))))
        ),
        "ts_ms": ts_ms,
        "ts_sec": norm_sec(ts_ms),
    }

def _build_mx_leg(items: Sequence[dict[str, Any]], *, mult: Decimal, is_exit: bool, is_win_hint: bool) -> dict[str, Any]:
    if not items:
        return {
            "mode": "UNKNOWN",
            "mode_zh": "账本汇总",
            "fill_count": 0,
            "fee_known": False,
            "qty_base": 0.0,
            "avg_price": 0.0,
            "notional_usd": 0.0,
            "maker_notional_usd": 0.0,
            "taker_notional_usd": 0.0,
            "time_sec": 0,
            "time_bj": "—",
            "gross_fee_usd": 0.0,
            "maker_fee_usd": 0.0,
            "taker_fee_usd": 0.0,
            "maker_rebate_usd": 0.0,
            "taker_rebate_usd": 0.0,
            "fee_bps": 0.0,
            "fee_asset": "USDT",
            "bnb_fee_qty": 0.0,
            "bnb_discount_saved_usd": 0.0,
            "settled_rebate_usd": 0.0,
            "pending_rebate_usd": 0.0,
            "net_fee_usd": 0.0,
            "rebate_pct": 0.0,
            "rebate_status": "NONE",
            "rebate_settled_bj": "",
        }
    tot_v = sum((x["vol"] for x in items), Decimal("0"))
    qty_b = tot_v * mult
    avg_px = (sum((x["vol"] * x["px"] for x in items), Decimal("0")) / tot_v) if tot_v > 0 else Decimal("0")
    not_u = sum((x["notional"] for x in items), Decimal("0"))
    m_not = sum((x["notional"] for x in items if x["is_maker"]), Decimal("0"))
    t_not = sum((x["notional"] for x in items if not x["is_maker"]), Decimal("0"))
    g_fee = sum((x["fee_usd"] for x in items), Decimal("0"))
    m_fee = sum((x["fee_usd"] for x in items if x["is_maker"]), Decimal("0"))
    t_fee = sum((x["fee_usd"] for x in items if not x["is_maker"]), Decimal("0"))
    s_reb = sum((x["reb_usd"] for x in items), Decimal("0"))
    m_reb = sum((x["reb_usd"] for x in items if x["is_maker"]), Decimal("0"))
    t_reb = sum((x["reb_usd"] for x in items if not x["is_maker"]), Decimal("0"))
    mx_s = sum((x["mx_saved"] for x in items), Decimal("0"))
    mx_q = sum((x["mx_qty"] for x in items), Decimal("0"))
    bps = (g_fee / not_u * Decimal("10000")) if not_u > 0 else Decimal("0")

    makers = sum(1 for x in items if x["is_maker"])
    takers = len(items) - makers
    has_liq = any(x["category"] in (2, 3) for x in items)
    has_stop = any(x["ext_oid"].startswith("stop") for x in items)
    has_rev = any(x["ext_oid"].startswith("psrv") for x in items)
    if has_liq:
        m_code, m_zh = "LIQUIDATION", "强平接管"
    elif makers > 0 and takers == 0:
        m_code, m_zh = "LIMIT_MAKER", "限价挂单"
    elif takers > 0 and makers == 0:
        if is_exit and has_stop:
            m_code = "TAKE_PROFIT_MARKET" if is_win_hint else "STOP_MARKET_TAKER"
            m_zh = "止盈市价" if is_win_hint else "止损市价"
        elif has_rev:
            m_code, m_zh = "REVERSE_MARKET", "反手市价"
        elif all(x["ord_type"] == 1 for x in items):
            m_code, m_zh = "LIMIT_TAKER", "限价吃单"
        else:
            m_code, m_zh = "MARKET_TAKER", "市价吃单"
    else:
        m_code, m_zh = "MIXED", "混合成交"

    t_leg_sec = max((x["ts_sec"] for x in items), default=0.0) if is_exit else min((x["ts_sec"] for x in items if x["ts_sec"] > 0), default=0.0)
    assets_s = {x["fee_asset"] for x in items if x["fee_usd"] > 0}
    leg_asset = "MX" if assets_s == {"MX"} else ("MXPOINT" if assets_s == {"MXPOINT"} else ("MIXED" if len(assets_s) > 1 else "USDT"))
    reb_pct = (s_reb / g_fee * Decimal("100")) if g_fee > 0 else Decimal("0")
    r_status = "NONE" if g_fee <= 0 or s_reb <= 0 else "SETTLED"
    r_bj = "赠金全额免佣" if leg_asset == "MXPOINT" and s_reb > 0 else (fmt_bj(t_leg_sec, "%m-%d %H:%M") if s_reb > 0 else "")

    return {
        "mode": m_code,
        "mode_zh": m_zh,
        "fill_count": len(items),
        "fee_known": all(x["fee_known"] for x in items),
        "qty_base": f2(qty_b, 6),
        "avg_price": f2(avg_px, 6),
        "notional_usd": f2(not_u, 2),
        "maker_notional_usd": f2(m_not, 2),
        "taker_notional_usd": f2(t_not, 2),
        "time_sec": int(t_leg_sec),
        "time_bj": fmt_bj(t_leg_sec, "%m-%d %H:%M:%S") if t_leg_sec > 0 else "—",
        "gross_fee_usd": float(g_fee),
        "maker_fee_usd": float(m_fee),
        "taker_fee_usd": float(t_fee),
        "maker_rebate_usd": float(m_reb),
        "taker_rebate_usd": float(t_reb),
        "fee_bps": f2(bps, 2),
        "fee_asset": leg_asset,
        "bnb_fee_qty": float(mx_q),
        "bnb_discount_saved_usd": float(mx_s),
        "settled_rebate_usd": float(s_reb),
        "pending_rebate_usd": 0.0,
        "net_fee_usd": float(g_fee - s_reb),
        "rebate_pct": f2(reb_pct, 1),
        "rebate_status": r_status,
        "rebate_settled_bj": r_bj,
    }
