from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping

from opentradeledger.adapters.bitget.balances import funding_units
from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueStockBundle,
)
from opentradeledger.adapters.stock_channels import (
    US_EQUITY_TICKERS,
    _extract_fill_fields,
    classify_spot_stock_token,
    reconstruct_spot_cost_basis,
)
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_pct_clean,
)


def _build_bitget_stock_section(
    bg_lb: Mapping[str, Any],
    meta: AdapterMeta,
) -> tuple[VenueStockBundle, Decimal, Decimal, Decimal]:
    bg_sb = bg_lb.get("stock_bundle") or {}
    bg_tickers = bg_lb.get("spot_tickers") or {}
    bg_sp_acc = bg_sb.get("stockplus_account") or {}
    bg_sp_positions = bg_sb.get("stockplus_positions") or []
    bg_sp_execs = bg_sb.get("stockplus_executions") or []
    bg_sp_cfs = bg_sb.get("stockplus_cashflows") or []
    bg_sp_trs = bg_sb.get("stockplus_transfers") or []

    holdings: list[dict[str, Any]] = []
    cash_ledger: list[dict[str, Any]] = []
    spot_stk_val = Decimal("0")
    iso_stk_eq = Decimal("0")
    stock_net_pnl = Decimal("0")
    total_fees_usd = Decimal("0")
    total_upnl = Decimal("0")
    bg_pos_mkt_sum = Decimal("0")
    bg_pos_unr_sum = Decimal("0")

    for bp in bg_sp_positions:
        if not isinstance(bp, Mapping):
            continue
        vol_b = dec(bp.get("qty") or bp.get("position") or bp.get("holdVol") or bp.get("availableQty") or bp.get("volume"))
        if vol_b <= 0:
            continue
        cost_b = dec(bp.get("avgCostPrice") or bp.get("openAvgPrice") or bp.get("costPrice") or bp.get("avg_cost_price"))
        cur_b = dec(bp.get("marketPrice") or bp.get("lastPrice") or bp.get("currentPrice"))
        mkt_b = dec(bp.get("marketValue") or bp.get("positionValue")) or (vol_b * (cur_b or cost_b))
        if cur_b <= 0 and vol_b > 0:
            cur_b = mkt_b / vol_b
        unr_b = dec(bp.get("unrealizedPnl") or bp.get("unrealisedPnl") or bp.get("positionPnl")) or (mkt_b - vol_b * cost_b)
        pct_b = dec(bp.get("unrealizedPnlRate") or bp.get("pnlRate"))
        if pct_b == 0 and cost_b > 0:
            pct_b = (unr_b / (vol_b * cost_b)) * Decimal("100")
        bg_pos_mkt_sum += mkt_b
        bg_pos_unr_sum += unr_b
        sym_b = str(bp.get("symbol") or "").strip().upper()
        holdings.append(
            {
                "venue_id": "bitget",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "symbol": sym_b,
                "name": str(bp.get("name") or US_EQUITY_TICKERS.get(sym_b) or sym_b),
                "channel": "US Equity",
                "channel_zh": "美股正股",
                "shares": f2(vol_b, 4),
                "avg_cost_usd": f2(cost_b, 2),
                "current_price_usd": f2(cur_b, 2),
                "market_value_usd": f2(mkt_b, 2),
                "pnl_usd": f2(unr_b, 2),
                "pnl_pct": f2(pct_b, 2),
            }
        )

    bg_sp_eq = Decimal("0")
    if isinstance(bg_sp_acc, Mapping) and bg_sp_acc:
        bg_sp_eq = dec(
            bg_sp_acc.get("totalEquity")
            or bg_sp_acc.get("netLiquidationValue")
            or bg_sp_acc.get("usdtEquity")
            or bg_sp_acc.get("equity")
        )
        if bg_sp_eq <= 0:
            bg_sp_eq = dec(bg_sp_acc.get("cashBalance") or bg_sp_acc.get("available")) + bg_pos_mkt_sum
    elif bg_pos_mkt_sum > 0:
        bg_sp_eq = bg_pos_mkt_sum

    bg_exec_fees = Decimal("0")
    bg_exec_not = Decimal("0")
    for bex in bg_sp_execs:
        if isinstance(bex, Mapping):
            pf = _extract_fill_fields(bex, quote_price_map=bg_tickers)
            bg_exec_fees += pf["fee_usd"]
            bg_exec_not += pf["qty"] * pf["price"]
            total_fees_usd += pf["fee_usd"]

    bg_div_sum = Decimal("0")
    for bcf in bg_sp_cfs:
        if isinstance(bcf, Mapping):
            amt_cf = dec(bcf.get("amount") or bcf.get("change"))
            tp_cf = str(bcf.get("type") or bcf.get("bizType") or "CASH_FLOW").upper()
            if "DIV" in tp_cf:
                bg_div_sum += amt_cf

    bg_tr_net_in = Decimal("0")
    has_bg_sp_tr = False
    for btr in bg_sp_trs:
        if isinstance(btr, Mapping):
            amt_tr = abs(dec(btr.get("amount") or btr.get("size")))
            if amt_tr <= 0:
                continue
            has_bg_sp_tr = True
            dir_tr = str(btr.get("direction") or btr.get("type") or btr.get("toType") or "IN").upper()
            is_out = dir_tr in ("OUT", "WITHDRAW", "TO_SPOT", "TO_UTA") or "OUT" in dir_tr
            bg_tr_net_in += (-amt_tr if is_out else amt_tr)

    if bg_sp_eq > 0 or has_bg_sp_tr or bg_pos_unr_sum != 0:
        iso_stk_eq += bg_sp_eq
        total_upnl += bg_pos_unr_sum
        stock_net_pnl += (bg_sp_eq - bg_tr_net_in) if has_bg_sp_tr else (bg_pos_unr_sum + bg_div_sum - bg_exec_fees)

    bg_spot_qty_val: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    bg_uta = bg_lb.get("uta_assets")
    uta_arr = (bg_uta.get("assets") or bg_uta.get("list") or []) if isinstance(bg_uta, Mapping) else (bg_uta if isinstance(bg_uta, list) else [])
    for ca in uta_arr:
        if isinstance(ca, Mapping):
            c_nm = str(ca.get("coin") or "").strip()
            if classify_spot_stock_token(c_nm, exchange="BITGET"):
                q_c = dec(ca.get("equity") or ca.get("available") or ca.get("balance"))
                cu = c_nm.upper()
                v_c = dec(ca.get("usdtEquity")) or (q_c * dec(bg_tickers.get(cu)))
                if q_c > 0:
                    bg_spot_qty_val[cu][0] += q_c
                    bg_spot_qty_val[cu][1] += v_c
    for fa_r in bg_lb.get("funding_assets") or []:
        if isinstance(fa_r, Mapping):
            c_nm = str(fa_r.get("coin") or "").strip()
            if classify_spot_stock_token(c_nm, exchange="BITGET"):
                q_f = funding_units(fa_r)
                cu = c_nm.upper()
                if q_f > 0:
                    bg_spot_qty_val[cu][0] += q_f
                    bg_spot_qty_val[cu][1] += q_f * dec(bg_tickers.get(cu))

    bg_sp_fills_map = bg_sb.get("spot_stock_fills") or {}
    for cu, (q_tot, v_tot) in sorted(bg_spot_qty_val.items()):
        t_info = classify_spot_stock_token(cu, exchange="BITGET")
        if t_info and q_tot > 0:
            px_u = dec(bg_tickers.get(cu)) or ((v_tot / q_tot) if v_tot > 0 else Decimal("0"))
            val_u = v_tot if v_tot > 0 else (q_tot * px_u)
            recon = reconstruct_spot_cost_basis(
                fills=bg_sp_fills_map.get(cu) or [],
                current_qty=q_tot,
                current_price=px_u,
                token_symbol=cu,
                quote_price_map=bg_tickers,
            )
            spot_stk_val += val_u
            stock_net_pnl += recon["net_pnl_usd"] if px_u > 0 else recon["realized_pnl_usd"] - recon["total_fee_usd"]
            total_fees_usd += recon["total_fee_usd"]
            total_upnl += recon["unrealized_pnl_usd"] if px_u > 0 else Decimal("0")
            holdings.append(
                {
                    "venue_id": "bitget",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "symbol": t_info["token_symbol"],
                    "underlying": t_info["underlying"],
                    "name": t_info["name"],
                    "channel": "1:1 Stock Token",
                    "channel_zh": "1:1美股代币",
                    "shares": f2(q_tot, 6),
                    "avg_cost_usd": f2(recon["avg_cost_usd"], 2),
                    "current_price_usd": f2(px_u, 2) if px_u > 0 else None,
                    "market_value_usd": f2(val_u, 2) if px_u > 0 else None,
                    "pnl_usd": f2(recon["unrealized_pnl_usd"], 2) if px_u > 0 else None,
                    "pnl_pct": f2(recon["pnl_pct"], 2) if px_u > 0 else None,
                }
            )

    bg_fr_raw = bg_sb.get("spot_stock_fee_rate") if isinstance(bg_sb.get("spot_stock_fee_rate"), Mapping) else {}
    bg_obs_real_pct = (bg_exec_fees / bg_exec_not * Decimal("100")) if bg_exec_not > 0 else None
    has_bg_fr = bool(bg_fr_raw and (bg_fr_raw.get("makerFeeRate") is not None or bg_fr_raw.get("takerFeeRate") is not None))
    venue_fee_rate = None
    bg_m_pct = Decimal("0")
    bg_t_pct = Decimal("0")
    if has_bg_fr or bg_obs_real_pct is not None:
        bg_m_pct = dec(bg_fr_raw.get("makerFeeRate")) * Decimal("100") if has_bg_fr else (bg_obs_real_pct or Decimal("0"))
        bg_t_pct = dec(bg_fr_raw.get("takerFeeRate")) * Decimal("100") if has_bg_fr else (bg_obs_real_pct or Decimal("0"))
        venue_fee_rate = {
            "venue_id": "bitget",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "summary": f"Bitget {fmt_pct_clean(bg_m_pct)}",
            "summary_zh": f"Bitget rStock {fmt_pct_clean(bg_m_pct)}",
            "maker_fee_pct": f2(bg_m_pct, 3),
            "taker_fee_pct": f2(bg_t_pct, 3),
        }

    return (
        VenueStockBundle(
            equity_usd=f2(bg_sp_eq + spot_stk_val, 2),
            unrealized_pnl_usd=f2(total_upnl, 2),
            non_perp_fees_usd=f2(total_fees_usd, 4),
            maker_fee_pct=f2(bg_m_pct, 3),
            taker_fee_pct=f2(bg_t_pct, 3),
            venue_fee_rate=venue_fee_rate,
            holdings=holdings,
            cash_ledger=cash_ledger,
        ),
        spot_stk_val,
        iso_stk_eq,
        stock_net_pnl,
    )
