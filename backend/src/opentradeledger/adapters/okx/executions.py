from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import ulp
from typing import Any, Optional

from opentradeledger.adapters.okx.contracts import (
    amount_usd,
    build_fill_leg,
    contract_quantity,
    finite_number,
    instrument_at,
    positive_number,
)
from opentradeledger.adapters.okx.records import fill_key, okx_rebate_receipts
from opentradeledger.core.open_reductions import open_reduction_key, open_reduction_record
from opentradeledger.core.position_batch_pnl import position_fill_accounting, reported_amount
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.position_rebate_receipts import RebateWindow, match_receipts, rebate_state
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, sum_fees, trade_roi_fields

TZ_UTC8 = timezone(timedelta(hours=8))


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


def _match_position_fills(positions: list[dict], fills: list[dict]) -> list[list[dict]]:
    windows: dict[str, list[tuple[int, dict, int, int, str]]] = {}
    matched: list[list[dict]] = [[] for _ in positions]
    for index, pos in enumerate(positions):
        start = int(pos.get("cTime") or 0)
        end = int(pos.get("uTime") or start)
        side = str(pos.get("direction") or pos.get("posSide") or "long").lower()
        windows.setdefault(str(pos.get("instId") or "").upper(), []).append((index, pos, start, end, side))

    for fill in fills:
        if str(fill.get("side") or "").lower() not in {"buy", "sell"}:
            continue
        timestamp = int(fill.get("fillTime") or fill.get("ts") or 0)
        matches = []
        for index, pos, start, end, side in windows.get(str(fill.get("instId") or "").upper(), []):
            if pos.get("_live_fills") is not None and id(fill) not in pos["_live_fills"]:
                continue
            if fill.get("posId") and str(fill["posId"]) != str(pos.get("posId")):
                continue
            if (fill.get("posSide") or "net").lower() not in {"net", side}:
                continue
            distance = max(start - timestamp, timestamp - end, 0)
            if distance <= 5000:
                matches.append((distance, index))
        # Prefer the actual position window. A clock-skewed fill belongs to its
        # unique nearest window; an ambiguous fill cannot support a leg split.
        matches.sort()
        if matches and (len(matches) == 1 or matches[0][0] < matches[1][0]):
            matched[matches[0][1]].append(fill)
    return matched


def _fill_contracts(fills: list[dict]) -> Decimal | None:
    total = Decimal(0)
    for fill in fills:
        size = reported_amount(fill.get("fillSz"))
        if size is None or size <= 0:
            return None
        total += size
    return total


def _covers_contracts(count: Decimal | None, raw_expected: Any) -> bool:
    expected = reported_amount(raw_expected)
    if count is None or expected is None or expected <= 0:
        return False
    # OKX wire quantities are decimal strings. Legacy snapshots may contain
    # a cumulative size calculated as a binary float (e.g. 3.0000000000000004).
    tolerance = Decimal(str(ulp(raw_expected))) if isinstance(raw_expected, float) else Decimal(0)
    return abs(count - expected) <= tolerance


def _fill_order(f: dict) -> tuple:
    return (
        int(f.get("fillTime") or f.get("ts") or 0),
        reported_amount(f.get("tradeId") or f.get("billId")) or 0,
        str(f.get("tradeId") or f.get("billId") or ""),
    )


def _okx_fill_inputs(inst_fills: list[dict], inst: str, side: str, spec: dict, settlement: str, okb_usd_price: float):
    # Inverse contracts' represented base quantity varies with fill price.
    # Keep inventory in contracts unless a constant base multiplier is documented.
    linear = (spec.get("ctType") in (None, "", "linear") and
              spec.get("ctValCcy") == inst.split("-")[0] and positive_number(spec.get("ctVal")) > 0)
    multiplier = Decimal(str(spec["ctVal"])) if linear else Decimal("1")
    entry_side = "buy" if side == "LONG" else "sell"
    fill_inputs = []
    for f in inst_fills:
        is_entry = str(f.get("side") or "").lower() == entry_side
        px = positive_number(f.get("fillPx"))
        raw_pnl = finite_number(f.get("fillPnl"))
        raw_fee = finite_number(f.get("fee"))
        fee_ccy = str(f.get("feeCcy") or settlement).upper()
        fee = amount_usd(raw_fee, fee_ccy, inst, px, okb_usd_price) if raw_fee is not None else None
        fill_inputs.append({
            "time_ms": int(f.get("fillTime") or f.get("ts") or 0),
            "order_id": str(f.get("ordId") or f.get("clOrdId") or ""),
            "fill_id": str(f.get("tradeId") or f.get("billId") or ""),
            "role": {"M": "MAKER", "T": "TAKER"}.get(f.get("execType"), "UNKNOWN"),
            "qty": (reported_amount(f.get("fillSz")) or Decimal("0")) * multiplier,
            "qty_unit": "base" if linear else "contracts",
            "price": px, "is_entry": is_entry, "fee_usd": -fee if fee is not None else None,
            "gross_pnl_usd": amount_usd(raw_pnl, settlement, inst, px, okb_usd_price)
            if raw_pnl is not None and not is_entry else None,
        })
    return fill_inputs, multiplier, linear and settlement in USD_CASH_ASSETS


def _live_reduction_positions(live_positions, history, fills, instruments, okb_price):
    """Admit only a cycle whose retained executions explain the exchange's live position."""
    candidates = []
    for live in live_positions:
        inst = str(live.get("instId") or "").upper()
        pid = str(live.get("posId") or "")
        start = int(live.get("cTime") or 0)
        end = int(live.get("uTime") or 0)
        balance = reported_amount(live.get("pos"))
        if not (inst and pid and start and end >= start and balance):
            continue
        side = "SHORT" if live.get("posSide") == "short" or balance < 0 else "LONG"
        symbol = inst.replace("-SWAP", "").replace("-", "_")
        own = [p for p in history if p.get("instId") == inst and str(p.get("posId")) == pid
               and int(p.get("cTime") or 0) == start]
        other = [p for p in history if p.get("instId") == inst and p not in own]
        for neighbor in live_positions:
            if neighbor is live or neighbor.get("instId") != inst or not neighbor.get("cTime"):
                continue
            neighbor_short = neighbor.get("posSide") == "short" or (reported_amount(neighbor.get("pos")) or 0) < 0
            other.append({**neighbor, "direction": "short" if neighbor_short else "long"})
        # Let the same fill matcher resolve neighboring or simultaneous hedge-mode windows.
        window = {**live, "direction": side.lower()}
        matched = _match_position_fills([*other, window], [f for f in fills if f.get("instId") == inst])[-1]
        matched = sorted((f for f in matched if start <= _fill_order(f)[0] <= end), key=_fill_order)
        spec = instrument_at(instruments, inst, start)
        settlement = str(live.get("ccy") or spec.get("settleCcy") or inst.split("-")[1]).upper()
        inputs, multiplier, linear = _okx_fill_inputs(matched, inst, side, spec, settlement, okb_price)
        raw = open_reduction_record(
            venue="okx", symbol=symbol, side=side, fills=inputs, remaining_qty=abs(balance) * multiplier,
            avg_entry_price=live.get("avgPx"), journals={}, history=[], linear=linear,
        )
        if not raw:
            continue
        events = raw["position_events"]
        if len(events) != len(inputs):
            # The native creation-time window contains an earlier flat. Its identity is ambiguous.
            continue
        exits = [f for f, e in zip(matched, events) if e["action"] == "REDUCE"]
        entries = [f for f, e in zip(matched, events) if e["action"] in ("OPEN", "ADD")]
        closed_contracts = sum((reported_amount(f["fillSz"]) for f in exits), Decimal(0))
        prior = max(own, key=lambda p: int(p.get("uTime") or 0), default={})
        if int(prior.get("uTime") or 0) > end or positive_number(prior.get("closeTotalPos")) > float(closed_contracts):
            continue
        # Reuse OKX's native fee/credit and settlement accounting for the verified live cycle.
        # Only cumulative charges can carry forward from a prior history report.
        position = {k: prior[k] for k in ("fundingFee", "liqPenalty", "settledPnl") if k in prior}
        position.update(live)
        if finite_number(position.get("pnl")) is None:
            if settlement in USD_CASH_ASSETS:
                position["pnl"] = raw["gross_pnl_usd"]
            elif all(reported_amount(f.get("fillPnl")) is not None for f in exits):
                position["pnl"] = sum(reported_amount(f["fillPnl"]) for f in exits)
            else:
                continue
        def average_price(group):
            count = sum(positive_number(f.get("fillSz")) for f in group)
            return sum(positive_number(f.get("fillSz")) * positive_number(f.get("fillPx")) for f in group) / count
        position.update(
            type="1", direction=side.lower(), closeTotalPos=closed_contracts,
            openAvgPx=average_price(entries), closeAvgPx=average_price(exits),
            _live_key=raw["record_key"], _last_exit_ms=raw["close_time_ms"],
            _live_fills={id(f) for f in matched},
        )
        candidates.append(position)
    return candidates


def normalize_okx_closed_trades(
    positions_history: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    *,
    bills: Optional[list[dict[str, Any]]] = None,
    rebate_ratio: float = 0.0,
    okb_usd_price: float = 0.0,
    instruments: Optional[list[dict[str, Any]]] = None,
    live_positions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Builds normalized closed trades with per-leg fees, matched rebates, OKB discounts, and partial-close flags."""
    # Older snapshot archives and direct callers can contain repeated pages.
    # Without a native execution ID, separate fills at one timestamp may be real.
    fills = list({
        fill_key(f) if f.get("tradeId") or f.get("billId") else index: f
        for index, f in enumerate(fills)
    }.values())
    records: list[dict[str, Any]] = []
    # Deduplicate intermediate partial snapshots superseded by a newer cumulative update of the same (instId, posId, cTime)
    dedup_pos_groups: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    passthrough_positions: list[dict[str, Any]] = []
    live_history = _live_reduction_positions(
        live_positions or [], positions_history, fills, instruments or [], okb_usd_price
    )
    for raw_p in [*positions_history, *live_history]:
        inst_k = str(raw_p.get("instId") or "").upper()
        pid_k = str(raw_p.get("posId") or "").strip()
        ctime_k = int(raw_p.get("cTime") or 0)
        if inst_k and pid_k and ctime_k > 0:
            dedup_pos_groups.setdefault((inst_k, pid_k, ctime_k), []).append(raw_p)
        else:
            passthrough_positions.append(dict(raw_p))

    effective_positions: list[dict[str, Any]] = list(passthrough_positions)
    for (inst_k, pid_k, _), p_grp in dedup_pos_groups.items():
        if len(p_grp) == 1:
            effective_positions.append(dict(p_grp[0]))
            continue
        p_grp_sorted = sorted(
            p_grp,
            key=lambda p: (
                int(p.get("uTime") or 0),
                positive_number(p.get("closeTotalPos") or p.get("openMaxPos")),
            ),
        )
        latest_p = dict(p_grp_sorted[-1])
        latest_p["_had_partial"] = True
        sym_k = inst_k.replace("-SWAP", "").replace("-", "_")
        latest_p["_legacy_trade_ids"] = [
            f"okx_{p.get('posId') or sym_k}_{int(p.get('uTime') or int(p.get('cTime') or 0))}"
            for p in p_grp_sorted[:-1]
        ]
        effective_positions.append(latest_p)

    # Process chronologically so per-instrument rebate bills bind cleanly to their corresponding trade
    sorted_positions = sorted(
        effective_positions,
        key=lambda p: (int(p.get("uTime") or 0), int(p.get("cTime") or 0)),
    )

    position_fills = _match_position_fills(sorted_positions, fills)
    windows = []
    for pos, rows in zip(sorted_positions, position_fills, strict=True):
        direction = str(pos.get("direction") or pos.get("posSide") or "long").upper()
        entry_side = "sell" if "SHORT" in direction else "buy"
        entries = {str(f["ordId"]) for f in rows if f.get("ordId") and str(f.get("side")).lower() == entry_side}
        exits = {str(f["ordId"]) for f in rows if f.get("ordId") and str(f.get("side")).lower() != entry_side}
        windows.append(RebateWindow(str(pos.get("instId") or "").upper(), int(pos.get("cTime") or 0),
                                    int(pos.get("_last_exit_ms") or pos.get("uTime") or 0), entries, exits))
    receipts = match_receipts(windows, okx_rebate_receipts(bills or [], fills))
    for index, (pos, inst_fills) in enumerate(zip(sorted_positions, position_fills, strict=True)):
        inst = str(pos.get("instId") or "").upper()
        if not inst:
            continue
        open_ms = int(pos.get("cTime") or 0)
        close_ms = int(pos.get("_last_exit_ms") or pos.get("uTime") or open_ms)
        open_px = positive_number(pos.get("openAvgPx"))
        close_px = positive_number(pos.get("closeAvgPx"))
        closed_count = reported_amount(pos.get("closeTotalPos"))
        contracts = positive_number(pos.get("closeTotalPos") or pos.get("openMaxPos"))
        spec = instrument_at(instruments or [], inst, open_ms)
        qty = contract_quantity(spec, contracts, close_px)
        direction = str(pos.get("direction") or pos.get("posSide") or "long").upper()
        side = "SHORT" if "SHORT" in direction else "LONG"

        entry_side = "buy" if side == "LONG" else "sell"
        inst_fills.sort(key=_fill_order)
        entry_fills = [f for f in inst_fills if str(f.get("side") or "").lower() == entry_side]
        exit_fills = [f for f in inst_fills if str(f.get("side") or "").lower() != entry_side]
        distinct_exit_oids = {
            str(f.get("ordId") or f.get("clOrdId") or "").strip()
            for f in exit_fills
            if str(f.get("ordId") or f.get("clOrdId") or "").strip()
        }
        entry_count = _fill_contracts(entry_fills)
        exit_count = _fill_contracts(exit_fills)
        peak_count = reported_amount(pos.get("openMaxPos"))
        live_cycle = bool(pos.get("_live_key"))
        partial_report = str(pos.get("type") or "") in {"1", "4", "5"}
        # A historical peak is a lower bound on cumulative entries; it cannot
        # replace cumulative closed volume when cycles contain reductions and adds.
        partial_inventory = live_cycle or partial_report or bool(closed_count and peak_count and peak_count > closed_count)
        is_partial = partial_inventory or bool(pos.get("_had_partial")) or len(distinct_exit_oids) > 1
        exit_covered = _covers_contracts(exit_count, pos.get("closeTotalPos"))
        # _live_reduction_positions verifies all entries against the live balance.
        entry_covered = live_cycle or (
            not partial_inventory and _covers_contracts(entry_count, pos.get("closeTotalPos"))
        )
        entry_scale = 1.0
        if partial_inventory and not live_cycle and closed_count and entry_count and 0 < closed_count < entry_count:
            entry_scale = float(closed_count / entry_count)

        entry = build_fill_leg(entry_fills, spec, inst, open_ms, open_px, okb_usd_price, scale=entry_scale)
        exit_leg = build_fill_leg(exit_fills, spec, inst, close_ms, close_px, okb_usd_price)
        # Keep observed fees and their matched rate denominators as evidence. A
        # leg total also needs every contract reported by the position statement.
        entry["fee_known"] &= entry_covered
        exit_leg["fee_known"] &= exit_covered
        legs = (entry, exit_leg)
        total_fee = sum_fees(leg["gross_fee_usd"] for leg in legs)
        embedded_rebate = sum_fees(leg["fill_rebate_usd"] for leg in legs)
        settlement = str(pos.get("ccy") or spec.get("settleCcy") or inst.split("-")[1]).upper()

        def pos_usd(key: str) -> float | None:
            value = finite_number(pos.get(key))
            return amount_usd(value, settlement, inst, close_px, okb_usd_price) if value is not None else None

        # A position fee is signed and already includes maker credits. Reconcile the
        # unobserved remainder when the history contains only part of the fills.
        position_fee = pos_usd("fee")
        if position_fee is not None:
            if settlement == inst.split("-")[0]:
                # Compare the same currency at the same price before valuing any
                # missing fees. Known base-currency fills use their execution prices.
                observed = sum(
                    (finite_number(f.get("fee")) or 0)
                    * close_px
                    * (entry_scale if str(f.get("side") or "").lower() == entry_side else 1.0)
                    for f in inst_fills
                    if str(f.get("feeCcy") or settlement).upper() == settlement
                )
            else:
                observed = embedded_rebate - total_fee
            remainder = sum_fees((position_fee, -observed))
            total_fee = sum_fees((total_fee, max(0.0, -remainder)))
            embedded_rebate = sum_fees((embedded_rebate, max(0.0, remainder)))

        matched = receipts[index]
        matched_reb_amt = sum_fees(c.amount for c, _ in matched)
        leg_fees_known = all(leg["fee_known"] for leg in legs)
        total_fee_known = position_fee is not None or leg_fees_known
        estimate_ratio = max(0.0, min(1.0, rebate_ratio)) if total_fee_known and not matched else 0.0
        estimated_rebate = total_fee * estimate_ratio
        external_rebate = sum_fees((matched_reb_amt, estimated_rebate))
        for leg, name in zip(legs, ("entry", "exit"), strict=True):
            paid = leg["gross_fee_usd"]
            cash = [c for c, leg_name in matched if leg_name == name]
            settled = sum_fees((leg["fill_rebate_usd"], *(c.amount for c in cash)))
            pending = paid * estimate_ratio
            rebate = sum_fees((settled, pending))
            leg.update(rebate_usd=rebate, settled_rebate_usd=settled, pending_rebate_usd=pending,
                       net_fee_usd=sum_fees((paid, -rebate)), rebate_pct=round(rebate / paid * 100, 2) if paid else 0.0,
                       rebate_status=rebate_state(settled, pending))
            credited_at = max((c.time for c in cash), default=leg["time_ms"])
            leg["settled_at"] = _fmt_bj_ms(credited_at) if settled else ""
            # Embedded credits are observed per role. An order-level cash bill
            # can be counted at a single-role leg without guessing a role split.
            for sample in leg["role_samples"].values():
                sample["net"] = sample["paid"] - sample["credit"]
            if len([v for v in leg["role_samples"].values() if v["notional"]]) == 1:
                for sample in leg["role_samples"].values():
                    if sample["notional"]:
                        sample["net"] -= sum_fees(c.amount for c in cash)

        gross_pnl = pos_usd("pnl")
        funding_pnl = pos_usd("fundingFee")
        realized = pos_usd("realizedPnl")
        other_pnl = [pos_usd(key) for key in ("fundingFee", "liqPenalty", "settledPnl") if pos.get(key) not in (None, "")]
        if realized is None and total_fee_known and gross_pnl is not None and None not in other_pnl:
            realized = gross_pnl - total_fee + embedded_rebate + sum(other_pnl)
        net_pnl_known = realized is not None
        total_rebate = sum_fees((embedded_rebate, external_rebate))
        # The UI's pre-rebate book amount plus all rebates must bridge to net.
        book_pnl = realized - embedded_rebate if net_pnl_known else 0.0
        net_pnl = realized + external_rebate if net_pnl_known else 0.0
        settled_rebate = sum_fees((embedded_rebate, matched_reb_amt))
        rebate_status = rebate_state(settled_rebate, estimated_rebate)

        fill_inputs, multiplier, linear = _okx_fill_inputs(inst_fills, inst, side, spec, settlement, okb_usd_price)
        partial_replay = bool(
            (partial_report or live_cycle) and entry_count and closed_count and entry_count > closed_count
            and (not peak_count or entry_count >= peak_count)
        )
        replay_covered = exit_covered and (partial_replay or entry_covered)
        events, order_pnl = position_fill_accounting(
            fill_inputs, side=side, closed_qty=(closed_count or Decimal(0)) * multiplier,
            gross_pnl=gross_pnl if settlement in USD_CASH_ASSETS else None,
            linear=linear and replay_covered, still_open=partial_replay,
        )
        if not replay_covered:
            events = []
        okx_exit_batches: list[dict[str, Any]] = []
        if len(distinct_exit_oids) > 1 and all(f.get("ordId") or f.get("clOrdId") for f in exit_fills):
            ex_by_oid: dict[str, list[dict[str, Any]]] = {}
            for f_idx, ef in enumerate(exit_fills):
                oid_k = str(ef.get("ordId") or ef.get("clOrdId") or f"fill_{f_idx}").strip()
                ex_by_oid.setdefault(oid_k, []).append(ef)
            ordered_ex_grps = sorted(
                ex_by_oid.values(),
                key=lambda g_f: max(int(x.get("fillTime") or x.get("ts") or close_ms) for x in g_f),
            )
            for b_i, g_fills in enumerate(ordered_ex_grps):
                b_ts = max(int(x.get("fillTime") or x.get("ts") or close_ms) for x in g_fills)
                b_c = sum(positive_number(x.get("fillSz")) for x in g_fills)
                b_px_w = sum(positive_number(x.get("fillSz")) * positive_number(x.get("fillPx")) for x in g_fills)
                b_px = (b_px_w / b_c) if b_c > 0 else close_px
                b_q = contract_quantity(spec, b_c, b_px)
                b_leg = build_fill_leg(g_fills, spec, inst, b_ts, b_px, okb_usd_price)
                b_leg["fee_known"] &= exit_covered
                b_paid = float(b_leg["gross_fee_usd"])
                order_id = str(g_fills[0].get("ordId") or g_fills[0].get("clOrdId") or "")
                b_settled = sum_fees((b_leg["fill_rebate_usd"], *(c.amount for c, leg in matched
                                                                  if leg == "exit" and c.order == order_id)))
                b_pending = b_paid * estimate_ratio
                b_reb = sum_fees((b_settled, b_pending))
                b_net_f = sum_fees((b_paid, -b_reb))
                b_gpnl = order_pnl.get(order_id) if exit_covered else None
                okx_exit_batches.append(
                    {
                        "order_id": order_id,
                        "batch_index": b_i + 1,
                        "qty": round(b_q, 8) if b_q is not None else None,
                        "contract_count": b_c if b_c > 0 else None,
                        "role": b_leg["role"],
                        "mode_code": b_leg["mode_code"],
                        "fee_known": b_leg["fee_known"],
                        "fee_bps": b_leg["fee_bps"],
                        "time_ms": b_ts,
                        "time_str": _fmt_bj_ms(b_ts),
                        "avg_price": round(b_px, 6),
                        "notional_usd": round(b_leg["notional_usd"], 2) if b_leg["notional_usd"] is not None else None,
                        "gross_fee_usd": b_paid,
                        "discount_saved_usd": float(b_leg["discount_saved_usd"]),
                        "discount_asset": b_leg["discount_asset"],
                        "settled_rebate_usd": b_settled, "pending_rebate_usd": b_pending,
                        "rebate_status": rebate_state(b_settled, b_pending), "rebate_usd": b_reb,
                        "net_fee_usd": b_net_f,
                        "gross_pnl_usd": round(float(b_gpnl), 4) if b_gpnl is not None else None,
                        "net_pnl_usd": round(float(b_gpnl) - b_net_f, 4) if b_gpnl is not None and b_leg["fee_known"] else None,
                    }
                )

        sym = inst.replace("-SWAP", "").replace("-", "_")
        old_key = f"okx_{pos.get('posId') or sym}_{close_ms}"
        stable_key = f"okx_{pos['posId']}_{sym}_{side}_{open_ms}" if pos.get("posId") and open_ms else old_key
        legacy_ids = [old_key, *(pos.get("_legacy_trade_ids") or ())]
        if pos.get("posId"):
            legacy_ids.extend(f"okx_{pos['posId']}_{_fill_order(f)[0]}" for f in exit_fills)
        live_alias = open_reduction_key("okx", sym, side, events)
        if live_alias:
            legacy_ids.append(live_alias)
        okx_roi_fields = trade_roi_fields(
            book_pnl=book_pnl if net_pnl_known else None,
            entry_notional=entry.get("notional_usd"),
            leverage=pos.get("lever"),
            reported_ratio=pos.get("pnlRatio"),
            net_pnl=net_pnl if net_pnl_known else None,
        )
        records.append(
            {
                "trade_id": stable_key,
                "venue_id": "okx",
                "venue_name": "OKX",
                "venue_name_zh": "OKX",
                "symbol": sym,
                "side": side,
                "qty": qty,
                "contract_count": contracts,
                **okx_roi_fields,
                "realized_pnl_usd": realized or 0.0,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(gross_pnl or 0.0, 4),
                "funding_pnl_usd": round(funding_pnl or 0.0, 4),
                "total_fee_known": total_fee_known,
                "net_pnl_known": net_pnl_known,
                # Only the position's settlement date is evidenced when retained
                # fills cannot allocate its native fee/net across days.
                **({"statement_net_by_day": {}} if net_pnl_known and not leg_fees_known else {}),
                "book_pnl_usd": book_pnl,
                "total_fee_usd": total_fee,
                "total_rebate_usd": total_rebate,
                "settled_rebate_usd": settled_rebate,
                "pending_rebate_usd": estimated_rebate,
                "realized_net_pnl_usd": sum_fees((realized, matched_reb_amt)) if net_pnl_known else 0.0,
                "rebates_by_day": dated_cash([(c.time, c.amount) for c, _ in matched]),
                "_settled_rebate_bills": {c.id: leg for c, leg in matched},
                "_embedded_rebate_legs": {
                    "entry": entry["fill_rebate_usd"], "exit": exit_leg["fill_rebate_usd"],
                    "": sum_fees((embedded_rebate, -entry["fill_rebate_usd"], -exit_leg["fill_rebate_usd"])),
                },
                "total_discount_saved_usd": sum_fees(leg["discount_saved_usd"] for leg in legs),
                "net_fee_usd": sum_fees((total_fee, -total_rebate)),
                "net_pnl_usd": net_pnl,
                "rebate_status": rebate_status,
                "is_partial_close": is_partial,
                "entry_leg": entry,
                "exit_leg": exit_leg,
                "exit_batches": okx_exit_batches,
                "position_events": events,
                **({"_legacy_trade_ids": legacy_ids} if legacy_ids else {}),
            }
        )
    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
