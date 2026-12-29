from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.cycle_evidence import event_fill, project_live_reduction, usd_fee
from opentradeledger.core.open_reductions import open_reduction_key
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
from opentradeledger.core.venue_primitives import (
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


def _classify_ec_leg_mode(
    roles: set[str],
    *,
    is_exit: bool,
    stop_order_type: str = "",
) -> tuple[str, str]:
    st = (stop_order_type or "").strip()
    if is_exit and st in ("StopLoss", "Stop"):
        return "STOP_MARKET_TAKER", "止损市价"
    if is_exit and st == "TakeProfit":
        return "MARKET_TAKER", "止盈市价"
    if roles == {"maker"}:
        return "LIMIT_MAKER", "限价挂单"
    if "maker" in roles and "taker" in roles:
        return "MIXED", "混合成交"
    if roles == {"taker"}:
        return "MARKET_TAKER", "市价吃单"
    return ("MARKET_TAKER", "市价吃单") if not roles else ("MIXED", "混合成交")


def _easicoin_cycles(
    fills: Sequence[Mapping[str, Any]], orders: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str, str], dict[str, Any]]]:
    """Index close orders by the nonzero inventory interval they actually reduced."""
    active: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_close: dict[tuple[str, str], dict[str, Any]] = {}
    ordered = sorted(fills, key=lambda f: (norm_ms(f.get("exec_time")), str(f.get("exec_id") or "")))
    for index, f in enumerate(ordered):
        if f.get("exec_type") != "Trade":
            continue
        qty = abs(dec(f.get("exec_qty")))
        closed = abs(dec(f.get("closed_size")))
        token = str(f.get("side") or "").lower()
        if not qty or token not in {"buy", "sell"}:
            continue
        symbol = str(f.get("symbol") or "").upper()
        oid = str(f.get("order_id") or "")
        link = str(f.get("pz_link_id") or (orders.get(oid) or {}).get("pz_link_id") or "")
        entry_side = "long" if token == "buy" else "short"
        close_side = "short" if entry_side == "long" else "long"
        ts = norm_ms(f.get("exec_time"))
        px = f.get("exec_price")
        fee = usd_fee(f.get("exec_fee"), f.get("fee_currency") or f.get("exec_fee_currency") or "USDT")
        role = str(f.get("liquidity_type") or "").lower()
        if closed:
            bucket = (symbol, close_side, link)
            cycle = active.get(bucket)
            if cycle and closed <= qty and closed <= cycle["remaining"]:
                cycle["fills"].append(event_fill(ts, closed, px, False,
                                                fee * float(closed / qty) if fee is not None else None, oid,
                                                role=role, gross=f.get("exec_pnl")))
                take = closed / cycle["remaining"]
                allocations = cycle["allocation"].setdefault(oid, {})
                for idx, slot in enumerate(cycle["entries"]):
                    entry, remaining_share = slot
                    consumed = take * remaining_share
                    if consumed:
                        previous = allocations.get(idx, (entry, Decimal("0")))[1]
                        allocations[idx] = (entry, previous + consumed)
                        slot[1] -= consumed
                cycle["remaining"] -= closed
                cycle["closed"] += closed
                if oid:
                    by_close[(symbol, oid)] = cycle
                if not cycle["remaining"]:
                    active.pop(bucket)
            else:
                active.pop(bucket, None)
        if qty > closed:
            opened = qty - closed
            cycle = active.setdefault((symbol, entry_side, link), {
                "anchor": f"fills_{index}", "entries": [], "fills": [], "allocation": {},
                "remaining": Decimal("0"), "closed": Decimal("0"),
            })
            cycle["remaining"] += opened
            cycle["entries"].append([f, opened / qty])
            cycle["fills"].append(event_fill(ts, opened, px, True,
                                            fee * float(opened / qty) if fee is not None else None, oid, role=role))
    return by_close, active


def _build_easicoin_closed_records(
    *,
    closed_pnl_rows: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
    journals: Mapping[str, Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:

    order_map: dict[str, Mapping[str, Any]] = {
        str(o.get("order_id")): o for o in orders if o.get("order_id")
    }
    cycles_by_order, active = _easicoin_cycles(fills, order_map)
    exit_fills_by_order: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    entry_fills_by_pz: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    unlinked_entries_by_sym: dict[str, list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)

    for idx, f in enumerate(fills):
        et = str(f.get("exec_type") or "")
        oid = str(f.get("order_id") or "").strip()
        pz = str(f.get("pz_link_id") or "").strip()
        sym = str(f.get("symbol") or "").strip().upper()
        csz = abs(dec(f.get("closed_size")))
        if et != "Trade":
            continue
        if oid and csz > 0:
            exit_fills_by_order[oid].append(f)
        elif csz == 0:
            if pz:
                entry_fills_by_pz[pz].append(f)
            elif sym:
                unlinked_entries_by_sym[sym].append((idx, f))

    for sym_list in unlinked_entries_by_sym.values():
        sym_list.sort(key=lambda pair: norm_sec(pair[1].get("exec_time")))

    def _effective_close_sec(row: Mapping[str, Any]) -> float:
        oid = str(row.get("order_id") or "").strip()
        efs = exit_fills_by_order.get(oid) or []
        if efs:
            return max(norm_sec(ef.get("exec_time")) for ef in efs)
        return norm_sec(row.get("created_at"))

    unlinked_pool_by_sym: dict[str, list[list[Any]]] = {
        sym_k: [[u_idx, uf, Decimal("1")] for u_idx, uf in sym_list]
        for sym_k, sym_list in unlinked_entries_by_sym.items()
    }
    out: list[dict[str, Any]] = []

    for c_row in sorted(closed_pnl_rows, key=_effective_close_sec):
        raw_sym = str(c_row.get("symbol") or "").strip().upper()
        contract = normalize_contract_symbol(raw_sym)
        oid = str(c_row.get("order_id") or "").strip()
        close_side_raw = str(c_row.get("side") or "Sell").strip().capitalize()
        pos_side = "short" if close_side_raw == "Buy" else "long"
        qty_base = abs(dec(c_row.get("closed_size") or c_row.get("qty")))
        avg_entry_px = dec(c_row.get("avg_entry_price"))
        avg_exit_px = dec(c_row.get("avg_exit_price"))
        cum_entry_val = dec(c_row.get("cum_entry_value")) or (qty_base * avg_entry_px)
        cum_exit_val = dec(c_row.get("cum_exit_value")) or (qty_base * avg_exit_px)
        closed_pnl = dec(c_row.get("closed_pnl"))

        efs = exit_fills_by_order.get(oid) or []
        t_close = _effective_close_sec(c_row)
        ord_obj = order_map.get(oid) or {}
        pz_id = ""
        for ef in efs:
            if ef.get("pz_link_id"):
                pz_id = str(ef.get("pz_link_id")).strip()
                break
        if not pz_id and ord_obj.get("pz_link_id"):
            pz_id = str(ord_obj.get("pz_link_id")).strip()

        entry_gross_fee = Decimal("0")
        entry_maker_fee = Decimal("0")
        entry_maker_notional = Decimal("0")
        entry_taker_notional = Decimal("0")
        entry_roles: set[str] = set()
        entry_fill_count = 0
        t_open = t_close
        unlinked_anchor = ""

        cycle = cycles_by_order.get((raw_sym, oid))
        matched_slices: list[tuple[Mapping[str, Any], Decimal]] = []
        if cycle:
            matched_slices = list(cycle["allocation"].get(oid, {}).values())
        elif pz_id and entry_fills_by_pz.get(pz_id):
            pz_entries = entry_fills_by_pz[pz_id]
            tot_pz_qty = sum((abs(dec(ef.get("exec_qty"))) for ef in pz_entries), Decimal("0"))
            share = min(Decimal("1"), qty_base / tot_pz_qty) if tot_pz_qty > 0 else Decimal("1")
            matched_slices = [(ef, share) for ef in pz_entries]
        else:
            want_entry_side = "Sell" if pos_side == "short" else "Buy"
            rem_need = qty_base
            anchor_ids: list[str] = []
            for slot in unlinked_pool_by_sym.get(raw_sym, []):
                u_idx, uf, rem_sh = slot[0], slot[1], slot[2]
                if rem_sh <= Decimal("1e-9"):
                    continue
                uf_sec = norm_sec(uf.get("exec_time"))
                if uf_sec > t_close + 5.0:
                    continue
                if str(uf.get("side") or "").capitalize() != want_entry_side:
                    continue
                raw_q = abs(dec(uf.get("exec_qty")))
                avail_q = raw_q * rem_sh
                if avail_q <= Decimal("1e-12"):
                    slot[2] = Decimal("0")
                    continue
                if rem_need > 0 and avail_q > rem_need + Decimal("1e-8"):
                    take_sh = rem_sh * (rem_need / avail_q)
                    slot[2] = max(Decimal("0"), rem_sh - take_sh)
                    rem_need = Decimal("0")
                else:
                    take_sh = rem_sh
                    slot[2] = Decimal("0")
                    rem_need = max(Decimal("0"), rem_need - avail_q)
                matched_slices.append((uf, take_sh))
                anchor_ids.append(str(uf.get("order_id") or u_idx))
                if rem_need <= Decimal("1e-8"):
                    break
            if matched_slices:
                unlinked_anchor = f"ul_{raw_sym}_{anchor_ids[0]}"
        if matched_slices:
            t_open = min(norm_sec(uf.get("exec_time")) for uf, _ in matched_slices)
            entry_fill_count = len(matched_slices)
            for uf, take_sh in matched_slices:
                f_fee = dec(uf.get("exec_fee")) * take_sh
                f_val = (abs(dec(uf.get("exec_value"))) or (abs(dec(uf.get("exec_qty"))) * dec(uf.get("exec_price")))) * take_sh
                liq = str(uf.get("liquidity_type") or "taker").lower()
                entry_roles.add(liq)
                entry_gross_fee += f_fee
                if liq == "maker":
                    entry_maker_fee += f_fee
                    entry_maker_notional += f_val
                else:
                    entry_taker_notional += f_val

        exit_gross_fee = Decimal("0")
        exit_maker_fee = Decimal("0")
        exit_maker_notional = Decimal("0")
        exit_taker_notional = Decimal("0")
        exit_roles: set[str] = set()
        for ef in efs:
            f_fee = dec(ef.get("exec_fee"))
            f_val = abs(dec(ef.get("exec_value"))) or (abs(dec(ef.get("exec_qty"))) * dec(ef.get("exec_price")))
            liq = str(ef.get("liquidity_type") or "taker").lower()
            exit_roles.add(liq)
            exit_gross_fee += f_fee
            if liq == "maker":
                exit_maker_fee += f_fee
                exit_maker_notional += f_val
            else:
                exit_taker_notional += f_val

        gross_pnl = (cum_entry_val - cum_exit_val) if pos_side == "short" else (cum_exit_val - cum_entry_val)
        has_any_fills = bool(efs) or entry_fill_count > 0
        if has_any_fills:
            total_fee = entry_gross_fee + exit_gross_fee
        else:
            inferred_fee = max(Decimal("0"), gross_pnl - closed_pnl)
            entry_gross_fee = inferred_fee / Decimal("2")
            exit_gross_fee = inferred_fee - entry_gross_fee
            total_fee = inferred_fee
            entry_fill_count = 1
            entry_taker_notional = cum_entry_val
            exit_taker_notional = cum_exit_val

        funding_pnl = dec(c_row.get("funding_fee"))
        settlement_adjustment = closed_pnl - (gross_pnl + funding_pnl - total_fee)

        if (entry_maker_notional + entry_taker_notional) <= 0 and cum_entry_val > 0:
            if entry_roles == {"maker"}:
                entry_maker_notional = cum_entry_val
            else:
                entry_taker_notional = cum_entry_val
        if (exit_maker_notional + exit_taker_notional) <= 0 and cum_exit_val > 0:
            if exit_roles == {"maker"}:
                exit_maker_notional = cum_exit_val
            else:
                exit_taker_notional = cum_exit_val

        entry_taker_fee = entry_gross_fee - entry_maker_fee
        exit_taker_fee = exit_gross_fee - exit_maker_fee

        stop_type = str(ord_obj.get("stop_order_type") or "")
        entry_mode, entry_mode_zh = _classify_ec_leg_mode(entry_roles, is_exit=False)
        exit_mode, exit_mode_zh = _classify_ec_leg_mode(exit_roles, is_exit=True, stop_order_type=stop_type)

        entry_bps = (entry_gross_fee / cum_entry_val * Decimal("10000")) if cum_entry_val > 0 else Decimal("0")
        exit_bps = (exit_gross_fee / cum_exit_val * Decimal("10000")) if cum_exit_val > 0 else Decimal("0")

        entry_leg = {
            "mode": entry_mode,
            "mode_zh": entry_mode_zh,
            "fill_count": max(1, entry_fill_count),
            "qty_base": f2(qty_base, 6),
            "avg_price": f2(avg_entry_px, 6),
            "notional_usd": f2(cum_entry_val, 2),
            "maker_notional_usd": f2(entry_maker_notional, 2),
            "taker_notional_usd": f2(entry_taker_notional, 2),
            "time_sec": int(t_open),
            "time_bj": fmt_bj(t_open, "%m-%d %H:%M:%S") if t_open > 0 else "—",
            "gross_fee_usd": float(entry_gross_fee),
            "maker_fee_usd": float(entry_maker_fee),
            "taker_fee_usd": float(entry_taker_fee),
            "maker_rebate_usd": 0.0,
            "taker_rebate_usd": 0.0,
            "fee_bps": f2(entry_bps, 2),
            "settled_rebate_usd": 0.0,
            "pending_rebate_usd": 0.0,
            "net_fee_usd": float(entry_gross_fee),
            "rebate_pct": 0.0,
            "rebate_status": "NONE",
            "rebate_settled_bj": "",
        }
        exit_leg = {
            "mode": exit_mode,
            "mode_zh": exit_mode_zh,
            "fill_count": max(1, len(efs)),
            "qty_base": f2(qty_base, 6),
            "avg_price": f2(avg_exit_px, 6),
            "notional_usd": f2(cum_exit_val, 2),
            "maker_notional_usd": f2(exit_maker_notional, 2),
            "taker_notional_usd": f2(exit_taker_notional, 2),
            "time_sec": int(t_close),
            "time_bj": fmt_bj(t_close, "%m-%d %H:%M:%S") if t_close > 0 else "—",
            "gross_fee_usd": float(exit_gross_fee),
            "maker_fee_usd": float(exit_maker_fee),
            "taker_fee_usd": float(exit_taker_fee),
            "maker_rebate_usd": 0.0,
            "taker_rebate_usd": 0.0,
            "fee_bps": f2(exit_bps, 2),
            "settled_rebate_usd": 0.0,
            "pending_rebate_usd": 0.0,
            "net_fee_usd": float(exit_gross_fee),
            "rebate_pct": 0.0,
            "rebate_status": "NONE",
            "rebate_settled_bj": "",
        }

        record_key = f"ec_fut_{oid}" if oid else f"ec_fut_{contract}_{int(t_close)}"
        j_entry = journals.get(record_key) or {}
        hold_sec = max(0, int(t_close - t_open))
        ec_lev_raw = dec(c_row.get("leverage"))
        ec_roi_fields = trade_roi_fields(
            book_pnl=closed_pnl,
            entry_notional=cum_entry_val,
            leverage=ec_lev_raw,
        )

        out.append(
            {
                "record_key": record_key,
                "exchange": "EASICOIN",
                "exchange_zh": "易币",
                "contract": contract,
                "side": pos_side.upper(),
                "is_partial_close": False,
                **ec_roi_fields,
                "_raw_leverage": ec_lev_raw,
                "_funding_link": pz_id,
                "_statement_has_funding": c_row.get("funding_fee") not in (None, ""),
                "_cycle": cycle,
                "_close_order_id": oid,
                "_group_anchor": cycle["anchor"] if cycle else pz_id or unlinked_anchor,
                "_raw_qty": qty_base,
                "_raw_entry_val": cum_entry_val,
                "_raw_exit_val": cum_exit_val,
                "_raw_gross_pnl": gross_pnl,
                "_raw_funding_pnl": funding_pnl,
                "settlement_adjustment_usd": float(settlement_adjustment),
                "qty_base": f2(qty_base, 6),
                "open_time_sec": int(t_open),
                "close_time_sec": int(t_close),
                "open_time_ms": norm_ms(t_open),
                "close_time_ms": norm_ms(t_close),
                "open_datetime_bj": fmt_bj(t_open, "%Y-%m-%d %H:%M:%S"),
                "close_datetime_bj": fmt_bj(t_close, "%Y-%m-%d %H:%M:%S"),
                "close_date_bj": fmt_bj(t_close, "%Y-%m-%d"),
                "holding_seconds": hold_sec,
                "holding_zh": format_duration_zh(hold_sec),
                "entry_leg": entry_leg,
                "exit_leg": exit_leg,
                "gross_pnl_usd": f2(gross_pnl, 4),
                "funding_pnl_usd": f2(funding_pnl, 4),
                "total_fee_usd": float(total_fee),
                "settled_rebate_usd": 0.0,
                "pending_rebate_usd": 0.0,
                "net_fee_usd": float(total_fee),
                "effective_rebate_pct": 0.0,
                "rebate_state": "SETTLED",
                "gate_book_pnl_usd": f2(closed_pnl, 4),
                "realized_net_pnl_usd": f2(closed_pnl, 4),
                "expected_net_pnl_usd": f2(closed_pnl, 4),
                "_raw_closed_pnl": closed_pnl,
                "_raw_total_fee": total_fee,
                "_raw_entry_fee": entry_gross_fee,
                "_raw_exit_fee": exit_gross_fee,
                "_raw_entry_maker_fee": entry_maker_fee,
                "_raw_exit_maker_fee": exit_maker_fee,
                "tags": list(j_entry.get("tags") or []),
                "note": str(j_entry.get("note") or ""),
            }
        )

    groups_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    ordered_groups: list[list[dict[str, Any]]] = []
    for idx_r, r_ec in enumerate(out):
        anchor = str(r_ec.pop("_group_anchor", "") or "")
        if anchor:
            gk = (str(r_ec["contract"]), str(r_ec["side"]), anchor)
            if gk not in groups_by_key:
                grp: list[dict[str, Any]] = []
                groups_by_key[gk] = grp
                ordered_groups.append(grp)
            groups_by_key[gk].append(r_ec)
        else:
            merged_into_prev = False
            for existing_grp in ordered_groups:
                head = existing_grp[0]
                if (
                    head["contract"] == r_ec["contract"]
                    and head["side"] == r_ec["side"]
                    and abs(dec(head["entry_leg"]["avg_price"]) - dec(r_ec["entry_leg"]["avg_price"])) <= Decimal("1e-6")
                    and r_ec["open_time_sec"] <= head["close_time_sec"] < r_ec["close_time_sec"]
                ):
                    existing_grp.append(r_ec)
                    merged_into_prev = True
                    break
            if not merged_into_prev:
                ordered_groups.append([r_ec])

    consolidated: list[dict[str, Any]] = []
    for grp in ordered_groups:
        cycles = [r.pop("_cycle", None) for r in grp]
        cycle = cycles[0]
        total_closed = sum((r["_raw_qty"] for r in grp), Decimal("0"))
        same_cycle = all(c is cycle for c in cycles)
        evidence = cycle["fills"] if cycle and same_cycle else []
        if cycle and cycle["closed"] > total_closed:
            last_close = max(r["close_time_ms"] for r in grp)
            evidence = [f for f in evidence if f["time_ms"] <= last_close]
        matched_qty = sum((f["qty"] for f in evidence if not f["is_entry"]), Decimal("0"))
        events = build_position_events(evidence, side=grp[0]["side"]) if matched_qty == total_closed else []
        if len(grp) == 1:
            single = grp[0]
            single.pop("_close_order_id", None)
            if events:
                saved = merge_legacy_journal_entries(
                    journals, single["record_key"], [open_reduction_key("easicoin", single["contract"], single["side"], events)]
                )
                single["tags"] = list(saved.get("tags") or [])
                single["note"] = str(saved.get("note") or "")
            single["position_events"] = events
            single["is_partial_close"] = bool(events and events[-1]["remaining_qty"] > 0)
            for tmp_k in ("_raw_qty", "_raw_entry_val", "_raw_exit_val", "_raw_gross_pnl", "_raw_funding_pnl", "_raw_leverage"):
                single.pop(tmp_k, None)
            consolidated.append(single)
            continue

        grp.sort(key=lambda x: (x["close_time_sec"], x["open_time_sec"]))
        last_rec = grp[-1]
        primary_rk = str(last_rec["record_key"])
        legacy_rks = [str(x["record_key"]) for x in grp]
        if events:
            legacy_rks.append(open_reduction_key("easicoin", last_rec["contract"], last_rec["side"], events))
        j_merged = merge_legacy_journal_entries(journals, primary_rk, legacy_rks)

        grp_levs = [dec(x.pop("_raw_leverage", 0)) for x in grp]
        grp_en_vals = [dec(x.pop("_raw_entry_val", x["entry_leg"]["notional_usd"])) for x in grp]
        tot_q = sum((dec(x.pop("_raw_qty", x["qty_base"])) for x in grp), Decimal("0"))
        tot_en_val = sum(grp_en_vals, Decimal("0"))
        tot_ex_val = sum((dec(x.pop("_raw_exit_val", x["exit_leg"]["notional_usd"])) for x in grp), Decimal("0"))
        tot_gpnl = sum((dec(x.pop("_raw_gross_pnl", x["gross_pnl_usd"])) for x in grp), Decimal("0"))
        tot_fpnl = sum((dec(x.pop("_raw_funding_pnl", x["funding_pnl_usd"])) for x in grp), Decimal("0"))
        tot_cpnl = sum((dec(x["_raw_closed_pnl"]) for x in grp), Decimal("0"))
        tot_fee_g = sum((dec(x["_raw_total_fee"]) for x in grp), Decimal("0"))
        tot_en_fee = sum((dec(x["_raw_entry_fee"]) for x in grp), Decimal("0"))
        tot_ex_fee = sum((dec(x["_raw_exit_fee"]) for x in grp), Decimal("0"))
        tot_en_mf = sum((dec(x["_raw_entry_maker_fee"]) for x in grp), Decimal("0"))
        tot_ex_mf = sum((dec(x["_raw_exit_maker_fee"]) for x in grp), Decimal("0"))

        open_s = min(int(x["open_time_sec"]) for x in grp)
        close_s = max(int(x["close_time_sec"]) for x in grp)
        open_ms_g = min(int(x["open_time_ms"]) for x in grp)
        close_ms_g = max(int(x["close_time_ms"]) for x in grp)
        hold_s = max(0, close_s - open_s)
        en_px_g = (tot_en_val / tot_q) if tot_q > 0 else dec(last_rec["entry_leg"]["avg_price"])
        ex_px_g = (tot_ex_val / tot_q) if tot_q > 0 else dec(last_rec["exit_leg"]["avg_price"])

        en_m_not = sum((dec(x["entry_leg"]["maker_notional_usd"]) for x in grp), Decimal("0"))
        en_t_not = sum((dec(x["entry_leg"]["taker_notional_usd"]) for x in grp), Decimal("0"))
        ex_m_not = sum((dec(x["exit_leg"]["maker_notional_usd"]) for x in grp), Decimal("0"))
        ex_t_not = sum((dec(x["exit_leg"]["taker_notional_usd"]) for x in grp), Decimal("0"))

        en_modes = {str(x["entry_leg"]["mode"]) for x in grp}
        ex_modes = {str(x["exit_leg"]["mode"]) for x in grp}
        en_mode_c = next(iter(en_modes)) if len(en_modes) == 1 else "MIXED"
        en_mode_z = grp[0]["entry_leg"]["mode_zh"] if len(en_modes) == 1 else "混合成交"
        ex_mode_c = next(iter(ex_modes)) if len(ex_modes) == 1 else "MIXED"
        ex_mode_z = last_rec["exit_leg"]["mode_zh"] if len(ex_modes) == 1 else "混合成交"

        en_bps_g = (tot_en_fee / tot_en_val * Decimal("10000")) if tot_en_val > 0 else Decimal("0")
        ex_bps_g = (tot_ex_fee / tot_ex_val * Decimal("10000")) if tot_ex_val > 0 else Decimal("0")

        merged_en_leg = {
            **grp[0]["entry_leg"],
            "mode": en_mode_c,
            "mode_zh": en_mode_z,
            "qty_base": f2(tot_q, 6),
            "avg_price": f2(en_px_g, 6),
            "notional_usd": f2(tot_en_val, 2),
            "maker_notional_usd": f2(en_m_not, 2),
            "taker_notional_usd": f2(en_t_not, 2),
            "time_sec": open_s,
            "time_bj": fmt_bj(open_s, "%m-%d %H:%M:%S") if open_s > 0 else "—",
            "gross_fee_usd": float(tot_en_fee),
            "maker_fee_usd": float(tot_en_mf),
            "taker_fee_usd": float(tot_en_fee - tot_en_mf),
            "fee_bps": f2(en_bps_g, 2),
            "net_fee_usd": float(tot_en_fee),
        }
        merged_ex_leg = {
            **last_rec["exit_leg"],
            "mode": ex_mode_c,
            "mode_zh": ex_mode_z,
            "fill_count": sum(int(x["exit_leg"]["fill_count"]) for x in grp),
            "qty_base": f2(tot_q, 6),
            "avg_price": f2(ex_px_g, 6),
            "notional_usd": f2(tot_ex_val, 2),
            "maker_notional_usd": f2(ex_m_not, 2),
            "taker_notional_usd": f2(ex_t_not, 2),
            "time_sec": close_s,
            "time_bj": fmt_bj(close_s, "%m-%d %H:%M:%S") if close_s > 0 else "—",
            "gross_fee_usd": float(tot_ex_fee),
            "maker_fee_usd": float(tot_ex_mf),
            "taker_fee_usd": float(tot_ex_fee - tot_ex_mf),
            "fee_bps": f2(ex_bps_g, 2),
            "net_fee_usd": float(tot_ex_fee),
        }
        ec_raw_batches: list[dict[str, Any]] = []
        for b_i, sub_r in enumerate(grp):
            ec_raw_batches.append(
                {
                    **sub_r["exit_leg"],
                    "batch_index": b_i + 1,
                    "order_id": sub_r.pop("_close_order_id", ""),
                    "qty": sub_r["qty_base"],
                    "gross_pnl_usd": sub_r["gross_pnl_usd"],
                }
            )
        pos_levs = [lv for lv in grp_levs if lv > 0]
        eff_grp_lev = pos_levs[-1] if pos_levs else Decimal("0")
        grp_margin = sum(
            (ev / lv for ev, lv in zip(grp_en_vals, grp_levs, strict=True) if ev > 0 and lv > 0),
            Decimal("0"),
        )
        m_roi_fields = trade_roi_fields(
            book_pnl=tot_cpnl,
            entry_notional=tot_en_val,
            leverage=eff_grp_lev,
            exchange_margin=grp_margin if (len(set(pos_levs)) > 1 and grp_margin > 0) else None,
        )
        consolidated.append(
            {
                **{k: v for k, v in last_rec.items() if k not in ("leverage", "roi_pct", "roi_basis", "roi_margin_usd", "net_roi_pct")},
                "_funding_link": last_rec["_funding_link"] if len({r["_funding_link"] for r in grp}) == 1 else "",
                "_statement_has_funding": any(r["_statement_has_funding"] for r in grp),
                "record_key": primary_rk,
                "is_partial_close": True,
                **m_roi_fields,
                "qty_base": f2(tot_q, 6),
                "open_time_sec": open_s,
                "close_time_sec": close_s,
                "open_time_ms": open_ms_g,
                "close_time_ms": close_ms_g,
                "open_datetime_bj": fmt_bj(open_s, "%Y-%m-%d %H:%M:%S"),
                "close_datetime_bj": fmt_bj(close_s, "%Y-%m-%d %H:%M:%S"),
                "close_date_bj": fmt_bj(close_s, "%Y-%m-%d"),
                "holding_seconds": hold_s,
                "holding_zh": format_duration_zh(hold_s),
                "entry_leg": merged_en_leg,
                "exit_leg": merged_ex_leg,
                "exit_batches": ec_raw_batches,
                "position_events": events,
                "gross_pnl_usd": f2(tot_gpnl, 4),
                "funding_pnl_usd": f2(tot_fpnl, 4),
                "settlement_adjustment_usd": sum(r["settlement_adjustment_usd"] for r in grp),
                "total_fee_usd": float(tot_fee_g),
                "net_fee_usd": float(tot_fee_g),
                "gate_book_pnl_usd": f2(tot_cpnl, 4),
                "realized_net_pnl_usd": f2(tot_cpnl, 4),
                "expected_net_pnl_usd": f2(tot_cpnl, 4),
                "_raw_closed_pnl": tot_cpnl,
                "_raw_total_fee": tot_fee_g,
                "_raw_entry_fee": tot_en_fee,
                "_raw_exit_fee": tot_ex_fee,
                "_raw_entry_maker_fee": tot_en_mf,
                "_raw_exit_maker_fee": tot_ex_mf,
                "tags": list(j_merged.get("tags") or []),
                "note": str(j_merged.get("note") or ""),
            }
        )
    # Funding is a separate signed execution (positive fee = cash paid). Only name
    # it when both the position link and its independently reported settlement agree.
    funding_windows = defaultdict(list)
    for record in consolidated:
        link = record.pop("_funding_link", "")
        has_statement = record.pop("_statement_has_funding", False)
        if link:
            funding_windows[(record["contract"], record["side"], link)].append((record, has_statement))
    matched = defaultdict(list)
    seen_funding = set()
    for row in fills:
        if row.get("exec_type") != "Funding":
            continue
        ref = row.get("exec_id")
        if not ref or ref in seen_funding:
            continue
        seen_funding.add(ref)
        side = {"Buy": "LONG", "Sell": "SHORT"}.get(row.get("side"))
        stamp = norm_ms(row.get("exec_time"))
        key = (normalize_contract_symbol(row.get("symbol") or ""), side, row.get("pz_link_id"))
        candidates = [(r, covered) for r, covered in funding_windows.get(key, ())
                      if r["open_time_ms"] < stamp <= r["close_time_ms"]]
        if len(candidates) != 1 or candidates[0][1]:
            continue
        fee = usd_fee(row.get("exec_fee"), row.get("fee_currency") or row.get("exec_fee_currency") or "USDT")
        if fee is not None:
            matched[candidates[0][0]["record_key"]].append((stamp, -dec(fee)))
    for record in consolidated:
        payments = matched.get(record["record_key"])
        if payments:
            total = sum(amount for _, amount in payments)
            residual = dec(record["settlement_adjustment_usd"]) - total
            if abs(residual) <= Decimal("0.00000001"):
                record["funding_pnl_usd"] = float(total)
                record["funding_by_day"] = dated_cash(payments)
                record["settlement_adjustment_usd"] = float(residual)

    for pos in positions:
        symbol = str(pos.get("symbol") or "").upper()
        position_idx = str(pos.get("position_idx") or "")
        token = str(pos.get("side") or "").lower()
        side = "short" if token in {"sell", "short"} or (not token and position_idx == "2") else "long"
        link = str(pos.get("pz_link_id") or "")
        candidates = [cycle for (sym, direction, pz), cycle in active.items()
                      if sym == symbol and direction == side and (not link or link == pz)]
        if len(candidates) != 1:
            continue
        raw = project_live_reduction(
            venue="easicoin", symbol=normalize_contract_symbol(symbol), side=side.upper(), fills=candidates[0]["fills"],
            remaining_qty=pos.get("size") or pos.get("qty"), avg_entry_price=pos.get("entry_price") or pos.get("avg_price"),
            journals=journals, history=consolidated,
        )
        if raw:
            raw["_raw_closed_pnl"] = raw["gate_book_pnl_usd"]
            raw["_raw_entry_fee"] = raw["entry_leg"]["gross_fee_usd"]
            raw["_raw_exit_fee"] = raw["exit_leg"]["gross_fee_usd"]
            consolidated.append(raw)
    return consolidated
