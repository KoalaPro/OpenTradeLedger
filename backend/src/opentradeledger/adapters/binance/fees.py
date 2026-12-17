from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from opentradeledger.adapters.base import (
    VenueLedgerBundle,
)
from opentradeledger.core.venue_primitives import (
    STOCK_COMMODITY_BASES,
    aggregate_trade_legs_decimal,
    dec,
    f2,
    fmt_bj,
    norm_sec,
    normalize_contract_symbol,
)

BN_PENDING_REBATE_WINDOW_SEC = 86_400
BN_FALLBACK_BNB_DISCOUNT_FACTOR = Decimal("0.90")


def _build_bnb_price_lookup(
    bnb_prices: Mapping[str, Any] | None,
    binance_cashflows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Decimal], list[tuple[str, Decimal]]]:
    px_by_day: dict[str, Decimal] = {}
    if isinstance(bnb_prices, Mapping):
        for k, v in bnb_prices.items():
            dv = dec(v)
            if dv > 0:
                px_by_day[str(k)] = dv

    for cf in binance_cashflows:
        if str(cf.get("cf_type") or "") != "CONVERT":
            continue
        fa = str(cf.get("from_asset") or "").upper()
        ta = str(cf.get("asset") or "").upper()
        f_amt = dec(cf.get("from_amount"))
        t_amt = dec(cf.get("amount"))
        ts_c = norm_sec(cf.get("time_ms"))
        if ts_c <= 0 or f_amt <= 0 or t_amt <= 0:
            continue
        day_c = fmt_bj(ts_c, "%Y-%m-%d")
        if fa == "USDT" and ta == "BNB":
            px_by_day.setdefault(day_c, f_amt / t_amt)
        elif fa == "BNB" and ta == "USDT":
            px_by_day.setdefault(day_c, t_amt / f_amt)

    dated_sorted = sorted(
        ((d, p) for d, p in px_by_day.items() if len(d) == 10 and d[4] == "-"),
        key=lambda kv: kv[0],
    )
    return px_by_day, dated_sorted


def _bnb_usd_at(
    ts_sec: float,
    px_by_day: Mapping[str, Decimal],
    dated_sorted: Sequence[tuple[str, Decimal]],
) -> Decimal:
    if ts_sec > 0:
        bj_d = fmt_bj(ts_sec, "%Y-%m-%d")
        if bj_d in px_by_day:
            return px_by_day[bj_d]
        utc_d = datetime.fromtimestamp(ts_sec, timezone.utc).strftime("%Y-%m-%d")
        if utc_d in px_by_day:
            return px_by_day[utc_d]
        if dated_sorted:
            best_px = dated_sorted[0][1]
            for d_k, p_v in dated_sorted:
                if d_k <= bj_d:
                    best_px = p_v
                else:
                    break
            return best_px
    if "LIVE" in px_by_day:
        return px_by_day["LIVE"]
    return Decimal("580")


def _classify_bn_leg_mode(
    roles: set[str],
    *,
    is_exit: bool,
    order_types: set[str],
) -> tuple[str, str]:
    upper_types = {t.upper() for t in order_types if t}
    if is_exit and upper_types & {"STOP", "STOP_MARKET", "TRAILING_STOP_MARKET"}:
        return "STOP_MARKET_TAKER", "止损市价"
    if is_exit and upper_types & {"TAKE_PROFIT", "TAKE_PROFIT_MARKET"}:
        return "MARKET_TAKER", "止盈市价"
    if roles == {"maker"}:
        return "LIMIT_MAKER", "限价挂单"
    if "maker" in roles and "taker" in roles:
        return "MIXED", "混合成交"
    return "MARKET_TAKER", "市价吃单"


def _commission_resolver(
    binance_fills: Sequence[Mapping[str, Any]],
    binance_commission_rates: Mapping[str, Mapping[str, Any]] | None,
) -> Callable[[str, str], Decimal | None]:
    sym_base_rates: dict[str, dict[str, Decimal]] = {}
    if isinstance(binance_commission_rates, Mapping):
        for sym_k, cr_v in binance_commission_rates.items():
            if isinstance(cr_v, Mapping):
                su = str(sym_k or "").strip().upper()
                if su:
                    sym_base_rates[su] = {
                        "maker": abs(dec(cr_v.get("makerCommissionRate"))),
                        "taker": abs(dec(cr_v.get("takerCommissionRate"))),
                    }

    obs_usdt_rates_sym: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    obs_usdt_rates_cat: dict[tuple[str, str], list[Decimal]] = defaultdict(list)
    for f_obs in binance_fills:
        c_asset = str(f_obs.get("commissionAsset") or "USDT").strip().upper()
        if c_asset not in {"USD", "USDT", "USDC"}:
            continue
        sym_obs = str(f_obs.get("symbol") or "").strip().upper()
        not_obs = abs(dec(f_obs.get("quoteQty"))) or (abs(dec(f_obs.get("qty"))) * dec(f_obs.get("price")))
        fee_obs = abs(dec(f_obs.get("commission")))
        if sym_obs and not_obs > Decimal("5"):
            role_obs = "maker" if bool(f_obs.get("maker")) else "taker"
            r_val = fee_obs / not_obs
            obs_usdt_rates_sym[(sym_obs, role_obs)].append(r_val)
            base_obs = normalize_contract_symbol(sym_obs).split("_")[0]
            cat_obs = "stock" if base_obs in STOCK_COMMODITY_BASES else "crypto"
            obs_usdt_rates_cat[(cat_obs, role_obs)].append(r_val)

    def _resolve_bn_base_rate(sym_u: str, role: str) -> Decimal | None:
        if sym_u in sym_base_rates and role in sym_base_rates[sym_u]:
            return sym_base_rates[sym_u][role]
        if obs_usdt_rates_sym.get((sym_u, role)):
            vals = sorted(obs_usdt_rates_sym[(sym_u, role)])
            return vals[len(vals) // 2]
        base_tok = normalize_contract_symbol(sym_u).split("_")[0]
        cat_tok = "stock" if base_tok in STOCK_COMMODITY_BASES else "crypto"
        if obs_usdt_rates_cat.get((cat_tok, role)):
            vals = sorted(obs_usdt_rates_cat[(cat_tok, role)])
            return vals[len(vals) // 2]
        return None

    return _resolve_bn_base_rate


def _build_bn_leg(leg_items: Sequence[Mapping[str, Any]], *, is_exit: bool) -> dict[str, Any]:
    roles = {str(it["role"]) for it in leg_items}
    otypes = {str(it["order_type"]) for it in leg_items if it.get("order_type")}
    mode_code, mode_zh = _classify_bn_leg_mode(roles, is_exit=is_exit, order_types=otypes)

    tot_q = sum((it["qty"] for it in leg_items), Decimal("0"))
    tot_not = sum((it["notional"] for it in leg_items), Decimal("0"))
    avg_p = (tot_not / tot_q) if tot_q > 0 else Decimal("0")
    g_fee = sum((it["fee_usd"] for it in leg_items), Decimal("0"))
    m_not = sum((it["notional"] for it in leg_items if it["role"] == "maker"), Decimal("0"))
    t_not = sum((it["notional"] for it in leg_items if it["role"] != "maker"), Decimal("0"))
    m_fee = sum((it["fee_usd"] for it in leg_items if it["role"] == "maker"), Decimal("0"))
    t_fee = sum((it["fee_usd"] for it in leg_items if it["role"] != "maker"), Decimal("0"))
    s_reb = sum((it["settled_reb_usd"] for it in leg_items), Decimal("0"))
    p_reb = sum((it["pending_reb_usd"] for it in leg_items), Decimal("0"))
    m_reb = sum((it["settled_reb_usd"] + it["pending_reb_usd"] for it in leg_items if it["role"] == "maker"), Decimal("0"))
    t_reb = sum((it["settled_reb_usd"] + it["pending_reb_usd"] for it in leg_items if it["role"] != "maker"), Decimal("0"))
    bnb_q = sum((it["bnb_qty"] for it in leg_items), Decimal("0"))
    bnb_saved = sum((it["bnb_saved_usd"] for it in leg_items), Decimal("0"))
    assets_used = {str(it["fee_asset"]) for it in leg_items if it["fee_usd"] > 0}
    f_asset = "BNB" if assets_used == {"BNB"} else ("MIXED" if "BNB" in assets_used else "USDT")

    t_leg = (
        max((float(it["ts_sec"]) for it in leg_items), default=0.0)
        if is_exit
        else min((float(it["ts_sec"]) for it in leg_items), default=0.0)
    )
    last_reb_s = max((int(it["reb_sec"]) for it in leg_items), default=0)
    eff_reb = s_reb + p_reb
    bps = (g_fee / tot_not * Decimal("10000")) if tot_not > 0 else Decimal("0")
    reb_pct = (eff_reb / g_fee * Decimal("100")) if g_fee > 0 else Decimal("0")

    if p_reb > 0 and s_reb > 0:
        r_stat = "PARTIAL_PENDING"
    elif p_reb > 0:
        r_stat = "PENDING"
    elif s_reb > 0:
        r_stat = "SETTLED"
    else:
        r_stat = "NONE"

    return {
        "mode": mode_code,
        "mode_zh": mode_zh,
        "fill_count": len(leg_items),
        "fee_known": all(it["currency_priced"] for it in leg_items),
        "qty_base": f2(tot_q, 6),
        "avg_price": f2(avg_p, 6),
        "notional_usd": f2(tot_not, 2),
        "maker_notional_usd": f2(m_not, 2),
        "taker_notional_usd": f2(t_not, 2),
        "time_sec": int(t_leg),
        "time_bj": fmt_bj(t_leg, "%m-%d %H:%M:%S") if t_leg > 0 else "—",
        "gross_fee_usd": float(g_fee),
        "maker_fee_usd": float(m_fee),
        "taker_fee_usd": float(t_fee),
        "maker_rebate_usd": float(m_reb),
        "taker_rebate_usd": float(t_reb),
        "maker_settled_rebate_usd": float(sum(it["settled_reb_usd"] for it in leg_items if it["role"] == "maker")),
        "taker_settled_rebate_usd": float(sum(it["settled_reb_usd"] for it in leg_items if it["role"] != "maker")),
        "fee_bps": f2(bps, 2),
        "fee_asset": f_asset,
        "bnb_fee_qty": float(bnb_q),
        "bnb_discount_saved_usd": float(bnb_saved),
        "settled_rebate_usd": float(s_reb),
        "pending_rebate_usd": float(p_reb),
        "net_fee_usd": float(g_fee - eff_reb),
        "rebate_pct": f2(reb_pct, 2),
        "rebate_status": r_stat,
        "rebate_settled_bj": fmt_bj(last_reb_s, "%m-%d %H:%M") if last_reb_s > 0 else "",
    }


def build_binance_fee_matrix_row(
    bundle: VenueLedgerBundle,
    range_trades: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    ex = bundle.exchange_card
    bn_live_rebate_rate: Decimal = bundle.fee_context.get("live_rebate_rate", Decimal("0"))
    bn_all = aggregate_trade_legs_decimal(range_trades)
    bn_crypto_recs = [r for r in range_trades if str(r.get("symbol") or "").split("_")[0] not in STOCK_COMMODITY_BASES]
    bn_stock_recs = [r for r in range_trades if str(r.get("symbol") or "").split("_")[0] in STOCK_COMMODITY_BASES]
    bn_c = aggregate_trade_legs_decimal(bn_crypto_recs)
    bn_s = aggregate_trade_legs_decimal(bn_stock_recs)

    bn_m_gross_bps = (bn_all["m_fee"] / bn_all["m_not"] * Decimal("10000")) if bn_all["m_not"] > 0 else Decimal("0")
    bn_m_net_bps = (bn_all["m_net"] / bn_all["m_not"] * Decimal("10000")) if bn_all["m_not"] > 0 else Decimal("0")
    bn_t_gross_bps = (bn_all["t_fee"] / bn_all["t_not"] * Decimal("10000")) if bn_all["t_not"] > 0 else Decimal("0")
    bn_t_net_bps = (bn_all["t_net"] / bn_all["t_not"] * Decimal("10000")) if bn_all["t_not"] > 0 else Decimal("0")

    bn_c_m_net_rate = (bn_c["m_net"] / bn_c["m_not"]) if bn_c["m_not"] > 0 else Decimal("0")
    bn_s_m_net_rate = (bn_s["m_net"] / bn_s["m_not"]) if bn_s["m_not"] > 0 else Decimal("0")
    bn_savings = (
        (max(Decimal("0"), bn_c["t_net"] - bn_c["t_not"] * bn_c_m_net_rate) if bn_c["m_not"] > 0 else Decimal("0"))
        + max(Decimal("0"), bn_s["t_net"] - bn_s["t_not"] * bn_s_m_net_rate)
    )
    bn_overall_reb_pct = (
        (bn_all["tot_reb"] / bn_all["g_fee"] * Decimal("100"))
        if bn_all["g_fee"] > 0
        else (bn_live_rebate_rate * Decimal("100"))
    )
    bn_base_before_bnb = bn_all["g_fee"] + bn_all["disc_saved"]
    bn_combined_relief_pct = (
        ((bn_all["disc_saved"] + bn_all["tot_reb"]) / bn_base_before_bnb * Decimal("100"))
        if bn_base_before_bnb > 0
        else Decimal("0")
    )

    blended_gross_bps = (bn_all["g_fee"] / bn_all["tot_not"] * Decimal("10000")) if bn_all["tot_not"] > 0 else Decimal("0")
    blended_net_bps = (max(Decimal("0"), bn_all["tot_net"]) / bn_all["tot_not"] * Decimal("10000")) if bn_all["tot_not"] > 0 else Decimal("0")

    return {
        "venue_id": "binance",
        "display_name": ex["display_name"],
        "display_name_zh": ex["display_name_zh"],
        "color_token": ex["color_token"],
        "trade_count": len(range_trades),
        "maker_gross_bps": f2(bn_m_gross_bps, 2),
        "maker_net_bps": f2(bn_m_net_bps, 2),
        "taker_gross_bps": f2(bn_t_gross_bps, 2),
        "taker_net_bps": f2(bn_t_net_bps, 2),
        "maker_bps_known": bool(bn_all["m_not"] > 0),
        "taker_bps_known": bool(bn_all["t_not"] > 0),
        "blended_gross_bps": f2(blended_gross_bps, 2),
        "blended_net_bps": f2(blended_net_bps, 2),
        "gross_fee_usd": f2(bn_all["g_fee"], 2),
        "discount_saved_usd": f2(bn_all["disc_saved"], 2),
        "discount_label": "BNB",
        "rebate_usd": f2(bn_all["tot_reb"], 2),
        "rebate_pct": f2(bn_overall_reb_pct, 1),
        "net_fee_usd": f2(bn_all["tot_net"], 2),
        "combined_relief_pct": f2(bn_combined_relief_pct, 1),
        "potential_maker_savings_usd": f2(bn_savings, 2),
    }
