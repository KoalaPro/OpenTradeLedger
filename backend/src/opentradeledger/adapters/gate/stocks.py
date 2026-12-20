from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueStockBundle,
)
from opentradeledger.adapters.gate.spot import spot_balances, spot_prices
from opentradeledger.adapters.gate.stock_flows import (
    native_fill_activity,
    reconcile_gate_stock_rebates,
    stock_fills,
    transaction_key,
    transaction_type_zh,
)
from opentradeledger.adapters.gate.stock_markets import (
    deal_key,
    deal_metadata,
    holding,
    order_id,
    quote_and_rate,
    receipt_market,
    receipt_unit,
)
from opentradeledger.adapters.stock_channels import (
    classify_spot_stock_token,
    reconstruct_spot_cost_basis,
)
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    fmt_pct_clean,
    norm_ms,
    norm_sec,
)


def _build_gate_stock_section(
    live_bundle: Mapping[str, Any],
    stock_orders: Sequence[Mapping[str, Any]],
    stock_deals: Sequence[Mapping[str, Any]],
    stock_transactions: Sequence[Mapping[str, Any]],
    partner_rebates: Sequence[Mapping[str, Any]],
    meta: AdapterMeta,
    *,
    archived_fills: Sequence[Mapping[str, Any]] = (),
    spot_account_book: Sequence[Mapping[str, Any]] = (),
    now_s: float = 0.0,
) -> tuple[VenueStockBundle, Decimal, Decimal, dict[str, dict[str, Any]]]:
    """Return `(VenueStockBundle, gate_spot_stk_val_dec, gate_spot_stk_net_dec, rebates_by_flow)`."""
    holdings: list[dict[str, Any]] = []
    cash_ledger: list[dict[str, Any]] = []
    total_fees_usd = Decimal("0")
    total_pos_pnl_usd = Decimal("0")
    spot_stk_val = Decimal("0")
    spot_stk_net = Decimal("0")

    stk_assets = live_bundle.get("stock_assets") or {}
    wt_details = ((live_bundle.get("wallet_total") or {}).get("details") or {})
    gate_real_eq = dec(stk_assets.get("equity") or (wt_details.get("tradfi_spot") or {}).get("amount"))
    total_pos_pnl_usd += dec(stk_assets.get("position_pnl"))

    for position in live_bundle.get("stock_positions") or []:
        row = holding(position, meta)
        if row:
            holdings.append(row)

    orders_by_id = {order_id(order): order for order in stock_orders if order_id(order)}
    unconverted_fees: dict[str, Decimal] = defaultdict(Decimal)
    seen_deals = set()
    for deal in stock_deals:
        key = deal_key(deal)
        if key and key in seen_deals:
            continue
        seen_deals.add(key)
        metadata = deal_metadata(deal, orders_by_id.get(str(deal.get("order_id") or "")))
        currency, rate = quote_and_rate(metadata)
        fee = abs(dec(deal.get("fee")))
        if rate is not None:
            total_fees_usd += fee * rate
        elif fee:
            unconverted_fees[currency or "UNKNOWN"] += fee

    all_token_fills = [*archived_fills, *stock_fills(live_bundle)]
    rebate_summary = reconcile_gate_stock_rebates(
        token_fills=all_token_fills,
        stock_deals=stock_deals,
        stock_orders=stock_orders,
        spot_account_book=spot_account_book,
        partner_rebates=partner_rebates,
        now_s=now_s,
    )
    rebates_by_flow = rebate_summary["by_flow_id"]
    rebates_by_symbol = rebate_summary["by_symbol"]

    executions, covered_receipts = native_fill_activity(meta, stock_deals, orders_by_id, stock_transactions)
    for row in executions:
        if row["flow_id"] in rebates_by_flow:
            row.update(rebates_by_flow[row["flow_id"]])
    tx_with_ms = [(row["time_ms"], row) for row in executions]
    for tx in stock_transactions:
        if transaction_key(tx) in covered_receipts:
            continue
        ts_ms = norm_ms(tx.get("time"))
        ts_t = norm_sec(ts_ms)
        tp_zh = transaction_type_zh(tx)
        market = receipt_market(tx, orders_by_id)
        tx_with_ms.append(
            (
                ts_ms,
                {
                    "venue_id": "gate",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_ms": ts_ms,
                    "flow_id": "gate:stock:" + transaction_key(tx),
                    **({"stock_market": market} if market else {}),
                    "time_str": fmt_bj(ts_t, "%Y-%m-%d %H:%M"),
                    "type": str(tx.get("type") or "Settlement"),
                    "type_zh": tp_zh,
                    "symbol": str(tx.get("symbol") or tx.get("asset") or "USDT"),
                    "change": f"{tx.get('change', '0')} {receipt_unit(tx, market)}".strip(),
                },
            )
        )
    tx_with_ms.sort(key=lambda pair: pair[0], reverse=True)
    cash_ledger = [row for _, row in tx_with_ms]

    coins = spot_balances(live_bundle)
    prices = spot_prices(live_bundle, coins)
    sp_trades = (live_bundle.get("spot_stock_bundle") or {}).get("trades") or {}
    history = defaultdict(dict)
    for fill in archived_fills:
        if fill.get("id"):
            history[fill.get("currency_pair")][str(fill["id"])] = fill
    for symbol, coin in coins.items():
        t_info = classify_spot_stock_token(symbol, exchange="GATE")
        if not t_info:
            continue
        qty_g = coin.qty
        px_g = prices.get(symbol, Decimal("0"))
        val_g = qty_g * px_g
        # The latest trades also appear in the archive. Only count each fill once.
        by_id = history[f"{symbol}_USDT"]
        fills = []
        for fill in sp_trades.get(symbol) or []:
            if fill.get("id"):
                by_id[str(fill["id"])] = fill
            else:
                fills.append(fill)
        fills.extend(by_id.values())
        recon = reconstruct_spot_cost_basis(
            fills=fills,
            current_qty=qty_g,
            current_price=px_g,
            token_symbol=t_info["token_symbol"],
        )
        spot_stk_val += val_g
        spot_stk_net += recon["realized_pnl_usd"] - recon["total_fee_usd"]
        total_fees_usd += recon["total_fee_usd"]
        if px_g:
            total_pos_pnl_usd += recon["unrealized_pnl_usd"]
            spot_stk_net += recon["unrealized_pnl_usd"]
        sym_reb = rebates_by_symbol.get(t_info["token_symbol"])
        holdings.append(
            {
                "venue_id": "gate",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "symbol": t_info["token_symbol"],
                "underlying": t_info["underlying"],
                "name": t_info["name"],
                "channel": "1:1 Stock Token",
                "channel_zh": "1:1美股代币",
                "shares": float(qty_g),
                "avg_cost_usd": f2(recon["avg_cost_usd"], 2),
                "current_price_usd": f2(px_g, 2) if px_g else None,
                "market_value_usd": f2(val_g, 2) if px_g else None,
                "pnl_usd": f2(recon["unrealized_pnl_usd"], 2) if px_g else None,
                "pnl_pct": f2(recon["pnl_pct"], 2) if px_g else None,
                **(sym_reb if sym_reb else ({"gross_fee_usd": f2(recon["total_fee_usd"], 6)} if recon["total_fee_usd"] > 0 else {})),
            }
        )

    stk_rebates_usd = rebate_summary["total_rebates_usd"]
    stk_rebate_count = rebate_summary["rebate_count"]

    gate_tier = int((live_bundle.get("account_detail") or {}).get("tier") or 0)
    gate_sfr_list = live_bundle.get("stock_fee_rates") or []
    gate_matched_fr = next(
        (r for r in gate_sfr_list if isinstance(r, Mapping) and dec(r.get("vip_level"), "-1") == gate_tier),
        None,
    )
    g_m_pct: Decimal | None = None
    g_t_pct: Decimal | None = None
    if isinstance(gate_matched_fr, Mapping) and (
        gate_matched_fr.get("maker_fee") is not None or gate_matched_fr.get("taker_fee") is not None
    ):
        g_m_pct = dec(gate_matched_fr.get("maker_fee")) * Decimal("100")
        g_t_pct = dec(gate_matched_fr.get("taker_fee")) * Decimal("100")

    venue_fee_rate = None
    if g_m_pct is not None and g_t_pct is not None:
        # /stock/fee-rate publishes the Korean and Japanese schedules only.
        zh_s = f"Gate 韩股/日股 {fmt_pct_clean(g_m_pct)}" if g_m_pct == g_t_pct else f"Gate 韩股/日股 挂{fmt_pct_clean(g_m_pct)}/吃{fmt_pct_clean(g_t_pct)}"
        en_s = f"Gate KR/JP {fmt_pct_clean(g_m_pct)}" if g_m_pct == g_t_pct else f"Gate KR/JP Maker {fmt_pct_clean(g_m_pct)} / Taker {fmt_pct_clean(g_t_pct)}"
        venue_fee_rate = {
            "venue_id": "gate",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "holding_channels": ["Korean Equity", "Japanese Equity"],
            "summary": en_s,
            "summary_zh": zh_s,
            "maker_fee_pct": f2(g_m_pct, 3),
            "taker_fee_pct": f2(g_t_pct, 3),
        }

    tot_stk_eq = gate_real_eq + spot_stk_val
    return (
        VenueStockBundle(
            equity_usd=f2(tot_stk_eq, 2),
            unrealized_pnl_usd=f2(total_pos_pnl_usd, 2),
            non_perp_fees_usd=f2(total_fees_usd, 4),
            non_perp_fee_unconverted={key: float(amount) for key, amount in unconverted_fees.items()},
            stock_rebates_usd=f2(stk_rebates_usd, 6),
            stock_rebate_count=stk_rebate_count,
            maker_fee_pct=f2(g_m_pct if g_m_pct is not None else Decimal("0.1"), 3),
            taker_fee_pct=f2(g_t_pct if g_t_pct is not None else Decimal("0.1"), 3),
            venue_fee_rate=venue_fee_rate,
            holdings=holdings,
            cash_ledger=cash_ledger,
        ),
        spot_stk_val,
        spot_stk_net,
        rebates_by_flow,
    )
