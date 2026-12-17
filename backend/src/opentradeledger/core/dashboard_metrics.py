"""Daily calendar, filtered equity and attribution from already reconciled venue ledgers."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from opentradeledger.adapters.base import BaseExchangeAdapter, VenueLedgerBundle
from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.core.account_partition import parse_adapter_id
from opentradeledger.core.position_lifecycle import exit_counts_by_day, trade_daily_amounts
from opentradeledger.core.venue_primitives import dec, f2, realized_trade_net, settled_trade_rebate


def date_matches_range(date_str: str, range_key: str, cutoff_day_bj: str) -> bool:
    rk = (range_key or "all").strip().lower()
    if rk == "all" or not rk:
        return True
    if len(rk) == 7 and rk[4] == "-" and rk[:4].isdigit() and rk[5:].isdigit():
        return date_str.startswith(rk)
    if cutoff_day_bj:
        return date_str >= cutoff_day_bj
    return True


def build_calendar(
    active_entries: list[tuple[BaseExchangeAdapter, VenueLedgerBundle]],
    all_trades_unfiltered: list[dict[str, Any]],
    today_bj_str: str,
) -> tuple[list[dict[str, Any]], Decimal]:
    all_daily_pnl: dict[str, Decimal] = defaultdict(Decimal)
    activity_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in all_trades_unfiltered:
        counts = exit_counts_by_day(trade)
        actual = trade.get("realized_pnl_usd", trade.get("realized_net_pnl_usd", trade["net_pnl_usd"]))
        daily = trade_daily_amounts(trade, dec(actual))
        for day in daily.keys() | counts.keys():
            activity_by_day[day].append({
                "trade_id": trade["trade_id"], "venue_id": trade["venue_id"],
                "symbol": trade["symbol"], "side": trade["side"],
                "amount_usd": f2(daily.get(day, Decimal("0")), 6) if trade.get("net_pnl_known", True) else None,
                "exit_count": counts.get(day, 0),
            })
    for _, b in active_entries:
        for d_k, v_dec in b.daily_pnl.items():
            all_daily_pnl[d_k] += v_dec

    calendar_days: list[dict[str, Any]] = []
    for d_sorted in sorted(all_daily_pnl.keys() | activity_by_day.keys()):
        d_val = all_daily_pnl[d_sorted]
        if abs(d_val) < Decimal("0.0005") and d_sorted != today_bj_str and not activity_by_day.get(d_sorted):
            continue
        calendar_days.append(
            {
                "date": d_sorted,
                "net_pnl_usd": f2(d_val, 2),
                "trade_count": sum(1 for row in activity_by_day[d_sorted] if row["exit_count"]),
                "trade_activity": activity_by_day[d_sorted],
            }
        )
    return calendar_days, all_daily_pnl.get(today_bj_str, Decimal("0"))


def build_equity_curve(
    active_entries: list[tuple[BaseExchangeAdapter, VenueLedgerBundle]],
    venue_scoped_all_time_trades: list[dict[str, Any]],
    *, sf_norm: str, vf_norm: str, rk_norm: str, cutoff_day_bj: str, today_bj_str: str,
) -> tuple[list[dict[str, Any]], Decimal]:
    curve_by_date: dict[str, dict[str, Decimal]] = {}
    if sf_norm not in ("ALL", ""):
        for tr in venue_scoped_all_time_trades:
            if str(tr["symbol"]).upper() != sf_norm:
                continue
            daily_net = trade_daily_amounts(tr, dec(tr.get("realized_net_pnl_usd", tr["net_pnl_usd"])))
            daily_book = trade_daily_amounts(tr, dec(tr["book_pnl_usd"]), include_rebates=False)
            for day, amount in daily_net.items():
                if date_matches_range(day, rk_norm, cutoff_day_bj):
                    bucket = curve_by_date.setdefault(day, {"delta": Decimal("0"), "book": Decimal("0")})
                    bucket["delta"] += amount
                    bucket["book"] += daily_book.get(day, Decimal("0"))
    else:
        scoped_bundles = [
            b for _, b in active_entries if (vf_norm == "all" or b.venue_id == vf_norm)
        ]
        merged_scoped_daily: dict[str, Decimal] = defaultdict(Decimal)
        for b in scoped_bundles:
            for d_k, v_dec in b.daily_pnl.items():
                merged_scoped_daily[d_k] += v_dec
        for d_k in sorted(merged_scoped_daily.keys()):
            v_dec = merged_scoped_daily[d_k]
            if abs(v_dec) < Decimal("0.0005") and d_k != today_bj_str:
                continue
            if date_matches_range(d_k, rk_norm, cutoff_day_bj):
                curve_by_date[d_k] = {"delta": v_dec, "book": v_dec}

    equity_curve: list[dict[str, Any]] = []
    run_net = Decimal("0")
    run_book = Decimal("0")
    peak_net = Decimal("0")
    max_dd_dec = Decimal("0")
    for idx_c, d_str in enumerate(sorted(curve_by_date.keys()), start=1):
        d_net = curve_by_date[d_str]["delta"]
        d_book = curve_by_date[d_str]["book"]
        run_net += d_net
        run_book += d_book
        if run_net > peak_net:
            peak_net = run_net
        if peak_net - run_net > max_dd_dec:
            max_dd_dec = peak_net - run_net
        equity_curve.append(
            {
                "seq": idx_c,
                "date": d_str,
                "label": d_str[5:] if len(d_str) >= 10 else d_str,
                "delta_usd": f2(d_net, 2),
                "cum_net_usd": f2(run_net, 2),
                "cum_book_usd": f2(run_book, 2),
            }
        )
    return equity_curve, max_dd_dec


def win_statistics(trades: list[dict[str, Any]]) -> tuple[int, float]:
    known = [t for t in trades if t.get("net_pnl_known", True)]
    wins = sum(1 for t in known if realized_trade_net(t) > 0)
    rate = f2(Decimal(wins) / Decimal(len(known)) * Decimal("100"), 1) if known else 0.0
    return len(known), rate


def build_symbol_attribution(
    trades: list[dict[str, Any]], exchanges: list[dict[str, Any]],
    registry: AdapterRegistry, incomplete_trade_accounts: set[str],
) -> list[dict[str, Any]]:
    sym_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for tr in trades:
        sym_groups[(str(tr["venue_id"]), str(tr["symbol"]))].append(tr)

    ex_card_by_vid = {str(ex["venue_id"]): ex for ex in exchanges}
    symbol_attribution: list[dict[str, Any]] = []
    for (s_vid, s_sym), grp in sym_groups.items():
        ex_meta = ex_card_by_vid.get(s_vid)
        ad_obj = registry.get(parse_adapter_id(s_vid))
        meta_sb = ad_obj.meta if ad_obj else None
        known_count, win_rate = win_statistics(grp)
        symbol_attribution.append(
            {
                "venue_id": s_vid,
                "venue_name": (
                    str(ex_meta["display_name"])
                    if ex_meta
                    else (meta_sb.display_name if meta_sb else s_vid.upper())
                ),
                "venue_name_zh": (
                    str(ex_meta.get("display_name_zh") or ex_meta["display_name"])
                    if ex_meta
                    else (meta_sb.display_name_zh if meta_sb else s_vid.upper())
                ),
                "color_token": (
                    str(ex_meta["color_token"])
                    if ex_meta
                    else (meta_sb.color_token if meta_sb else parse_adapter_id(s_vid))
                ),
                "symbol": s_sym,
                "trade_count": len(grp),
                "net_pnl_known": s_vid not in incomplete_trade_accounts and known_count == len(grp),
                "total_fee_known": s_vid not in incomplete_trade_accounts and all(t.get("total_fee_known", True) for t in grp),
                "win_rate_pct": win_rate,
                "gross_fee_usd": f2(sum((dec(x["total_fee_usd"]) for x in grp), Decimal("0")), 2),
                "rebate_usd": f2(sum((settled_trade_rebate(x) for x in grp), Decimal("0")), 2),
                "discount_saved_usd": f2(sum((dec(x["total_discount_saved_usd"]) for x in grp), Decimal("0")), 2),
                "book_pnl_usd": f2(sum((dec(x["book_pnl_usd"]) for x in grp), Decimal("0")), 2),
                "net_pnl_usd": f2(sum((realized_trade_net(x) for x in grp), Decimal("0")), 2),
            }
        )
    symbol_attribution.sort(key=lambda r: (r["trade_count"], abs(r["net_pnl_usd"])), reverse=True)
    return symbol_attribution
