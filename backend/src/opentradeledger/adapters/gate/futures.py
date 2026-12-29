from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from decimal import Decimal
from operator import itemgetter
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
)
from opentradeledger.adapters.gate.family_rebates import OrderRebateGroup
from opentradeledger.adapters.gate.fees import _gate_fill_rebates, _summarize_leg
from opentradeledger.core.open_reductions import carry_open_reduction_notes, open_reduction_record
from opentradeledger.core.position_batch_pnl import position_fill_accounting, reported_amount
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.venue_primitives import (
    contract_mult,
    dec,
    f2,
    fmt_bj,
    format_duration_zh,
    merge_legacy_journal_entries,
    norm_ms,
    norm_sec,
    normalize_internal_record_to_public_trade,
    trade_roi_fields,
)


def _group_receipt(rebate_context: Mapping[str, Any], c: Any, basis: str, recipient_label: str = "") -> dict[str, Any]:
    return dict(source_basis=basis, recipient_account_id=c.recipient,
                recipient_label=recipient_label or rebate_context["recipient_label"], currency=c.currency,
                amount=format(c.amount, "f"), time_ms=c.time)


def _build_gate_futures_records(
    *,
    futures_orders: Sequence[Mapping[str, Any]],
    futures_trades: Sequence[Mapping[str, Any]],
    futures_closes: Sequence[Mapping[str, Any]],
    live_bundle: Mapping[str, Any],
    contract_specs: Mapping[str, Any],
    journals: Mapping[str, Mapping[str, Any]],
    paired_rebates: Mapping[str, Any],
    rebate_context: Mapping[str, Any],
    maker_reb_rate: Decimal,
    taker_reb_rate: Decimal,
    meta: AdapterMeta,
    now_s: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[OrderRebateGroup]]:
    order_map: dict[str, Mapping[str, Any]] = {
        str(o.get("id")): o for o in futures_orders if o.get("id")
    }

    trades_by_contract: dict[str, list[tuple[str, Mapping[str, Any], float]]] = defaultdict(list)
    for idx, t in enumerate(futures_trades):
        c = str(t.get("contract") or "")
        t_key = str(t.get("id") or t.get("trade_id") or f"{t.get('order_id')}_{t.get('create_time')}_{idx}")
        trades_by_contract[c].append((t_key, t, norm_sec(t.get("create_time_ms") or t.get("create_time"))))
    for c_list in trades_by_contract.values():
        c_list.sort(key=lambda x: (x[2], int(dec(x[0], "0")) if x[0].isdigit() else 0, x[0]))

    used_entry_trade_keys: set[str] = set()
    used_exit_trade_keys: set[str] = set()
    internal_records: list[dict[str, Any]] = []
    order_groups = rebate_context.get("order_groups", [])
    booked_groups = set()

    def groups_for_leg(fills):
        # Admit only whole executions in this reconciled position leg. A flip,
        # partial share or another position containing a member stays unassigned.
        keys = {key for key, row, share in fills if share == 1 and dec(row.get("size"))
                and row.get("close_size") not in (None, "")}
        return [g for g in order_groups if g not in booked_groups and g.possible_fills <= keys]

    def _emit_gate_record(
        *,
        rec_key: str,
        base_rec_key: str,
        legacy_keys: Sequence[str] = (),
        contract_name: str,
        pos_side: str,
        open_s: float,
        close_s: float,
        qty_b: Decimal,
        en_fills_w: Sequence[tuple[str, Mapping[str, Any], Decimal]],
        ex_fills_w: Sequence[tuple[str, Mapping[str, Any], Decimal]],
        ex_batches: Sequence[dict[str, Any]] = (),
        events: Sequence[dict[str, Any]],
        en_px_fb: Decimal,
        ex_px_fb: Decimal,
        g_pnl: Decimal,
        b_fee: Decimal,
        f_pnl: Decimal,
        b_pnl: Decimal,
        mult_v: Decimal,
        is_partial: bool,
        override_leg_qty: Decimal | None = None,
        entry_groups: Sequence[OrderRebateGroup] = (),
        exit_groups: Sequence[OrderRebateGroup] = (),
        raw_leverage: Decimal = Decimal("0"),
        raw_pnl_margin: Decimal = Decimal("0"),
    ) -> None:
        entry_leg = _summarize_leg(
            en_fills_w,
            is_exit=False,
            order_groups=entry_groups,
            fallback_avg_price=en_px_fb,
            fallback_qty_base=qty_b,
            paired_rebates=paired_rebates,
            order_map=order_map,
            maker_rate=maker_reb_rate,
            taker_rate=taker_reb_rate,
            mult=mult_v,
            now_sec=now_s,
            override_qty_base=override_leg_qty,
        )
        exit_leg = _summarize_leg(
            ex_fills_w,
            is_exit=True,
            order_groups=exit_groups,
            fallback_avg_price=ex_px_fb,
            fallback_qty_base=qty_b,
            paired_rebates=paired_rebates,
            order_map=order_map,
            maker_rate=maker_reb_rate,
            taker_rate=taker_reb_rate,
            mult=mult_v,
            now_sec=now_s,
            override_qty_base=override_leg_qty,
            pos_side=pos_side,
            entry_ref_price=dec(entry_leg["avg_price"]) or en_px_fb,
        )
        if len({batch.get("mode") for batch in ex_batches}) > 1:
            exit_leg["mode"], exit_leg["mode_zh"] = "MIXED", "混合成交"
        fills_fee_sum = dec(entry_leg["gross_fee_usd"]) + dec(exit_leg["gross_fee_usd"])
        total_fee = b_fee if b_fee > 0 else fills_fee_sum
        if total_fee > fills_fee_sum + Decimal("0.0001"):
            if int(entry_leg.get("fill_count") or 0) == 0:
                entry_leg["fee_known"] = False
                entry_leg["mode_code"] = "UNKNOWN"
            if int(exit_leg.get("fill_count") or 0) == 0:
                exit_leg["fee_known"] = False
                exit_leg["mode_code"] = "UNKNOWN"
        settled_reb = dec(entry_leg["settled_rebate_usd"]) + dec(exit_leg["settled_rebate_usd"])
        pending_reb = dec(entry_leg["pending_rebate_usd"]) + dec(exit_leg["pending_rebate_usd"])

        if pending_reb > 0 and settled_reb > 0:
            rebate_state = "PARTIAL_PENDING"
        elif pending_reb > 0:
            rebate_state = "PENDING"
        else:
            rebate_state = "SETTLED" if settled_reb > 0 else "NONE"

        eff_reb = settled_reb + pending_reb
        eff_reb_pct = (eff_reb / total_fee * Decimal("100")) if total_fee > 0 else Decimal("0")
        realized_net = b_pnl + settled_reb
        expected_net = b_pnl + eff_reb
        hold_sec = max(0, int(close_s - open_s))

        attributions = []
        dated_rebates = []
        for leg, fills, groups in (("entry", en_fills_w, entry_groups), ("exit", ex_fills_w, exit_groups)):
            for group in groups:
                booked_groups.add(group)
                for c in group.credits:
                    attributions.append({
                        **_group_receipt(rebate_context, c, "order_matched", group.recipient_label),
                        "order_id": group.order, "leg": leg,
                    })
                    dated_rebates.append((c.time, c.amount))
            for key, _, share in fills:
                match = paired_rebates.get(key)
                if not match:
                    continue
                amount = dec(match["rebate_usd"]) * share
                origin = match.get("attribution")
                receipt = {**origin, "leg": leg} if origin else {"source_basis": "unknown", "currency": "USDT"}
                receipt["amount"] = format(amount, "f")
                attributions.append(receipt)
                dated_rebates.append((receipt.get("time_ms") or norm_ms(match["commission_time"]), amount))

        j_entry = merge_legacy_journal_entries(journals, rec_key, [base_rec_key, *legacy_keys])
        roi_fields = trade_roi_fields(
            book_pnl=b_pnl,
            entry_notional=dec(entry_leg.get("notional_usd")),
            leverage=raw_leverage,
            exchange_margin=raw_pnl_margin,
            net_pnl=expected_net,
        )
        internal_records.append(
            {
                "record_key": rec_key,
                "exchange": "GATE",
                "exchange_zh": "Gate",
                "contract": contract_name,
                "side": pos_side.upper(),
                "is_partial_close": is_partial,
                **roi_fields,
                "qty_base": f2(qty_b, 6),
                "open_time_sec": int(open_s),
                "close_time_sec": int(close_s),
                "open_time_ms": norm_ms(open_s),
                "close_time_ms": norm_ms(close_s),
                "open_datetime_bj": fmt_bj(open_s, "%Y-%m-%d %H:%M:%S"),
                "close_datetime_bj": fmt_bj(close_s, "%Y-%m-%d %H:%M:%S"),
                "close_date_bj": fmt_bj(close_s, "%Y-%m-%d"),
                "holding_seconds": hold_sec,
                "holding_zh": format_duration_zh(hold_sec),
                "entry_leg": entry_leg,
                "exit_leg": exit_leg,
                "exit_batches": list(ex_batches),
                "position_events": list(events),
                "rebates_by_day": dated_cash(dated_rebates),
                "rebate_attributions": attributions,
                "gross_pnl_usd": float(g_pnl),
                "funding_pnl_usd": float(f_pnl),
                "total_fee_usd": float(total_fee),
                "settled_rebate_usd": float(settled_reb),
                "pending_rebate_usd": float(pending_reb),
                "net_fee_usd": float(total_fee - eff_reb),
                "effective_rebate_pct": f2(eff_reb_pct, 2),
                "rebate_state": rebate_state,
                "gate_book_pnl_usd": float(b_pnl),
                "realized_net_pnl_usd": float(realized_net),
                "expected_net_pnl_usd": float(expected_net),
                "tags": list(j_entry.get("tags") or []),
                "note": str(j_entry.get("note") or ""),
            }
        )

    closes_chrono = sorted(
        futures_closes,
        key=lambda x: (norm_sec(x.get("time")), norm_sec(x.get("first_open_time"))),
    )
    for c_row in closes_chrono:
        contract = str(c_row.get("contract") or "")
        side = str(c_row.get("side") or "long").lower()
        t_open = norm_sec(c_row.get("first_open_time"))
        t_close = norm_sec(c_row.get("time"))
        base_record_key = f"fut_{contract}_{int(t_open)}_{int(t_close)}_{side}"
        mult = contract_mult(contract, contract_specs)

        total_contracts_closed = abs(dec(c_row.get("accum_size") or c_row.get("max_size")))
        qty_base_total = total_contracts_closed * mult
        long_px = dec(c_row.get("long_price"))
        short_px = dec(c_row.get("short_price"))
        entry_px_fb = short_px if side == "short" else long_px
        exit_px_fb = long_px if side == "short" else short_px

        gross_pnl_tot = dec(c_row.get("pnl_pnl"))
        book_fee_tot = -dec(c_row.get("pnl_fee"))
        funding_pnl_tot = dec(c_row.get("pnl_fund"))
        gate_book_pnl_tot = dec(c_row.get("pnl"))

        seq_events: list[tuple[str, float, str, str, Decimal, Decimal, Mapping[str, Any], Decimal]] = []
        # History timestamps can be whole seconds while the executions retain fractions.
        # Stop at the proven final close, including when another position opens in that second.
        closed_contracts = Decimal("0")
        # Trades are sorted by time, then by the original tie breakers. Keep
        # the whole-second end rule and all allocation checks on this window.
        candidates = trades_by_contract.get(contract, [])
        start = bisect_left(candidates, t_open, key=itemgetter(2))
        for trade_index in range(start, len(candidates)):
            t_key, tr, tr_sec = candidates[trade_index]
            if total_contracts_closed and closed_contracts >= total_contracts_closed:
                break
            after_end = int(tr_sec) > t_close if t_close.is_integer() else tr_sec > t_close
            if after_end:
                break
            close_sz = dec(tr.get("close_size"))
            sz = dec(tr.get("size"))
            oid_g = str(tr.get("order_id") or "").strip()

            if sz == 0:
                if abs(tr_sec - t_close) <= abs(tr_sec - t_open) and t_key not in used_exit_trade_keys:
                    used_exit_trade_keys.add(t_key)
                    seq_events.append(("EXIT", tr_sec, t_key, oid_g, Decimal("0"), dec(tr.get("price")), tr, Decimal("1")))
                elif t_key not in used_entry_trade_keys:
                    used_entry_trade_keys.add(t_key)
                    seq_events.append(("ENTRY", tr_sec, t_key, oid_g, Decimal("0"), dec(tr.get("price")), tr, Decimal("1")))
                continue

            is_exit_dir = (sz < 0) if side == "long" else (sz > 0)
            is_entry_dir = (sz > 0) if side == "long" else (sz < 0)
            abs_sz = abs(sz)
            abs_csz = abs(close_sz)

            if is_exit_dir and abs_csz > 0 and t_key not in used_exit_trade_keys:
                eff_contracts = min(abs_sz, abs_csz)
                closed_contracts += eff_contracts
                share_f = eff_contracts / abs_sz
                used_exit_trade_keys.add(t_key)
                seq_events.append(("EXIT", tr_sec, t_key, oid_g, eff_contracts, dec(tr.get("price")), tr, share_f))
            elif is_entry_dir and abs_sz > abs_csz and t_key not in used_entry_trade_keys:
                eff_contracts = abs_sz - abs_csz
                share_f = eff_contracts / abs_sz
                used_entry_trade_keys.add(t_key)
                seq_events.append(("ENTRY", tr_sec, t_key, oid_g, eff_contracts, dec(tr.get("price")), tr, share_f))

        distinct_exit_oids: list[str] = []
        for kind_e, _, _, oid_e, _, _, _, _ in seq_events:
            if kind_e == "EXIT" and oid_e and oid_e not in distinct_exit_oids:
                distinct_exit_oids.append(oid_e)

        en_w = [(e[2], e[6], e[7]) for e in seq_events if e[0] == "ENTRY"]
        ex_w = [(e[2], e[6], e[7]) for e in seq_events if e[0] == "EXIT"]
        entry_groups, exit_groups = groups_for_leg(en_w), groups_for_leg(ex_w)
        grouped_ids = {key for group in (*entry_groups, *exit_groups) for key in group.fills}
        is_partial = len(distinct_exit_oids) > 1
        gate_exit_batches: list[dict[str, Any]] = []
        native_mult = dec((contract_specs.get(contract) or {}).get("quanto_multiplier"))
        fill_mult = native_mult if native_mult > 0 else Decimal("1")
        fill_inputs = []
        for kind, timestamp, trade_key, oid, contracts, price, trade, share in seq_events:
            raw_fee = reported_amount(trade.get("fee"))
            fee = raw_fee * share if raw_fee is not None else None
            execution = {}
            if fee is not None and trade_key not in grouped_ids:
                settled, pending = _gate_fill_rebates(
                    fee, share, str(trade.get("role") or "taker").lower(), timestamp,
                    paired_rebates.get(trade_key), maker_reb_rate, taker_reb_rate, now_s,
                )
                execution = {"rebate_usd": settled + pending, "net_fee_usd": fee - settled - pending,
                             "rebate_status": "PENDING" if pending > 0 else ("SETTLED" if settled > 0 else "NONE")}
            if fee is not None and contracts * native_mult * price > 0:
                execution["fee_bps"] = fee * 10000 / (contracts * native_mult * price)
            fill_inputs.append({
                **execution,
                "time_ms": norm_ms(timestamp), "is_entry": kind == "ENTRY",
                "order_id": oid, "qty": contracts * fill_mult, "price": price, "role": trade.get("role"),
                "qty_unit": "base" if native_mult > 0 else "contracts",
                "fee_usd": fee,
            })
        events, order_pnl = position_fill_accounting(
            fill_inputs, side=side, closed_qty=total_contracts_closed * fill_mult,
            gross_pnl=c_row.get("pnl_pnl"), linear=native_mult > 0,
        )
        if is_partial and all(e[3] for e in seq_events if e[0] == "EXIT"):
            by_oid_events: dict[str, list[tuple[str, float, str, str, Decimal, Decimal, Mapping[str, Any], Decimal]]] = {}
            for ev in seq_events:
                if ev[0] == "EXIT":
                    by_oid_events.setdefault(ev[3], []).append(ev)
            ordered_oid_groups = sorted(
                by_oid_events.values(),
                key=lambda grp: (max(x[1] for x in grp), grp[0][2]),
            )
            for b_i, b_evs in enumerate(ordered_oid_groups):
                b_contracts = sum((x[4] for x in b_evs), Decimal("0"))
                b_qty = b_contracts * mult
                b_w = [(x[2], x[6], x[7]) for x in b_evs]
                b_leg = _summarize_leg(
                    b_w,
                    is_exit=True,
                    order_groups=[group for group in exit_groups if group.order == b_evs[0][3]],
                    fallback_avg_price=exit_px_fb,
                    fallback_qty_base=b_qty,
                    paired_rebates=paired_rebates,
                    order_map=order_map,
                    maker_rate=maker_reb_rate,
                    taker_rate=taker_reb_rate,
                    mult=mult,
                    now_sec=now_s,
                    override_qty_base=b_qty if b_qty > 0 else None,
                    pos_side=side,
                    entry_ref_price=next(
                        (dec(e["cost_basis_price"]) for e in events
                         if e["order_id"] == b_evs[0][3] and e["cost_basis_price"] is not None),
                        entry_px_fb,
                    ),
                )
                b_gpnl = order_pnl.get(b_evs[0][3])
                gate_exit_batches.append(
                    {
                        **b_leg,
                        "order_id": str(b_evs[0][6].get("order_id") or ""),
                        "batch_index": b_i + 1,
                        "qty": f2(b_qty, 6),
                        "gross_pnl_usd": f2(b_gpnl, 4) if b_gpnl is not None else None,
                        "time_ms": norm_ms(max(ev[1] for ev in b_evs)),
                    }
                )
        legacy_suffixes = tuple(f"_{side}_{oid}" for oid in distinct_exit_oids if oid)
        legacy_rks = (
            [
                k
                for k in journals
                if k != base_record_key
                and k.startswith(f"fut_{contract}_")
                and legacy_suffixes
                and k.endswith(legacy_suffixes)
            ]
            if is_partial
            else []
        )
        gate_exit_oids = distinct_exit_oids or ([str(c_row.get("order_id"))] if c_row.get("order_id") else [])
        raw_lever = dec(c_row.get("lever"))
        if raw_lever <= 0:
            raw_lever = dec(c_row.get("leverage"))
        pnl_margin_sum = Decimal("0")
        for g_oid in gate_exit_oids:
            ord_obj = order_map.get(g_oid)
            if ord_obj:
                pm = dec(ord_obj.get("pnl_margin"))
                if pm > 0:
                    pnl_margin_sum += pm
                if raw_lever <= 0:
                    raw_lever = dec(ord_obj.get("leverage"))
        _emit_gate_record(
            rec_key=base_record_key,
            base_rec_key=base_record_key,
            legacy_keys=legacy_rks,
            contract_name=contract,
            pos_side=side,
            open_s=t_open,
            close_s=t_close,
            qty_b=qty_base_total,
            en_fills_w=en_w,
            ex_fills_w=ex_w,
            entry_groups=entry_groups,
            exit_groups=exit_groups,
            ex_batches=gate_exit_batches,
            events=events,
            en_px_fb=entry_px_fb,
            ex_px_fb=exit_px_fb,
            g_pnl=gross_pnl_tot,
            b_fee=book_fee_tot,
            f_pnl=funding_pnl_tot,
            b_pnl=gate_book_pnl_tot,
            mult_v=mult,
            is_partial=is_partial,
            override_leg_qty=qty_base_total if qty_base_total > 0 else None,
            raw_leverage=raw_lever,
            raw_pnl_margin=pnl_margin_sum,
        )

    for pos in live_bundle.get("futures_positions") or []:
        symbol = str(pos.get("contract") or "")
        size = dec(pos.get("size"))
        mult = dec((contract_specs.get(symbol) or {}).get("quanto_multiplier"))
        if not size or mult <= 0:
            continue
        side = "LONG" if size > 0 else "SHORT"
        fills = []
        for tid, raw, ts in trades_by_contract.get(symbol, ()):
            signed, closed = dec(raw.get("size")), abs(dec(raw.get("close_size")))
            if not signed or raw.get("close_size") in (None, ""):
                continue
            entry = (signed > 0) == (size > 0)
            contracts = abs(signed) - closed if entry else closed
            if contracts <= 0 or tid in (used_entry_trade_keys if entry else used_exit_trade_keys):
                continue
            fee = reported_amount(raw.get("fee"))
            fills.append({"time_ms": norm_ms(ts), "is_entry": entry, "qty": contracts * mult,
                          "price": raw.get("price"), "fee_usd": fee * contracts / abs(signed) if fee is not None else None,
                          "order_id": str(raw.get("order_id") or ""), "role": raw.get("role")})
        record = open_reduction_record(venue="gate", symbol=symbol, side=side, fills=fills,
                                       remaining_qty=abs(size) * mult, avg_entry_price=pos.get("entry_price"),
                                       journals=journals, history=internal_records)
        if record:
            internal_records.append(record)
    carry_open_reduction_notes(internal_records, "gate", journals)

    public_trades = [
        normalize_internal_record_to_public_trade(
            r,
            venue_id="gate",
            venue_name=meta.display_name,
            venue_name_zh=meta.display_name_zh,
            color_token=meta.color_token,
        )
        for r in internal_records
    ]

    for trade, raw in zip(public_trades, internal_records, strict=True):
        if "gate_book_pnl_usd" in raw:
            trade.update(
                gross_pnl_usd=raw["gross_pnl_usd"], funding_pnl_usd=raw["funding_pnl_usd"],
                book_pnl_usd=raw["gate_book_pnl_usd"], net_pnl_usd=raw["expected_net_pnl_usd"],
                realized_net_pnl_usd=raw["realized_net_pnl_usd"],
            )
        if raw.get("rebate_attributions"):
            trade["rebate_attributions"] = raw["rebate_attributions"]

    return internal_records, public_trades, booked_groups


def _gate_open_positions(
    live_bundle: Mapping[str, Any], contract_specs: Mapping[str, Any], meta: AdapterMeta,
) -> tuple[list[dict[str, Any]], Decimal]:
    sl_protected_contracts: set[str] = set()
    for po in live_bundle.get("futures_price_orders") or []:
        c = str((po.get("initial") or {}).get("contract") or po.get("contract") or "")
        is_close = bool(
            (po.get("initial") or {}).get("is_close")
            or (po.get("initial") or {}).get("is_reduce_only")
            or po.get("is_close")
        )
        if c and is_close:
            sl_protected_contracts.add(c)

    open_positions: list[dict[str, Any]] = []
    gate_open_upl = Decimal("0")
    for p in live_bundle.get("futures_positions") or []:
        c = str(p.get("contract") or "")
        sz = dec(p.get("size"))
        if sz == 0:
            continue
        mult = contract_mult(c, contract_specs)
        qty_base = abs(sz) * mult
        entry_px = dec(p.get("entry_price"))
        mark_px = dec(p.get("mark_price"))
        liq_px = dec(p.get("liq_price"))
        unreal = dec(p.get("unrealised_pnl"))
        notional = qty_base * mark_px
        raw_lev = p.get("cross_leverage_limit") or p.get("leverage") or 1
        try:
            lev = max(1.0, float(raw_lev))
        except (TypeError, ValueError):
            lev = 1.0
        notional_2dp = f2(notional, 2)
        upnl_2dp = f2(unreal, 2)
        uroi = round((upnl_2dp / (notional_2dp / lev)) * 100.0, 2) if notional_2dp > 0 else 0.0
        gate_open_upl += dec(f2(unreal, 4))
        open_positions.append(
            {
                "venue_id": "gate",
                "venue_name": meta.display_name,
                "color_token": meta.color_token,
                "symbol": c,
                "side": "LONG" if sz > 0 else "SHORT",
                "leverage": lev,
                "qty": f2(qty_base, 6),
                "notional_usd": notional_2dp,
                "entry_price": f2(entry_px, 4),
                "mark_price": f2(mark_px, 4),
                "liq_price": f2(liq_px, 4),
                "unrealized_pnl_usd": upnl_2dp,
                "unrealized_roi_pct": uroi,
                "has_stop_order": c in sl_protected_contracts,
            }
        )

    return open_positions, gate_open_upl
