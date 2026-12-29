from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.mexc.fees import _build_mx_leg, _enrich_mx_deal
from opentradeledger.adapters.transfer_valuation import transfer_usd
from opentradeledger.core.open_reductions import carry_open_reduction_notes, open_reduction_record
from opentradeledger.core.position_batch_pnl import position_fill_accounting, reported_amount
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.venue_primitives import (
    DEFAULT_CONTRACTS_MULTIPLIER,
    dec,
    f2,
    fmt_bj,
    format_duration_zh,
    merge_legacy_journal_entries,
    norm_ms,
    norm_sec,
    normalize_contract_symbol,
    trade_roi_fields,
)

_NETWORK_SUFFIXES = {
    "ALGO", "APT", "APTOS", "ARB", "ARBITRUM", "AVAX", "BASE", "BEP20", "BSC",
    "ERC20", "ETH", "MATIC", "OP", "PLASMA", "POLYGON", "SOL", "SUI", "TON", "TRC20", "TRX",
}


def _spot_transfer_coin(row: Mapping[str, Any], tickers: Mapping[str, Any]) -> str:
    coin = str(row.get("coin") or row.get("asset") or "").strip().upper()
    base, sep, network_code = coin.rpartition("-")
    if not sep or coin in tickers:
        return coin
    # Multi-network records may omit network (e.g. USDT-ARB). Preserve the
    # full ticker of other hyphenated assets unless the network confirms it.
    network = str(row.get("network") or row.get("netWork") or "").upper()
    if network_code in _NETWORK_SUFFIXES or network_code in re.findall(r"[A-Z0-9]+", network):
        return base
    return coin


def mexc_principal_flow(row: Mapping[str, Any], tickers: Mapping[str, Any]) -> tuple[str, Decimal, Any] | None:
    source = row.get("_source")
    if source not in ("spot_deposit", "spot_withdraw"):
        return None
    deposit = source == "spot_deposit"
    settled = ("5", "12", "SUCCESS", "COMPLETED") if deposit else ("7", "SUCCESS", "COMPLETED")
    amount = abs(dec(row.get("amount")))
    if not amount or str(row.get("status") or "").strip().upper() not in settled:
        return None
    coin = _spot_transfer_coin(row, tickers)
    when = row.get("_time_ms") or row.get("insertTime") or row.get("applyTime")
    if deposit:
        return coin, amount, when
    # Wallet debit includes the fee. Only funds delivered leave the ledger as principal.
    fee_coin = str(row.get("feeCurrency") or row.get("feeCoin") or coin).strip().upper()
    fee = abs(dec(row.get("transactionFee")))
    if fee_coin in (coin, str(row.get("coin") or "").strip().upper()) and fee <= amount:
        amount -= fee
    return coin, -amount, when


def _build_mexc_closed_records(
    *,
    mexc_positions_history: Sequence[Mapping[str, Any]],
    open_positions: Sequence[Mapping[str, Any]] = (),
    mexc_deals: Sequence[Mapping[str, Any]],
    mexc_orders: Sequence[Mapping[str, Any]],
    mexc_transfers: Sequence[Mapping[str, Any]],
    mexc_contract_specs: Mapping[str, Mapping[str, Any]] | None,
    transfer_prices: Mapping[str, Any],
    spot_tickers: Mapping[str, Any] | None,
    journals: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    specs = mexc_contract_specs or {}
    tickers = spot_tickers or {}
    mx_spot_px = dec(tickers.get("MX"), "2.0")
    if mx_spot_px <= 0:
        mx_spot_px = Decimal("2.0")

    def _mx_mult(sym: str) -> Decimal:
        sp = specs.get(sym) or {}
        cs = dec(sp.get("contractSize"), "0")
        return cs if cs > 0 else DEFAULT_CONTRACTS_MULTIPLIER.get(sym, Decimal("1"))

    order_by_id: dict[str, Mapping[str, Any]] = {
        str(mo.get("orderId")).strip(): mo for mo in mexc_orders if mo.get("orderId")
    }

    mx_ded_tot_qty = Decimal("0")
    mx_conv_tot_usd = Decimal("0")
    for hp in mexc_positions_history:
        for item in hp.get("deductFeeList") or []:
            if str(item.get("currency") or "").upper() == "MX":
                mx_ded_tot_qty += abs(dec(item.get("deductFee")))
                mx_conv_tot_usd += abs(dec(item.get("convertSettleFee")))
    avg_mx_fee_px = (mx_conv_tot_usd / mx_ded_tot_qty) if mx_ded_tot_qty > 0 else mx_spot_px

    contract_hold_earn_usd = Decimal("0")
    daily_contract_hold: dict[str, Decimal] = defaultdict(Decimal)
    ext_net_principal_usd = Decimal("0")
    has_ext_flow = False
    unpriced_assets: set[str] = set()
    kickback_rebates: list[tuple[float, Decimal]] = []

    for tr in mexc_transfers:
        src_t = str(tr.get("_source") or "fut_transfer")
        if src_t in ("spot_kickback", "spot_rebate"):
            r_amt = abs(dec(tr.get("amount") or tr.get("rebateAmount")))
            r_cur = str(tr.get("asset") or tr.get("coin") or "USDT").upper()
            r_px = Decimal("1") if r_cur in ("USDT", "USDC", "USD") else (dec(tickers.get(r_cur)) or (avg_mx_fee_px if r_cur == "MX" else Decimal("0")))
            r_val = r_amt * r_px
            if r_val > 0:
                kickback_rebates.append((norm_sec(tr.get("_time_ms") or tr.get("createTime")), r_val))
            continue
        flow = mexc_principal_flow(tr, tickers)
        if flow is not None:
            coin, quantity, when = flow
            has_ext_flow = True
            value = transfer_usd(coin, quantity, when, transfer_prices)
            if value is None:
                unpriced_assets.add(coin or "?")
            else:
                ext_net_principal_usd += value
            continue
        if src_t != "fut_transfer" or str(tr.get("state") or "SUCCESS").upper() != "SUCCESS":
            continue
        if str(tr.get("type") or "").upper() == "IN" and str(tr.get("txid") or "").startswith("ContractHold_"):
            cur_t = str(tr.get("currency") or "USDT").upper()
            amt_t = abs(dec(tr.get("amount")))
            val_ch = amt_t if cur_t in ("USDT", "USDC", "USD") else amt_t * dec(tickers.get(cur_t))
            contract_hold_earn_usd += val_ch
            ts_t = norm_sec(tr.get("createTime") or tr.get("_time_ms"))
            if ts_t > 0:
                daily_contract_hold[fmt_bj(ts_t, "%Y-%m-%d")] += val_ch

    kickback_pool_usd = sum((v for _, v in kickback_rebates), Decimal("0"))

    deals_by_pid: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    unlinked_by_sym: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for dl in mexc_deals:
        oid_d = str(dl.get("orderId") or "").strip()
        ord_d = order_by_id.get(oid_d)
        pid_d = str((ord_d or {}).get("positionId") or dl.get("positionId") or "").strip()
        if pid_d and pid_d != "0":
            deals_by_pid[pid_d].append(dl)
        else:
            sym_d = str(dl.get("symbol") or "").strip().upper()
            if sym_d:
                unlinked_by_sym[sym_d].append(dl)

    used_unlinked_ids: set[str] = set()
    records: list[dict[str, Any]] = []
    used_record_keys: set[str] = set()

    total_mx_burned_qty = Decimal("0")
    total_mx_saved_usd = Decimal("0")
    total_mx_paid_fees_usd = Decimal("0")
    total_mxpoint_relief_usd = Decimal("0")

    sorted_positions = sorted(
        mexc_positions_history,
        key=lambda p: (
            norm_ms(p.get("updateTime") or p.get("createTime")),
            norm_ms(p.get("createTime")),
            str(p.get("positionId") or ""),
        ),
    )

    for hp in sorted_positions:
        pid = str(hp.get("positionId") or "").strip()
        sym = normalize_contract_symbol(str(hp.get("symbol") or "").strip().upper())
        if not sym:
            continue
        mult = _mx_mult(sym)
        is_short = int(float(hp.get("positionType") or 1)) == 2
        side_str = "SHORT" if is_short else "LONG"
        p_open_ms = norm_ms(hp.get("createTime"))
        p_close_ms = norm_ms(hp.get("updateTime") or hp.get("createTime"))

        p_deals = list(deals_by_pid.get(pid) or [])
        if unlinked_by_sym.get(sym):
            for udl in unlinked_by_sym[sym]:
                uid_d = str(udl.get("id") or "")
                uts = norm_ms(udl.get("timestamp"))
                if int(dec(udl.get("side"))) not in ((2, 3) if is_short else (1, 4)):
                    continue
                if uid_d not in used_unlinked_ids and p_open_ms <= uts <= p_close_ms:
                    p_deals.append(udl)
                    if uid_d:
                        used_unlinked_ids.add(uid_d)

        p_deals.sort(key=lambda x: (norm_ms(x.get("timestamp")), int(dec(x.get("id"), "0"))))

        dlist_map: dict[str, tuple[Decimal, Decimal]] = {}
        for ditem in hp.get("deductFeeList") or []:
            dc = str(ditem.get("currency") or "").strip().upper()
            if dc:
                dlist_map[dc] = (abs(dec(ditem.get("deductFee"))), abs(dec(ditem.get("convertSettleFee"))))

        enriched = [
            _enrich_mx_deal(dl, mult=mult, order_by_id=order_by_id, dlist_map=dlist_map, avg_mx_fee_px=avg_mx_fee_px)
            for dl in p_deals
        ]
        close_items_all = [x for x in enriched if x["side_code"] in (2, 4)]

        if close_items_all:
            distinct_close_oids = {x["order_id"] for x in close_items_all if x["order_id"]}
            is_partial_pos = len(distinct_close_oids) > 1
            tot_close_vol = sum((x["vol"] for x in close_items_all), Decimal("0"))
            pos_hold_fee = dec(hp.get("holdFee"))

            entry_items_raw = [dict(x) for x in enriched if x["side_code"] in (1, 3)]
            tot_entry_vol = sum((x["vol"] for x in entry_items_raw), Decimal("0"))
            en_share = (
                (tot_close_vol / tot_entry_vol)
                if (tot_close_vol > 0 and tot_entry_vol > tot_close_vol + Decimal("1e-9"))
                else Decimal("1")
            )
            if en_share < Decimal("1") - Decimal("1e-11"):
                sliced_entries = [
                    {
                        **en_it,
                        "vol": en_it["vol"] * en_share,
                        "notional": en_it["notional"] * en_share,
                        "fee_usd": en_it["fee_usd"] * en_share,
                        "reb_usd": en_it["reb_usd"] * en_share,
                        "mx_saved": en_it["mx_saved"] * en_share,
                        "mx_qty": en_it["mx_qty"] * en_share,
                    }
                    for en_it in entry_items_raw
                    if en_it["vol"] > Decimal("1e-12")
                ]
            else:
                sliced_entries = [en_it for en_it in entry_items_raw if en_it["vol"] > Decimal("1e-12")]

            exit_grp = close_items_all
            parent_gross = reported_amount(hp.get("closeProfitLoss"))
            native_mult = dec((specs.get(sym) or {}).get("contractSize"))
            fill_mult = native_mult if native_mult > 0 else Decimal("1")
            fill_inputs = [
                {"time_ms": x["ts_ms"], "qty": x["vol"] * fill_mult,
                 "qty_unit": "base" if native_mult > 0 else "contracts", "price": x["px"],
                 "order_id": x["order_id"], "fill_id": x["fill_id"], "role": x["event_role"],
                 "is_entry": x["side_code"] in (1, 3), "gross_pnl_usd": x["profit"],
                 "fee_usd": x["fee_usd"] if x["fee_known"] else None,
                 **({"rebate_usd": x["reb_usd"], "net_fee_usd": x["fee_usd"] - x["reb_usd"],
                     "rebate_status": "SETTLED" if x["reb_usd"] else "NONE"} if x["fee_known"] else {})}
                for x in enriched
            ]
            events, order_pnl = position_fill_accounting(
                fill_inputs, side=side_str, closed_qty=abs(dec(hp.get("closeVol"))) * fill_mult,
                gross_pnl=parent_gross, linear=native_mult > 0,
            )
            gpnl = parent_gross if parent_gross is not None else sum(
                (value for value in order_pnl.values() if value is not None), Decimal("0")
            )
            fund_u = pos_hold_fee

            en_leg = _build_mx_leg(sliced_entries, mult=mult, is_exit=False, is_win_hint=(gpnl > 0))
            ex_leg = _build_mx_leg(exit_grp, mult=mult, is_exit=True, is_win_hint=(gpnl > 0))
            mx_exit_batches: list[dict[str, Any]] = []
            if is_partial_pos and all(x["order_id"] for x in exit_grp):
                mx_by_oid: dict[str, list[dict[str, Any]]] = {}
                for x_it in exit_grp:
                    oid_k = x_it["order_id"] or f"ts_{x_it['ts_ms']}"
                    mx_by_oid.setdefault(oid_k, []).append(x_it)
                ordered_mx_grps = sorted(
                    mx_by_oid.values(),
                    key=lambda g_it: max(y["ts_ms"] for y in g_it),
                )
                for b_i, g_items in enumerate(ordered_mx_grps):
                    b_vol = sum((y["vol"] for y in g_items), Decimal("0"))
                    first = g_items[0]
                    b_gpnl = order_pnl.get(first["order_id"] or f"ts_{first['ts_ms']}")
                    b_leg_mx = _build_mx_leg(g_items, mult=mult, is_exit=True, is_win_hint=(b_gpnl is not None and b_gpnl > 0))
                    mx_exit_batches.append(
                        {
                            **b_leg_mx,
                            "order_id": first["order_id"],
                            "batch_index": b_i + 1,
                            "qty": f2(b_vol * mult, 6),
                            "gross_pnl_usd": f2(b_gpnl, 4) if b_gpnl is not None else None,
                            "time_ms": max(x["ts_ms"] for x in g_items),
                        }
                    )

            all_legs = sliced_entries + exit_grp
            tot_fee = sum((x["fee_usd"] for x in all_legs), Decimal("0"))
            s_reb = sum((x["reb_usd"] for x in all_legs), Decimal("0"))
            mx_s_rec = sum((x["mx_saved"] for x in all_legs), Decimal("0"))
            mx_q_rec = sum((x["mx_qty"] for x in all_legs), Decimal("0"))

            if mx_q_rec > 0:
                total_mx_burned_qty += mx_q_rec
                total_mx_saved_usd += mx_s_rec
                total_mx_paid_fees_usd += sum((x["fee_usd"] for x in all_legs if x["fee_asset"] == "MX"), Decimal("0"))
            if s_reb > 0:
                total_mxpoint_relief_usd += s_reb

            book_pnl = gpnl + fund_u - tot_fee
            real_net = book_pnl + s_reb
            t_open_ms = min((x["ts_ms"] for x in sliced_entries if x["ts_ms"] > 0), default=p_open_ms)
            t_close_ms = max((x["ts_ms"] for x in exit_grp if x["ts_ms"] > 0), default=p_close_ms)
            t_open_s = norm_sec(t_open_ms)
            t_close_s = norm_sec(t_close_ms)
            hold_s = max(0, int(t_close_s - t_open_s))
            qty_b = tot_close_vol * mult

            assets_rec = {x["fee_asset"] for x in all_legs if x["fee_usd"] > 0}
            rec_asset = "MX" if assets_rec == {"MX"} else ("MXPOINT" if assets_rec == {"MXPOINT"} else ("MIXED" if ("MX" in assets_rec or "MXPOINT" in assets_rec) else "USDT"))

            c_oid = exit_grp[-1]["order_id"] or str(len(records))
            base_rk = f"mx_fut_{sym}_{pid or c_oid}"
            rk = base_rk if base_rk not in used_record_keys else f"{base_rk}_{c_oid}_{len(records)}"
            used_record_keys.add(rk)
            legacy_mx_keys = [f"mx_fut_{sym}_{pid}", *[f"mx_fut_{sym}_{pid}_{oid}" for oid in sorted(distinct_close_oids)]]
            j_entry = merge_legacy_journal_entries(journals, rk, legacy_mx_keys)
            mx_roi_fields = trade_roi_fields(
                book_pnl=book_pnl,
                entry_notional=dec(en_leg.get("notional_usd")),
                leverage=hp.get("leverage"),
                reported_ratio=hp.get("profitRatio"),
                net_pnl=real_net,
            )

            records.append(
                {
                    "record_key": rk,
                    "exchange": "MEXC",
                    "exchange_zh": "MEXC",
                    "contract": sym,
                    "side": side_str,
                    "is_partial_close": is_partial_pos,
                    **mx_roi_fields,
                    "qty_base": f2(qty_b, 6),
                    "open_time_sec": int(t_open_s),
                    "close_time_sec": int(t_close_s),
                    "open_time_ms": int(t_open_ms),
                    "close_time_ms": int(t_close_ms),
                    "open_datetime_bj": fmt_bj(t_open_s, "%Y-%m-%d %H:%M:%S"),
                    "close_datetime_bj": fmt_bj(t_close_s, "%Y-%m-%d %H:%M:%S"),
                    "close_date_bj": fmt_bj(t_close_s, "%Y-%m-%d"),
                    "holding_seconds": hold_s,
                    "holding_zh": format_duration_zh(hold_s),
                    "entry_leg": en_leg,
                    "exit_leg": ex_leg,
                    "exit_batches": mx_exit_batches,
                    "position_events": events,
                    "rebates_by_day": dated_cash([(x["ts_ms"], x["reb_usd"]) for x in all_legs]),
                    "total_fee_known": en_leg["fee_known"] and ex_leg["fee_known"],
                    "gross_pnl_usd": f2(gpnl, 4),
                    "funding_pnl_usd": f2(fund_u, 4),
                    "total_fee_usd": float(tot_fee),
                    "fee_asset": rec_asset,
                    "bnb_fee_qty": float(mx_q_rec),
                    "bnb_discount_saved_usd": float(mx_s_rec),
                    **({"rebate_basis": "fee_offset"} if s_reb > 0 else {}),
                    "settled_rebate_usd": float(s_reb),
                    "pending_rebate_usd": 0.0,
                    "net_fee_usd": float(tot_fee - s_reb),
                    "effective_rebate_pct": f2((s_reb / tot_fee * Decimal("100")), 2) if tot_fee > 0 else 0.0,
                    "rebate_state": "SETTLED" if s_reb else "NONE",
                    "gate_book_pnl_usd": f2(book_pnl, 4),
                    "realized_net_pnl_usd": f2(real_net, 4),
                    "expected_net_pnl_usd": f2(real_net, 4),
                    "_raw_realized_net": real_net,
                    "_raw_book_pnl": book_pnl,
                    "_raw_settled_rebate": s_reb,
                    "tags": list(j_entry.get("tags") or []),
                    "note": str(j_entry.get("note") or ""),
                }
            )
        else:
            c_vol = abs(dec(hp.get("closeVol")))
            qty_b = c_vol * mult
            en_px = dec(hp.get("openAvgPrice"))
            ex_px = dec(hp.get("closeAvgPrice"))
            gpnl = dec(hp.get("closeProfitLoss"))
            fund_u = dec(hp.get("holdFee"))
            u_fee = abs(dec(hp.get("fee")))
            mx_q, mx_u = dlist_map.get("MX", (Decimal("0"), Decimal("0")))
            _, mp_u = dlist_map.get("MXPOINT", (Decimal("0"), Decimal("0")))
            tot_fee = u_fee + mx_u + mp_u
            s_reb = mp_u
            mx_s = abs(dec(hp.get("lowSaveTotalFee"))) if mx_q > 0 else Decimal("0")
            if mx_q > 0:
                total_mx_burned_qty += mx_q
                total_mx_saved_usd += mx_s
                total_mx_paid_fees_usd += mx_u
            if s_reb > 0:
                total_mxpoint_relief_usd += s_reb
            book_pnl = gpnl + fund_u - tot_fee
            real_net = book_pnl + s_reb
            t_open_s = norm_sec(p_open_ms)
            t_close_s = norm_sec(p_close_ms)
            hold_s = max(0, int(t_close_s - t_open_s))
            half_f = tot_fee / Decimal("2")
            half_r = s_reb / Decimal("2")
            en_not = qty_b * en_px
            ex_not = qty_b * ex_px
            rec_asset = "MX" if mx_q > 0 else ("MXPOINT" if mp_u > 0 else "USDT")
            rk = f"mx_fut_{sym}_{pid or len(records)}"
            used_record_keys.add(rk)
            j_entry = journals.get(rk) or {}
            mx_roi_fb_fields = trade_roi_fields(
                book_pnl=book_pnl,
                entry_notional=en_not,
                leverage=hp.get("leverage"),
                reported_ratio=hp.get("profitRatio"),
                net_pnl=real_net,
            )
            records.append(
                {
                    "record_key": rk,
                    "exchange": "MEXC",
                    "exchange_zh": "MEXC",
                    "contract": sym,
                    "side": side_str,
                    "is_partial_close": False,
                    **mx_roi_fb_fields,
                    "qty_base": f2(qty_b, 6),
                    "open_time_sec": int(t_open_s),
                    "close_time_sec": int(t_close_s),
                    "open_time_ms": int(p_open_ms),
                    "close_time_ms": int(p_close_ms),
                    "open_datetime_bj": fmt_bj(t_open_s, "%Y-%m-%d %H:%M:%S"),
                    "close_datetime_bj": fmt_bj(t_close_s, "%Y-%m-%d %H:%M:%S"),
                    "close_date_bj": fmt_bj(t_close_s, "%Y-%m-%d"),
                    "holding_seconds": hold_s,
                    "holding_zh": format_duration_zh(hold_s),
                    "entry_leg": {
                        "mode": "MARKET_TAKER",
                        "mode_zh": "账本汇总",
                        "fill_count": 1,
                        "qty_base": f2(qty_b, 6),
                        "avg_price": f2(en_px, 6),
                        "notional_usd": f2(en_not, 2),
                        "maker_notional_usd": 0.0,
                        "taker_notional_usd": f2(en_not, 2),
                        "time_sec": int(t_open_s),
                        "time_bj": fmt_bj(t_open_s, "%m-%d %H:%M:%S"),
                        "gross_fee_usd": float(half_f),
                        "maker_fee_usd": 0.0,
                        "taker_fee_usd": float(half_f),
                        "maker_rebate_usd": 0.0,
                        "taker_rebate_usd": float(half_r),
                        "fee_bps": f2((half_f / en_not * Decimal("10000")) if en_not > 0 else Decimal("0"), 2),
                        "fee_asset": rec_asset,
                        "bnb_fee_qty": float(mx_q / Decimal("2")),
                        "bnb_discount_saved_usd": float(mx_s / Decimal("2")),
                        "settled_rebate_usd": float(half_r),
                        "pending_rebate_usd": 0.0,
                        "net_fee_usd": float(half_f - half_r),
                        "rebate_pct": 100.0 if half_r > 0 else 0.0,
                        "rebate_status": "SETTLED" if half_r > 0 else "NONE",
                        "rebate_settled_bj": "赠金全额免佣" if half_r > 0 else "",
                    },
                    "exit_leg": {
                        "mode": "MARKET_TAKER",
                        "mode_zh": "账本汇总",
                        "fill_count": 1,
                        "qty_base": f2(qty_b, 6),
                        "avg_price": f2(ex_px, 6),
                        "notional_usd": f2(ex_not, 2),
                        "maker_notional_usd": 0.0,
                        "taker_notional_usd": f2(ex_not, 2),
                        "time_sec": int(t_close_s),
                        "time_bj": fmt_bj(t_close_s, "%m-%d %H:%M:%S"),
                        "gross_fee_usd": float(half_f),
                        "maker_fee_usd": 0.0,
                        "taker_fee_usd": float(half_f),
                        "maker_rebate_usd": 0.0,
                        "taker_rebate_usd": float(half_r),
                        "fee_bps": f2((half_f / ex_not * Decimal("10000")) if ex_not > 0 else Decimal("0"), 2),
                        "fee_asset": rec_asset,
                        "bnb_fee_qty": float(mx_q / Decimal("2")),
                        "bnb_discount_saved_usd": float(mx_s / Decimal("2")),
                        "settled_rebate_usd": float(half_r),
                        "pending_rebate_usd": 0.0,
                        "net_fee_usd": float(half_f - half_r),
                        "rebate_pct": 100.0 if half_r > 0 else 0.0,
                        "rebate_status": "SETTLED" if half_r > 0 else "NONE",
                        "rebate_settled_bj": "赠金全额免佣" if half_r > 0 else "",
                    },
                    "gross_pnl_usd": f2(gpnl, 4),
                    "funding_pnl_usd": f2(fund_u, 4),
                    "total_fee_usd": float(tot_fee),
                    "fee_asset": rec_asset,
                    "bnb_fee_qty": float(mx_q),
                    "bnb_discount_saved_usd": float(mx_s),
                    **({"rebate_basis": "fee_offset"} if s_reb > 0 else {}),
                    "settled_rebate_usd": float(s_reb),
                    "pending_rebate_usd": 0.0,
                    "net_fee_usd": float(tot_fee - s_reb),
                    "effective_rebate_pct": f2((s_reb / tot_fee * Decimal("100")), 2) if tot_fee > 0 else 0.0,
                    "rebate_state": "SETTLED" if s_reb else "NONE",
                    "gate_book_pnl_usd": f2(book_pnl, 4),
                    "realized_net_pnl_usd": f2(real_net, 4),
                    "expected_net_pnl_usd": f2(real_net, 4),
                    "_raw_realized_net": real_net,
                    "_raw_book_pnl": book_pnl,
                    "_raw_settled_rebate": s_reb,
                    "tags": list(j_entry.get("tags") or []),
                    "note": str(j_entry.get("note") or ""),
                }
            )

    mx_base_before_disc = total_mx_paid_fees_usd + total_mx_saved_usd
    mx_live_discount_pct = (total_mx_saved_usd / mx_base_before_disc * Decimal("100")) if mx_base_before_disc > 0 else Decimal("0")

    mx_meta = {
        "mx_discount_saved_usd": total_mx_saved_usd,
        "mx_live_discount_pct": mx_live_discount_pct,
        "mxpoint_relief_usd": total_mxpoint_relief_usd,
        "kickback_rebate_usd": kickback_pool_usd,
        "contract_hold_earn_usd": contract_hold_earn_usd,
        "daily_contract_hold": dict(daily_contract_hold),
        "has_ext_flow": has_ext_flow,
        "unpriced_assets": sorted(unpriced_assets),
        "ext_net_principal_usd": ext_net_principal_usd,
        "avg_mx_fee_px": avg_mx_fee_px,
    }
    for pos in open_positions:
        symbol = normalize_contract_symbol(str(pos.get("symbol") or ""))
        pid = str(pos.get("positionId") or "")
        mult = dec((specs.get(symbol) or {}).get("contractSize"))
        if mult <= 0 or not symbol.endswith(("_USDT", "_USDC")):
            continue
        short = int(dec(pos.get("positionType"))) == 2
        fills = []
        candidates = list(deals_by_pid.get(pid, ())) + list(unlinked_by_sym.get(symbol, ()))
        candidates.sort(key=lambda d: (norm_ms(d.get("timestamp")), dec(d.get("id"))))
        for deal in candidates:
            code = int(dec(deal.get("side")))
            if code not in ((2, 3) if short else (1, 4)) or str(deal.get("id") or "") in used_unlinked_ids:
                continue
            ts = norm_ms(deal.get("timestamp"))
            fee = reported_amount(deal.get("fee"))
            if str(deal.get("feeCurrency") or "USDT").upper() not in ("USDT", "USDC", "USD") and fee:
                fee = None
            fills.append({"time_ms": ts, "is_entry": code in (1, 3), "qty": abs(dec(deal.get("vol"))) * mult,
                          "price": deal.get("price"), "fee_usd": fee, "gross_pnl_usd": deal.get("profit"),
                          "role": "TAKER" if deal.get("taker", True) else "MAKER",
                          "order_id": str(deal.get("orderId") or "")})
        record = open_reduction_record(venue="mexc", symbol=symbol, side="SHORT" if short else "LONG",
                                       fills=fills, remaining_qty=abs(dec(pos.get("holdVol"))) * mult,
                                       avg_entry_price=pos.get("holdAvgPrice") or pos.get("openAvgPrice"),
                                       journals=journals, history=records)
        if record:
            records.append(record)
    carry_open_reduction_notes(records, "mexc", journals)

    return records, mx_meta
