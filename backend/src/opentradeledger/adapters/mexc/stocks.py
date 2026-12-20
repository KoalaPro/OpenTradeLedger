from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueStockBundle,
)
from opentradeledger.adapters.spot_trade_activity import spot_trade_cash_rows
from opentradeledger.adapters.stock_channels import (
    _STOCK_SUBACCOUNT_NAMES,
    classify_spot_stock_token,
    reconstruct_spot_cost_basis,
)
from opentradeledger.adapters.stock_transfers import stock_transfer_rows
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    fmt_pct_clean,
    norm_ms,
    norm_sec,
)


def _build_mexc_stock_section(
    mx_lb: Mapping[str, Any],
    mexc_transfers: Sequence[Mapping[str, Any]],
    meta: AdapterMeta,
) -> tuple[VenueStockBundle, Decimal, Decimal, Decimal]:
    mx_sb = mx_lb.get("stock_bundle") or {}
    mx_tickers = mx_lb.get("spot_tickers") or {}
    catalog = mx_sb.get("tokenized_catalog")
    # Legacy catalog rows did not verify which spot market had the stock tag.
    mx_dyn_cat = {
        asset: row for asset, row in catalog.items()
        if isinstance(row, Mapping) and row.get("spot_pair") == f"{asset}USDT"
    } if isinstance(catalog, Mapping) else {}
    mx_sp_trades_map = mx_sb.get("spot_stock_trades") or {}

    holdings: list[dict[str, Any]] = []
    flow_catalog = dict(mx_dyn_cat)
    for asset, details in (mx_sb.get("flow_tokenized_catalog") or {}).items():
        if isinstance(details, Mapping) and details.get("spot_pair") == f"{asset}USDT":
            flow_catalog[asset] = details
    cash_rows = {}
    for trades in (mx_sp_trades_map, mx_sb.get("spot_flow_trades") or {}):
        for row in spot_trade_cash_rows(meta, trades, flow_catalog):
            cash_rows[row["flow_id"]] = row
    cash_ledger = [*cash_rows.values(), *stock_transfer_rows(meta, {"transfers": mexc_transfers}, catalog=flow_catalog)]
    spot_stk_val = Decimal("0")
    iso_stk_eq = Decimal("0")
    stock_net_pnl = Decimal("0")
    total_fees_usd = Decimal("0")
    total_upnl = Decimal("0")

    for sb_mx in mx_lb.get("spot_balances") or []:
        if not isinstance(sb_mx, Mapping):
            continue
        a_mx = str(sb_mx.get("asset") or "").strip().upper()
        q_mx = dec(sb_mx.get("free")) + dec(sb_mx.get("locked"))
        if q_mx <= 0:
            continue
        t_info = classify_spot_stock_token(a_mx, exchange="MEXC", dynamic_catalog=mx_dyn_cat)
        if not t_info:
            continue
        px_mx = dec(mx_tickers.get(a_mx))
        val_mx = q_mx * px_mx
        mx_fills = mx_sp_trades_map.get(a_mx) or []
        recon = reconstruct_spot_cost_basis(
            fills=mx_fills,
            current_qty=q_mx,
            current_price=px_mx,
            token_symbol=a_mx,
            quote_price_map=mx_tickers,
        )
        spot_stk_val += val_mx
        stock_net_pnl += recon["net_pnl_usd"] if px_mx > 0 else recon["realized_pnl_usd"] - recon["total_fee_usd"]
        total_fees_usd += recon["total_fee_usd"]
        total_upnl += recon["unrealized_pnl_usd"] if px_mx > 0 else Decimal("0")
        mx_fee_meta: dict[str, Any] = {}
        if mx_fills:
            mx_fee_meta["gross_fee_usd"] = f2(recon["total_fee_usd"], 6)
            mx_fee_meta["rebate_status"] = "ZERO_FEE" if recon["total_fee_usd"] == 0 else "NONE"
        holdings.append(
            {
                "venue_id": "mexc",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "symbol": t_info["token_symbol"],
                "underlying": t_info["underlying"],
                "name": t_info["name"],
                "channel": "1:1 Stock Token",
                "channel_zh": "1:1美股代币",
                "shares": f2(q_mx, 6),
                "avg_cost_usd": f2(recon["avg_cost_usd"], 2),
                "current_price_usd": f2(px_mx, 2) if px_mx > 0 else None,
                "market_value_usd": f2(val_mx, 2) if px_mx > 0 else None,
                "pnl_usd": f2(recon["unrealized_pnl_usd"], 2) if px_mx > 0 else None,
                "pnl_pct": f2(recon["pnl_pct"], 2) if px_mx > 0 else None,
                **mx_fee_meta,
            }
        )

    mx_rs_net_in = Decimal("0")
    for mtr in mexc_transfers:
        if not isinstance(mtr, Mapping) or str(mtr.get("_source") or "") != "universal_transfer":
            continue
        if str(mtr.get("status") or "SUCCESS").upper() not in ("SUCCESS", "COMPLETED", "CONFIRMED", ""):
            continue
        from_acc = str(mtr.get("fromAccountType") or "").strip().upper()
        to_acc = str(mtr.get("toAccountType") or "").strip().upper()
        if from_acc not in _STOCK_SUBACCOUNT_NAMES and to_acc not in _STOCK_SUBACCOUNT_NAMES:
            continue
        amt_m = abs(dec(mtr.get("amount")))
        cur_m = str(mtr.get("asset") or mtr.get("coin") or "USDT").strip().upper()
        px_m = Decimal("1") if cur_m in ("USDT", "USDC", "USDE", "FDUSD", "USD") else dec(mx_tickers.get(cur_m))
        val_m = amt_m * px_m
        if val_m <= 0:
            continue
        is_into_stock = to_acc in _STOCK_SUBACCOUNT_NAMES and from_acc not in _STOCK_SUBACCOUNT_NAMES
        mx_rs_net_in += val_m if is_into_stock else -val_m
        ts_ms = norm_ms(mtr.get("_time_ms") or mtr.get("timestamp"))
        transfer_id = mtr.get("tranId") or mtr.get("id") or mtr.get("_key")
        if not transfer_id:
            transfer_id = f"{ts_ms}:{from_acc}:{to_acc}:{cur_m}:{amt_m}"
        cash_ledger.append(
            {
                "venue_id": "mexc",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "time_str": fmt_bj(norm_sec(ts_ms), "%Y-%m-%d %H:%M"),
                "time_ms": ts_ms,
                "flow_id": f"mexc:transfer:{transfer_id}",
                "type": "Transfer into RealStocks" if is_into_stock else "Transfer out of RealStocks",
                "type_zh": "划入 RealStocks 美股账户" if is_into_stock else "RealStocks 美股账户转回",
                "symbol": cur_m,
                "change": f"{(amt_m if is_into_stock else -amt_m):+f} {cur_m}",
            }
        )

    mx_live_rs_eq = dec((mx_sb.get("realstocks_account") or {}).get("totalEquity"))
    if mx_live_rs_eq > 0:
        iso_stk_eq += mx_live_rs_eq
        if mx_rs_net_in > 0:
            stock_net_pnl += mx_live_rs_eq - mx_rs_net_in
    elif mx_rs_net_in > Decimal("0.01"):
        iso_stk_eq += mx_rs_net_in
        holdings.append(
            {
                "venue_id": "mexc",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "symbol": "REALSTOCKS",
                "name": "MEXC RealStocks Account",
                "channel": "US Equity",
                "channel_zh": "美股正股",
                "shares": f2(mx_rs_net_in, 2),
                "avg_cost_usd": 1.0,
                "current_price_usd": 1.0,
                "market_value_usd": f2(mx_rs_net_in, 2),
                "pnl_usd": 0.0,
                "pnl_pct": 0.0,
            }
        )

    mx_fr_raw = mx_sb.get("spot_stock_fee_rate") if isinstance(mx_sb.get("spot_stock_fee_rate"), Mapping) else {}
    has_mx_fr = bool(mx_fr_raw and (mx_fr_raw.get("makerCommission") is not None or mx_fr_raw.get("takerCommission") is not None))
    venue_fee_rate = None
    mx_m_pct = Decimal("0")
    mx_t_pct = Decimal("0")
    if has_mx_fr:
        mx_m_pct = dec(mx_fr_raw.get("makerCommission")) * Decimal("100")
        mx_t_pct = dec(mx_fr_raw.get("takerCommission")) * Decimal("100")
        venue_fee_rate = {
            "venue_id": "mexc",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "summary": f"MEXC {fmt_pct_clean(mx_m_pct)}",
            "summary_zh": f"MEXC {fmt_pct_clean(mx_m_pct)}",
            "maker_fee_pct": f2(mx_m_pct, 3),
            "taker_fee_pct": f2(mx_t_pct, 3),
        }

    return (
        VenueStockBundle(
            equity_usd=f2(iso_stk_eq + spot_stk_val, 2),
            unrealized_pnl_usd=f2(total_upnl, 2),
            non_perp_fees_usd=f2(total_fees_usd, 4),
            maker_fee_pct=f2(mx_m_pct, 3),
            taker_fee_pct=f2(mx_t_pct, 3),
            venue_fee_rate=venue_fee_rate,
            holdings=holdings,
            cash_ledger=cash_ledger,
        ),
        spot_stk_val,
        iso_stk_eq,
        stock_net_pnl,
    )
