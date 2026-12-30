"""Independent actuarial accounting engine for EasiCoin (`venue_id = 'easicoin'`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
    VenueLedgerBundle,
    VenueStockBundle,
)
from opentradeledger.adapters.easicoin.executions import _build_easicoin_closed_records
from opentradeledger.adapters.easicoin.rebates import rebate_transfers
from opentradeledger.adapters.easicoin.reconciliation import (
    EC_PENDING_REBATE_WINDOW_SEC as EC_PENDING_REBATE_WINDOW_SEC,
)
from opentradeledger.adapters.easicoin.reconciliation import _reconcile_easicoin_rebates_and_principal
from opentradeledger.adapters.stock_channels import (
    classify_spot_stock_token,
    reconstruct_spot_cost_basis,
)
from opentradeledger.adapters.stock_flows import equity_fill_row
from opentradeledger.core.position_lifecycle import trade_daily_amounts
from opentradeledger.core.venue_primitives import (
    STOCK_COMMODITY_BASES,
    USD_CASH_ASSETS,
    aggregate_trade_legs_decimal,
    build_spot_wallet_balances,
    build_venue_stock_perpetuals,
    clamp_reconcile_streams_to_target,
    dec,
    f2,
    fmt_bj,
    norm_ms,
    norm_sec,
    normalize_contract_symbol,
    normalize_internal_record_to_public_trade,
    spot_holdings_from_wallets,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


def _build_ec_price_map(tickers: Any) -> dict[str, Decimal]:
    px_map: dict[str, Decimal] = {
        "USDT": Decimal("1"),
        "USDC": Decimal("1"),
        "USD1": Decimal("1"),
        "USD": Decimal("1"),
    }
    if isinstance(tickers, Mapping):
        items = [{"symbol": k, "last_price": v} for k, v in tickers.items()]
    elif isinstance(tickers, Sequence):
        items = [x for x in tickers if isinstance(x, Mapping)]
    else:
        items = []

    for tk in items:
        sym = str(tk.get("symbol") or "").upper()
        lp = dec(tk.get("last_price"))
        if lp <= 0:
            continue
        if sym.endswith("USDT") and len(sym) > 4:
            base = sym[:-4]
        else:
            base = sym
        for pfx in ("1000000", "100000", "10000", "1000", "100"):
            if base.startswith(pfx) and len(base) > len(pfx):
                px_map.setdefault(base[len(pfx):], lp / Decimal(pfx))
                break
        px_map[base] = lp
    return px_map


def extract_easicoin_spot_prices(store: "LedgerStore") -> dict[str, float]:
    lb = store.venue_scope("easicoin").get_kv("live_bundle", {}) or {}
    if not isinstance(lb, dict):
        return {}
    px_map = _build_ec_price_map(lb.get("tickers"))
    return {k: float(v) for k, v in px_map.items() if v > 0 and k not in ("USDT", "USDC", "USD1", "USD")}


def _transfer_completed(row: Mapping[str, Any]) -> bool:
    status = row.get("transfer_status")
    if status in (None, ""):
        status = row.get("status")
    return str(status).strip().lower() in {"1", "success", "completed", "ok"}


def _stock_cash_rows(bundle: Mapping[str, Any], meta: AdapterMeta, uid: str) -> list[dict[str, Any]]:
    cash_rows = {}
    # Older snapshots stored the same native bills under the spot asset.
    bills = list(bundle.get("spot_stock_bills") or [])
    for records in (bundle.get("spot_stock_fills") or {}).values():
        bills.extend(records or [])
    for bill in bills:
        if not isinstance(bill, Mapping) or (bill.get("userid") and str(bill["userid"]) != uid):
            continue
        asset = str(bill.get("token_name") or bill.get("coin") or "").strip().upper()
        if not classify_spot_stock_token(asset, exchange="EASICOIN"):
            continue
        kind = str(bill.get("flow_type") or "").upper()
        side = {"BALANCE_FLOW_SPOT_BUY": "buy", "BALANCE_FLOW_SPOT_SELL": "sell"}.get(kind)
        units = dec(bill.get("change"))
        if side is None or (side == "buy" and units <= 0) or (side == "sell" and units >= 0):
            continue
        row = equity_fill_row(meta, channel="spot_bill", trade_id=bill.get("flow_id"),
                              time_ms=norm_ms(bill.get("create_time")), symbol=asset, side=side,
                              qty=abs(units), quote_asset="")
        if row:
            cash_rows[row["flow_id"]] = row
    return list(cash_rows.values())


def build_easicoin_venue_ledger(
    store: "LedgerStore",
    meta: AdapterMeta,
    *,
    journals: Mapping[str, Mapping[str, Any]],
    now_s: float,
    global_spot_prices: Mapping[str, float] | None = None,
) -> VenueLedgerBundle | None:
    scope = store.venue_scope("easicoin")
    ec_lb = scope.get_kv("live_bundle", None)
    closed_pnl_rows = scope.load_records("closed_pnl", desc=True)
    fills = scope.load_records("fills", desc=True)
    orders = scope.load_records("orders", desc=True)
    transfers = scope.load_records("transfers", desc=True)

    if not ec_lb and not closed_pnl_rows and not transfers:
        return None
    ec_lb = ec_lb if isinstance(ec_lb, dict) else {}

    ec_uid = str(ec_lb.get("userid") or ec_lb.get("uid") or "")
    ec_px_map = _build_ec_price_map(ec_lb.get("tickers"))
    for gs_sym, gs_px in (global_spot_prices or {}).items():
        gs_u = str(gs_sym or "").strip().upper()
        gs_d = dec(gs_px, "0")
        if gs_u and gs_d > 0:
            ec_px_map.setdefault(gs_u, gs_d)
    for usd_c in USD_CASH_ASSETS:
        ec_px_map.setdefault(usd_c, Decimal("1"))
    ec_closed_records = _build_easicoin_closed_records(
        closed_pnl_rows=closed_pnl_rows,
        fills=fills,
        orders=orders,
        journals=journals,
        positions=ec_lb.get("futures_positions") or [],
    )

    # Spot / Funding 1:1 Tokenized Stocks on EasiCoin
    ec_sb = ec_lb.get("stock_bundle") or {}
    ec_qty_by_tok: dict[str, Decimal] = defaultdict(Decimal)
    for fnd in ec_lb.get("funding_balances") or []:
        if isinstance(fnd, Mapping):
            c_f = str(fnd.get("coin") or "").strip().upper()
            q_f = dec(fnd.get("total_equity") or fnd.get("available_balance") or fnd.get("balance"))
            if q_f > 0 and classify_spot_stock_token(c_f, exchange="EASICOIN"):
                ec_qty_by_tok[c_f] += q_f
    for spb in ec_lb.get("spot_balances") or []:
        if isinstance(spb, Mapping):
            c_s = str(spb.get("token_name") or spb.get("coin") or "").strip().upper()
            q_s = dec(spb.get("balance") or spb.get("available"))
            if q_s > 0 and classify_spot_stock_token(c_s, exchange="EASICOIN"):
                ec_qty_by_tok[c_s] += q_s

    ec_sp_fills = ec_sb.get("spot_stock_fills") or {}
    stk_holdings: list[dict[str, Any]] = []
    ec_spot_stk_val = Decimal("0")
    ec_stock_net_usd = Decimal("0")
    ec_stk_fees = Decimal("0")
    ec_stk_upnl = Decimal("0")
    for c_ec, q_ec in sorted(ec_qty_by_tok.items()):
        t_info = classify_spot_stock_token(c_ec, exchange="EASICOIN")
        if t_info and q_ec > 0:
            px_ec = ec_px_map.get(c_ec, Decimal("0"))
            val_ec = q_ec * px_ec
            recon = reconstruct_spot_cost_basis(
                fills=ec_sp_fills.get(c_ec) or [],
                current_qty=q_ec,
                current_price=px_ec,
                token_symbol=c_ec,
                quote_price_map=ec_px_map,
            )
            ec_spot_stk_val += val_ec
            ec_stock_net_usd += recon["net_pnl_usd"]
            ec_stk_fees += recon["total_fee_usd"]
            ec_stk_upnl += recon["unrealized_pnl_usd"]
            stk_holdings.append(
                {
                    "venue_id": "easicoin",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "symbol": t_info["token_symbol"],
                    "underlying": t_info["underlying"],
                    "name": t_info["name"],
                    "channel": "1:1 Stock Token",
                    "channel_zh": "1:1美股代币",
                    "shares": f2(q_ec, 6),
                    "avg_cost_usd": f2(recon["avg_cost_usd"], 2),
                    "current_price_usd": f2(px_ec, 2),
                    "market_value_usd": f2(val_ec, 2),
                    "pnl_usd": f2(recon["unrealized_pnl_usd"], 2),
                    "pnl_pct": f2(recon["pnl_pct"], 2),
                }
            )

    ec_futures_equity_usd = Decimal("0")
    ec_futures_available_usd = Decimal("0")
    ec_unrealized_usd = Decimal("0")
    for fb in ec_lb.get("futures_balances") or []:
        if str(fb.get("coin") or "").upper() in ("USDT", "USDC", "USD"):
            ec_futures_equity_usd += dec(fb.get("equity") or fb.get("wallet_balance"))
            ec_futures_available_usd += dec(fb.get("available_balance"))
            ec_unrealized_usd += dec(fb.get("unrealised_pnl"))

    ec_funding_usdt_usd = Decimal("0")
    ec_funding_tokens_usd = Decimal("0")
    raw_spot_rows: list[tuple[str, float, float, str]] = []
    for fnd in ec_lb.get("funding_balances") or []:
        qty_f = dec(fnd.get("total_equity") or fnd.get("available_balance") or fnd.get("balance"))
        if qty_f <= 0:
            continue
        coin_f = str(fnd.get("coin") or fnd.get("token_name") or "").upper()
        raw_spot_rows.append((coin_f, float(qty_f), 0.0, "FUNDING"))
        if coin_f in ("USDT", "USDC", "USD1", "USD"):
            ec_funding_usdt_usd += qty_f
        else:
            ec_funding_tokens_usd += qty_f * ec_px_map.get(coin_f, Decimal("0"))

    ec_spot_usdt_usd = Decimal("0")
    ec_spot_tokens_usd = Decimal("0")
    for spb in ec_lb.get("spot_balances") or []:
        qty_s = dec(spb.get("balance") or spb.get("available"))
        if qty_s <= 0:
            continue
        coin_s = str(spb.get("token_name") or spb.get("coin") or "").upper()
        raw_spot_rows.append((coin_s, float(qty_s), 0.0, "SPOT"))
        if coin_s in ("USDT", "USDC", "USD1", "USD"):
            ec_spot_usdt_usd += qty_s
        else:
            ec_spot_tokens_usd += qty_s * ec_px_map.get(coin_s, Decimal("0"))

    ec_raw_tokens_usd = ec_funding_tokens_usd + ec_spot_tokens_usd
    ec_non_usdt_tokens_usd = max(Decimal("0"), ec_raw_tokens_usd - ec_spot_stk_val)
    ec_total_equity_usd = ec_futures_equity_usd + ec_funding_usdt_usd + ec_funding_tokens_usd + ec_spot_usdt_usd + ec_spot_tokens_usd
    has_easicoin = bool(ec_uid or ec_total_equity_usd > 0 or ec_closed_records or transfers)
    if not has_easicoin:
        return None

    # Pending, failed, and unverified legacy rows remain archived for later reconciliation.
    transfers = [tr for tr in transfers if _transfer_completed(tr)]
    transfer_options = rebate_transfers(scope, transfers)
    funding_usdt_events = scope.get_kv("funding_usdt_events") or []
    ec_principal_usd, ec_live_rebate_rate, principal_basis = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=ec_closed_records,
        easicoin_transfers=transfers,
        ec_funding_usdt_usd=ec_funding_usdt_usd,
        ec_spot_usdt_usd=ec_spot_usdt_usd,
        ec_futures_equity_usd=ec_futures_equity_usd,
        ec_unrealized_usd=ec_unrealized_usd,
        now_f=now_s,
        confirmed_transfers=transfer_options,
        funding_usdt_events=funding_usdt_events if isinstance(funding_usdt_events, list) else (),
    )

    public_trades = [
        normalize_internal_record_to_public_trade(
            r,
            venue_id="easicoin",
            venue_name=meta.display_name,
            venue_name_zh=meta.display_name_zh,
            color_token=meta.color_token,
        )
        for r in ec_closed_records
    ]

    for trade, record in zip(public_trades, ec_closed_records, strict=True):
        if record.get("rebate_basis") == "account_allocation":
            trade["account_allocated_rebate_usd"] = record["settled_rebate_usd"]
        if record.get("funding_by_day"):
            trade["funding_pnl_usd"] = record["funding_pnl_usd"]

    # Open positions
    ec_sl_protected: set[str] = set()
    for eoo in ec_lb.get("futures_open_orders") or []:
        ec_c = normalize_contract_symbol(str(eoo.get("symbol") or ""))
        if str(eoo.get("stop_order_type") or "") in ("StopLoss", "Stop") and ec_c:
            ec_sl_protected.add(ec_c)

    open_positions: list[dict[str, Any]] = []
    for ep in ec_lb.get("futures_positions") or []:
        ec_sz = abs(dec(ep.get("size") or ep.get("qty")))
        if ec_sz == 0:
            continue
        ec_c = normalize_contract_symbol(str(ep.get("symbol") or ""))
        p_side_raw = str(ep.get("side") or "").lower()
        p_idx = int(float(ep.get("position_idx") or 0))
        is_short_pos = p_side_raw in ("sell", "short") or (p_side_raw == "" and p_idx == 2)
        entry_px_ec = dec(ep.get("entry_price") or ep.get("avg_price"))
        mark_px_ec = dec(ep.get("mark_price")) or ec_px_map.get(ec_c.replace("_USDT", ""), entry_px_ec)
        liq_px_ec = dec(ep.get("liq_price") or ep.get("bust_price"))
        unreal_ec = dec(ep.get("unrealised_pnl"))
        notional_ec = f2(ec_sz * mark_px_ec, 2)
        upnl_2dp = f2(unreal_ec, 2)
        try:
            lev = max(1.0, float(ep.get("leverage") or 1.0))
        except (TypeError, ValueError):
            lev = 1.0
        uroi = round((upnl_2dp / (notional_ec / lev)) * 100.0, 2) if notional_ec > 0 else 0.0
        open_positions.append(
            {
                "venue_id": "easicoin",
                "venue_name": meta.display_name,
                "color_token": meta.color_token,
                "symbol": ec_c,
                "side": "SHORT" if is_short_pos else "LONG",
                "leverage": lev,
                "qty": f2(ec_sz, 6),
                "notional_usd": notional_ec,
                "entry_price": f2(entry_px_ec, 4),
                "mark_price": f2(mark_px_ec, 4),
                "liq_price": f2(liq_px_ec, 4),
                "unrealized_pnl_usd": upnl_2dp,
                "unrealized_roi_pct": uroi,
                "has_stop_order": (ec_c in ec_sl_protected) or (dec(ep.get("stop_loss")) > 0),
            }
        )

    # Copy trading detection
    copy_eq = dec(ec_lb.get("copy_equity") or ec_lb.get("copy_trading_equity"))
    copy_transfers: list[dict[str, Any]] = []
    copy_inv = Decimal("0")
    copy_red = Decimal("0")
    for tr in transfers:
        fw = str(tr.get("from_wallet") or tr.get("from_account_type") or "").strip().upper()
        tw = str(tr.get("to_wallet") or tr.get("to_account_type") or "").strip().upper()
        tp_s = str(tr.get("type") or tr.get("transfer_type") or "").strip().upper()
        if str(tr.get("coin") or "USDT").strip().upper() not in ("USDT", "USDC", "USD"):
            continue
        amt = abs(dec(tr.get("amount")))
        if amt <= 0:
            continue
        ts_s = norm_sec(tr.get("time") or tr.get("created_at"))
        is_to_copy = any(k in tw or k in tp_s for k in ("COPY", "FOLLOW", "TRACE", "BOT", "STRATEGY"))
        is_from_copy = any(k in fw for k in ("COPY", "FOLLOW", "TRACE", "BOT", "STRATEGY"))
        if is_to_copy and not is_from_copy:
            copy_inv += amt
            copy_transfers.append(
                {
                    "venue_id": "easicoin",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(ts_s),
                    "time_str": fmt_bj(ts_s, "%Y-%m-%d %H:%M"),
                    "direction": "Transfer to EasiCoin Copy Pool",
                    "direction_zh": "划入易币跟单本金",
                    "amount_usd": f2(amt, 2),
                }
            )
        elif is_from_copy:
            copy_red += amt
            copy_transfers.append(
                {
                    "venue_id": "easicoin",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(ts_s),
                    "time_str": fmt_bj(ts_s, "%Y-%m-%d %H:%M"),
                    "direction": "Withdraw from EasiCoin Copy Pool",
                    "direction_zh": "易币跟单本金转回",
                    "amount_usd": f2(amt, 2),
                }
            )
    copy_transfers.sort(key=lambda x: x["time_sec"], reverse=True)
    has_ec_ct = bool(copy_transfers or copy_eq > Decimal("0.01"))
    is_ct_active = copy_eq > Decimal("0.01") or (copy_inv > copy_red and copy_red == 0)
    copy_book_pnl = (copy_red + copy_eq - copy_inv) if copy_inv > 0 else Decimal("0")
    ec_copy_platform = (
        {
            "venue_id": "easicoin",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "status": "ACTIVE" if is_ct_active else "SETTLED",
            "invested_usd": f2(copy_inv, 2),
            "equity_usd": f2(copy_eq, 2),
            "book_pnl_usd": f2(copy_book_pnl, 2),
            "rebate_usd": 0.0,
            "combined_pnl_usd": f2(copy_book_pnl, 2),
            "rebate_count": 0,
        }
        if has_ec_ct
        else None
    )

    # Conservation Law
    ec_book_sum_usd = sum((dec(r["gate_book_pnl_usd"]) for r in ec_closed_records), Decimal("0"))
    confirmed_total = sum((dec(r["settled_rebate_usd"]) for r in ec_closed_records), Decimal("0"))
    ec_closed_sum_usd = sum((dec(r["realized_net_pnl_usd"]) for r in ec_closed_records), Decimal("0"))
    ec_futures_net_usd = ec_closed_sum_usd + ec_unrealized_usd

    transfer_gap = any(str(w).startswith("transfers:") for w in ec_lb.get("_warnings") or [])
    use_equity_difference = not transfer_gap and (ec_total_equity_usd > 0 or ec_principal_usd != 0)
    if use_equity_difference:
        ec_net_pnl_usd = ec_total_equity_usd - ec_principal_usd
        ec_adj_usd = ec_net_pnl_usd - (ec_futures_net_usd + ec_stock_net_usd + ec_non_usdt_tokens_usd)
    else:
        ec_net_pnl_usd = ec_futures_net_usd + ec_stock_net_usd
        ec_adj_usd = Decimal("0")

    eq_2dp = f2(ec_total_equity_usd, 2)
    prin_2dp = f2(ec_principal_usd, 2)
    pnl_2dp = round(eq_2dp - prin_2dp, 2) if use_equity_difference else f2(ec_net_pnl_usd, 2)

    reconcile_streams: list[dict[str, Any]] = [
        {
            "key": "easicoin_futures",
            "title_zh": "易币 (EasiCoin) 合约实收净盈亏",
            "label_zh": "易币 (EasiCoin) 合约实收净盈亏",
            "detail": f"{len(ec_closed_records)} closed trades {ec_book_sum_usd:+.2f} U, confirmed rebates {confirmed_total:+.2f} U, open positions {ec_unrealized_usd:+.2f} U",
            "detail_zh": f"易币 {len(ec_closed_records)} 笔平仓结算 {ec_book_sum_usd:+.2f} U，已确认返佣 {confirmed_total:+.2f} U，持仓浮盈 {ec_unrealized_usd:+.2f} U",
            "amount_usd": f2(ec_futures_net_usd, 2),
        }
    ]
    if abs(ec_stock_net_usd) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "easicoin_stock",
                "title_zh": "易币 (EasiCoin) 美股代币净损益",
                "label_zh": "易币 (EasiCoin) 美股代币净损益",
                "detail_zh": f"1:1 美股代币市值 {ec_spot_stk_val:.2f} U · 净损益 {ec_stock_net_usd:+.2f} U",
                "amount_usd": f2(ec_stock_net_usd, 2),
            }
        )
    ec_tok_and_adj = ec_non_usdt_tokens_usd + ec_adj_usd if use_equity_difference else Decimal(0)
    if abs(ec_tok_and_adj) >= Decimal("0.01"):
        reconcile_streams.append(
            {
                "key": "easicoin_tokens_adj",
                "title_zh": "易币 (EasiCoin) 代币与未归因净值差额",
                "label_zh": "易币 (EasiCoin) 代币与未归因净值差额",
                "label": "EasiCoin Tokens and Unattributed Equity Changes",
                "detail": f"Tokens {ec_non_usdt_tokens_usd:.2f} U, unattributed equity change {ec_adj_usd:+.2f} U",
                "detail_zh": f"易币代币 {ec_non_usdt_tokens_usd:.2f} U，未归因净值差额 {ec_adj_usd:+.2f} U",
                "amount_usd": f2(ec_tok_and_adj, 2),
            }
        )
    reconcile_streams = clamp_reconcile_streams_to_target(
        reconcile_streams,
        pnl_2dp,
        fallback_key="easicoin_tokens_adj",
        fallback_label_zh="易币 (EasiCoin) 账户净值变动",
        fallback_detail_zh="易币资金与交易账户净值变动",
    )

    today_bj_str = fmt_bj(now_s, "%Y-%m-%d")
    ec_first_day = min(
        (r["close_date_bj"] for r in ec_closed_records if r.get("close_date_bj")),
        default=today_bj_str,
    )
    daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_comp: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for ec_r in ec_closed_records:
        for day, amount in trade_daily_amounts(ec_r, dec(ec_r["realized_net_pnl_usd"])).items():
            daily_pnl[day] += amount
            daily_comp[day]["easicoin_futures"] += amount
    if ec_unrealized_usd != 0:
        daily_pnl[today_bj_str] += ec_unrealized_usd
        daily_comp[today_bj_str]["easicoin_futures"] += ec_unrealized_usd
    if ec_stock_net_usd != 0:
        daily_pnl[ec_first_day] += ec_stock_net_usd
        daily_comp[ec_first_day]["easicoin_stock"] += ec_stock_net_usd
    if ec_tok_and_adj != 0:
        daily_pnl[ec_first_day] += ec_tok_and_adj
        daily_comp[ec_first_day]["easicoin_tokens_adj"] += ec_tok_and_adj

    px_float_map = {**(global_spot_prices or {}), **extract_easicoin_spot_prices(store)}
    wallet_balances = build_spot_wallet_balances(
        raw_spot_rows,
        venue_id="easicoin",
        venue_name=meta.display_name,
        color_token=meta.color_token,
        spot_prices=px_float_map,
        excluded_symbols={h["symbol"] for h in stk_holdings},
    )
    stock_perps = build_venue_stock_perpetuals(
        public_trades,
        venue_id="easicoin",
        venue_name=meta.display_name,
        venue_name_zh=meta.display_name_zh,
    )

    history_checked = scope.get_kv("trade_history_checked_v2")
    legacy_sync = history_checked is None and scope.get_kv("backfill_completed") is not None
    return VenueLedgerBundle(
        venue_id="easicoin",
        exchange_card={
            "venue_id": "easicoin",
            "display_name": meta.display_name,
            "display_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "connected": True,
            "equity_usd": eq_2dp,
            "net_principal_usd": prin_2dp,
            "net_principal_basis": principal_basis,
            "net_principal_incomplete": True,
            "trade_history_incomplete": legacy_sync or history_checked is False,
            "net_pnl_usd": pnl_2dp,
            "futures_equity_usd": f2(ec_futures_equity_usd, 2),
            "available_margin_usd": f2(ec_futures_available_usd, 2),
            "trade_count": len(public_trades),
            "rebate_rate_pct": f2(ec_live_rebate_rate * Decimal("100"), 1),
            "discount_rate_pct": 0.0,
            "capabilities": meta.capabilities.model_dump(),
        },
        trades=public_trades,
        open_positions=open_positions,
        spot_holdings=spot_holdings_from_wallets(wallet_balances),
        spot_wallet_balances=wallet_balances,
        reconcile_streams=reconcile_streams,
        daily_pnl=dict(daily_pnl),
        daily_components={d: dict(c) for d, c in daily_comp.items()},
        copy_trading=VenueCopyBundle(
            has_copy_trading=has_ec_ct,
            invested_usd=f2(copy_inv, 2) if has_ec_ct else 0.0,
            active_equity_usd=f2(copy_eq, 2) if has_ec_ct else 0.0,
            book_pnl_usd=f2(copy_book_pnl, 2) if has_ec_ct else 0.0,
            rebate_usd=0.0,
            combined_pnl_usd=f2(copy_book_pnl, 2) if has_ec_ct else 0.0,
            platform=ec_copy_platform,
            transfers=copy_transfers if has_ec_ct else [],
        ),
        stocks=VenueStockBundle(
            equity_usd=f2(ec_spot_stk_val, 2),
            unrealized_pnl_usd=f2(ec_stk_upnl, 2),
            non_perp_fees_usd=f2(ec_stk_fees, 4),
            holdings=stk_holdings,
            cash_ledger=_stock_cash_rows(ec_sb, meta, ec_uid),
            perpetuals=stock_perps,
        ),
        fee_context={
            "live_rebate_rate": ec_live_rebate_rate,
            "_rebate_cash": {
                "USDT": max(
                    sum((dec(r["amount"]) for r in transfer_options if r["confirmed"]), Decimal(0)),
                    sum((dec(r.get("settled_rebate_usd")) for r in ec_closed_records), Decimal(0)),
                ),
            },
        },
    )


def build_easicoin_fee_matrix_row(
    bundle: VenueLedgerBundle,
    range_trades: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    ex = bundle.exchange_card
    ec_live_rebate_rate: Decimal = bundle.fee_context.get("live_rebate_rate", Decimal("0"))
    ec_all = aggregate_trade_legs_decimal(range_trades)
    ec_crypto_recs = [r for r in range_trades if str(r.get("symbol") or "").split("_")[0] not in STOCK_COMMODITY_BASES]
    ec_stock_recs = [r for r in range_trades if str(r.get("symbol") or "").split("_")[0] in STOCK_COMMODITY_BASES]
    ec_c = aggregate_trade_legs_decimal(ec_crypto_recs)
    ec_s = aggregate_trade_legs_decimal(ec_stock_recs)

    ec_m_gross_bps = (ec_all["m_fee"] / ec_all["m_not"] * Decimal("10000")) if ec_all["m_not"] > 0 else Decimal("0")
    ec_m_net_bps = (ec_all["m_net"] / ec_all["m_not"] * Decimal("10000")) if ec_all["m_not"] > 0 else Decimal("0")
    ec_t_gross_bps = (ec_all["t_fee"] / ec_all["t_not"] * Decimal("10000")) if ec_all["t_not"] > 0 else Decimal("0")
    ec_t_net_bps = (ec_all["t_net"] / ec_all["t_not"] * Decimal("10000")) if ec_all["t_not"] > 0 else Decimal("0")

    ec_c_m_net_rate = (
        (ec_c["m_net"] / ec_c["m_not"])
        if ec_c["m_not"] > 0
        else (ec_c["t_net"] / ec_c["t_not"] if ec_c["t_not"] > 0 else Decimal("0"))
    )
    ec_s_m_net_rate = (ec_s["m_net"] / ec_s["m_not"]) if ec_s["m_not"] > 0 else Decimal("0")
    ec_savings = max(Decimal("0"), ec_c["t_net"] - ec_c["t_not"] * ec_c_m_net_rate) + max(
        Decimal("0"), ec_s["t_net"] - ec_s["t_not"] * ec_s_m_net_rate
    )
    ec_overall_reb_pct = (
        (ec_all["tot_reb"] / ec_all["g_fee"] * Decimal("100"))
        if ec_all["g_fee"] > 0
        else (ec_live_rebate_rate * Decimal("100"))
    )

    blended_gross_bps = (ec_all["g_fee"] / ec_all["tot_not"] * Decimal("10000")) if ec_all["tot_not"] > 0 else Decimal("0")
    blended_net_bps = (max(Decimal("0"), ec_all["tot_net"]) / ec_all["tot_not"] * Decimal("10000")) if ec_all["tot_not"] > 0 else Decimal("0")

    return {
        "venue_id": "easicoin",
        "display_name": ex["display_name"],
        "display_name_zh": ex["display_name_zh"],
        "color_token": ex["color_token"],
        "trade_count": len(range_trades),
        "maker_gross_bps": f2(ec_m_gross_bps, 2),
        "maker_net_bps": f2(ec_m_net_bps, 2),
        "taker_gross_bps": f2(ec_t_gross_bps, 2),
        "taker_net_bps": f2(ec_t_net_bps, 2),
        "maker_bps_known": bool(ec_all["m_not"] > 0),
        "taker_bps_known": bool(ec_all["t_not"] > 0),
        "blended_gross_bps": f2(blended_gross_bps, 2),
        "blended_net_bps": f2(blended_net_bps, 2),
        "gross_fee_usd": f2(ec_all["g_fee"], 2),
        "discount_saved_usd": 0.0,
        "discount_label": "",
        "rebate_usd": f2(ec_all["tot_reb"], 2),
        "rebate_pct": f2(ec_overall_reb_pct, 1),
        "net_fee_usd": f2(ec_all["tot_net"], 2),
        "combined_relief_pct": f2(ec_overall_reb_pct, 1),
        "potential_maker_savings_usd": f2(ec_savings, 2),
    }
