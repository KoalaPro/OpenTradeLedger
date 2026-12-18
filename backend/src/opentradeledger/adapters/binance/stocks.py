from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueStockBundle,
)
from opentradeledger.adapters.binance.equity_receipts import personal_equity_rows, stock_convert_rows
from opentradeledger.adapters.binance.hk_stocks import hk_cash_activity, hk_holdings
from opentradeledger.adapters.binance.stock_catalog import binance_stock_catalog
from opentradeledger.adapters.spot_trade_activity import spot_trade_cash_rows
from opentradeledger.adapters.stock_channels import (
    US_EQUITY_TICKERS,
    classify_spot_stock_token,
    reconstruct_spot_cost_basis,
)
from opentradeledger.adapters.stock_flows import equity_fill_row
from opentradeledger.adapters.stock_transfers import stock_transfer_rows
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_pct_clean,
    norm_ms,
)


def _build_binance_stock_section(
    bn_lb: Mapping[str, Any],
    meta: AdapterMeta,
    cashflows: Sequence[Mapping[str, Any]] = (),
) -> tuple[VenueStockBundle, Decimal, Decimal, Decimal]:
    """Return `(VenueStockBundle, bn_spot_stk_val, bn_iso_stk_eq, bn_stock_net_usd)`."""
    bn_sb = bn_lb.get("stock_bundle") or {}
    bn_tickers = bn_lb.get("spot_tickers") or {}
    bn_dyn_cat = binance_stock_catalog(bn_sb.get("tokenized_assets") or [])

    holdings: list[dict[str, Any]] = []
    spot_stk_val = Decimal("0")
    iso_stk_eq = Decimal("0")
    stock_net_pnl = Decimal("0")
    total_fees_usd = Decimal("0")
    total_upnl = Decimal("0")
    eq_notional_sum = Decimal("0")
    eq_fees_sum = Decimal("0")

    bn_eq_trades = bn_sb.get("equity_trades") or []
    bn_eq_quotes = bn_sb.get("equity_quotes") or {}
    bn_trades_by_sym: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for bt in bn_eq_trades:
        if isinstance(bt, Mapping) and bt.get("symbol"):
            bn_trades_by_sym[str(bt["symbol"]).strip().upper()].append(bt)

    bn_has_equity_wallet_row = any(
        any(k in str(w.get("walletName") or "").upper() for k in ("EQUITY", "STOCK"))
        and dec(w.get("balance")) > 0
        for w in (bn_lb.get("wallet_balances") or [])
        if isinstance(w, Mapping)
    )

    for sym_bn, sym_trades in sorted(bn_trades_by_sym.items()):
        tmp = reconstruct_spot_cost_basis(
            fills=sym_trades,
            current_qty=Decimal("0"),
            current_price=Decimal("0"),
            token_symbol=sym_bn,
            quote_price_map=bn_tickers,
        )
        net_sh = tmp["net_qty_from_fills"]
        q_obj = bn_eq_quotes.get(sym_bn) or {}
        live_q_px = dec(q_obj.get("lastPrice") or q_obj.get("price") or q_obj.get("bidPrice") or q_obj.get("askPrice"))
        recon_bn = reconstruct_spot_cost_basis(
            fills=sym_trades,
            current_qty=net_sh,
            current_price=live_q_px if live_q_px > 0 else tmp["avg_cost_usd"],
            token_symbol=sym_bn,
            quote_price_map=bn_tickers,
        )
        stock_net_pnl += recon_bn["net_pnl_usd"]
        total_fees_usd += recon_bn["total_fee_usd"]
        for pf in recon_bn["parsed_fills"]:
            eq_notional_sum += pf["qty"] * pf["price"]
            eq_fees_sum += pf["fee_usd"]
        if net_sh > Decimal("1e-8"):
            mkt_bn = recon_bn["market_value_usd"]
            total_upnl += recon_bn["unrealized_pnl_usd"]
            if not bn_has_equity_wallet_row:
                iso_stk_eq += mkt_bn
            holdings.append(
                {
                    "venue_id": "binance",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "symbol": sym_bn,
                    "name": US_EQUITY_TICKERS.get(sym_bn, sym_bn),
                    "channel": "US Equity",
                    "channel_zh": "美股正股",
                    "stock_market": "US",
                    "shares": f2(net_sh, 4),
                    "avg_cost_usd": f2(recon_bn["avg_cost_usd"], 2),
                    "current_price_usd": f2(live_q_px if live_q_px > 0 else recon_bn["avg_cost_usd"], 2),
                    "market_value_usd": f2(mkt_bn, 2),
                    "pnl_usd": f2(recon_bn["unrealized_pnl_usd"], 2),
                    "pnl_pct": f2(recon_bn["pnl_pct"], 2),
                }
            )

    hk_snapshot = bn_sb.get("hk_equity") or {}
    hk_positions = hk_holdings(meta, hk_snapshot, corporate_actions=bn_sb.get("corporate_actions") or [],
                              account_uid=str(bn_lb.get("uid") or ""))
    # HK shares live in the Funding wallet. The wallet total already includes them.
    holdings.extend(hk_positions)
    total_upnl += sum((dec(pos["pnl_usd"]) for pos in hk_positions), Decimal("0"))
    bn_sp_trades_map = bn_sb.get("spot_stock_trades") or {}
    cash_rows, hk_fees_usd, unconverted_fees = hk_cash_activity(meta, hk_snapshot)
    total_fees_usd += hk_fees_usd
    for bt in [*bn_eq_trades, *(bn_sb.get("equity_flow_trades") or [])]:
        if not isinstance(bt, Mapping):
            continue
        row = equity_fill_row(
            meta, channel="equity", symbol=bt.get("symbol"),
            trade_id=bt.get("executionId") or bt.get("tradeId") or bt.get("id"),
            side=str(bt.get("side") or "").lower(), qty=bt.get("qty") or bt.get("quantity"),
            time_ms=norm_ms(bt.get("executionAt") or bt.get("time") or bt.get("time_ms")),
            price=bt.get("price"), quote_amount=bt.get("total") or bt.get("quoteQty"),
            quote_asset=bt.get("quote") or bt.get("quoteAsset") or "",
            fee=bt.get("commission") or bt.get("fee"), fee_asset=bt.get("commissionAsset") or "",
        )
        if row:
            row["stock_market"] = "US"
            cash_rows[row["flow_id"]] = row
    flow_catalog = {**bn_dyn_cat, **binance_stock_catalog(bn_sb.get("flow_tokenized_assets") or [])}
    for trades in (bn_sp_trades_map, bn_sb.get("spot_flow_trades") or {}):
        for row in spot_trade_cash_rows(meta, trades, flow_catalog):
            cash_rows[row["flow_id"]] = row
    for sb_bn in bn_lb.get("spot_balances") or []:
        if not isinstance(sb_bn, Mapping):
            continue
        a_bn = str(sb_bn.get("asset") or "").strip().upper()
        q_bn = dec(sb_bn.get("free")) + dec(sb_bn.get("locked"))
        if q_bn <= 0:
            continue
        t_info = classify_spot_stock_token(a_bn, exchange="BINANCE", dynamic_catalog=bn_dyn_cat)
        if not t_info:
            continue
        px_bn = dec(bn_tickers.get(a_bn))
        val_bn = q_bn * px_bn
        recon_sp = reconstruct_spot_cost_basis(
            fills=bn_sp_trades_map.get(a_bn) or [],
            current_qty=q_bn,
            current_price=px_bn,
            token_symbol=a_bn,
            quote_price_map=bn_tickers,
        )
        spot_stk_val += val_bn
        hk_token = t_info.get("stock_market") == "HK"
        basis_known = not hk_token or (recon_sp["net_qty_from_fills"] == q_bn and recon_sp["avg_cost_usd"] > 0)
        pnl_known = basis_known and (not hk_token or px_bn > 0)
        if pnl_known:
            stock_net_pnl += recon_sp["net_pnl_usd"]
            total_upnl += recon_sp["unrealized_pnl_usd"]
        total_fees_usd += recon_sp["total_fee_usd"]
        holdings.append(
            {
                "venue_id": "binance",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "symbol": t_info["token_symbol"],
                "underlying": t_info["underlying"],
                "name": t_info["name"],
                "channel": "HK Stock Token" if hk_token else "1:1 Stock Token",
                "channel_zh": t_info["channel_zh"] if hk_token else "1:1美股代币",
                "stock_market": t_info.get("stock_market") or "US",
                "shares": f2(q_bn, 6),
                "avg_cost_usd": f2(recon_sp["avg_cost_usd"], 2) if basis_known else None,
                "current_price_usd": f2(px_bn, 2) if px_bn > 0 or not hk_token else None,
                "market_value_usd": f2(val_bn, 2) if px_bn > 0 or not hk_token else None,
                "pnl_usd": f2(recon_sp["unrealized_pnl_usd"], 2) if pnl_known else None,
                "pnl_pct": f2(recon_sp["pnl_pct"], 2) if pnl_known else None,
            }
        )

    bn_cr_raw = bn_sb.get("spot_commission_rates") if isinstance(bn_sb.get("spot_commission_rates"), Mapping) else {}
    bn_obs_real_pct = (eq_fees_sum / eq_notional_sum * Decimal("100")) if eq_notional_sum > 0 else None
    has_bn_cr = bool(bn_cr_raw and (bn_cr_raw.get("maker") is not None or bn_cr_raw.get("taker") is not None))
    venue_fee_rate = None
    bn_m_pct = Decimal("0")
    bn_t_pct = Decimal("0")
    if has_bn_cr or bn_obs_real_pct is not None:
        bn_m_pct = dec(bn_cr_raw.get("maker")) * Decimal("100") if has_bn_cr else (bn_obs_real_pct or Decimal("0"))
        bn_t_pct = dec(bn_cr_raw.get("taker")) * Decimal("100") if has_bn_cr else (bn_obs_real_pct or Decimal("0"))
        bn_bnb_on = bool((bn_lb.get("bnb_burn") or {}).get("spotBNBBurn"))
        zh_lbl = f"币安 {fmt_pct_clean(bn_m_pct)}" if bn_m_pct == bn_t_pct else f"币安 挂{fmt_pct_clean(bn_m_pct)}/吃{fmt_pct_clean(bn_t_pct)}"
        en_lbl = f"Binance {fmt_pct_clean(bn_m_pct)}" if bn_m_pct == bn_t_pct else f"Binance Maker {fmt_pct_clean(bn_m_pct)} / Taker {fmt_pct_clean(bn_t_pct)}"
        if bn_bnb_on:
            zh_lbl += " (BNB抵扣)"
            en_lbl += " (BNB Burn)"
        venue_fee_rate = {
            "venue_id": "binance",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "holding_channels": ["1:1 Stock Token", "HK Stock Token"] if has_bn_cr else ["US Equity"],
            "summary": en_lbl,
            "summary_zh": zh_lbl,
            "maker_fee_pct": f2(bn_m_pct, 3),
            "taker_fee_pct": f2(bn_t_pct, 3),
        }

    tot_eq_stk = sum((dec(h["market_value_usd"]) for h in holdings), Decimal("0"))
    return (
        VenueStockBundle(
            equity_usd=f2(tot_eq_stk, 2),
            unrealized_pnl_usd=f2(total_upnl, 2),
            non_perp_fees_usd=f2(total_fees_usd, 4),
            non_perp_fee_unconverted=unconverted_fees,
            maker_fee_pct=f2(bn_m_pct, 3),
            taker_fee_pct=f2(bn_t_pct, 3),
            venue_fee_rate=venue_fee_rate,
            holdings=holdings,
            cash_ledger=[*cash_rows.values(), *personal_equity_rows(meta, bn_sb, str(bn_lb.get("uid") or "")),
                         *stock_convert_rows(meta, cashflows, flow_catalog),
                         *stock_transfer_rows(meta, {"cashflows": cashflows}, catalog=flow_catalog)],
        ),
        spot_stk_val,
        iso_stk_eq,
        stock_net_pnl,
    )
