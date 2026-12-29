from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from opentradeledger.adapters.bybit.records import bybit_rebate_receipts
from opentradeledger.adapters.cycle_evidence import (
    cycle_journal_keys,
    event_fill,
    project_live_reduction,
    usd_fee,
)
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
from opentradeledger.core.position_rebate_receipts import RebateWindow, match_receipts, rebate_state
from opentradeledger.core.venue_primitives import normalize_internal_record_to_public_trade, sum_fees, trade_roi_fields

TZ_UTC8 = timezone(timedelta(hours=8))


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


def _normalize_bybit_symbol(raw: str) -> str:
    s = (raw or "").strip().upper()
    if "_" in s:
        return s
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}_{quote}"
    return s


def _exec_sizes(ex: dict[str, Any], is_close_order: bool) -> tuple[Decimal, Decimal]:
    qty = abs(Decimal(str(ex.get("execQty") or ex.get("qty") or 0)))
    value = ex.get("closedSize")
    if value in (None, ""):
        return qty, qty if is_close_order else Decimal(0)
    return qty, abs(Decimal(str(value)))


def _fee_share(fee: float | None, part: Decimal, whole: Decimal) -> float | None:
    if fee is None or whole <= 0 or part > whole:
        return None
    return float(Decimal(str(fee)) * part / whole)


def normalize_bybit_closed_trades(
    closed_pnl_rows: list[dict[str, Any]],
    executions: list[dict[str, Any]],
    *,
    tx_logs: Optional[list[dict[str, Any]]] = None,
    rebate_ratio: float = 0.0,
    positions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Builds normalized closed trades with per-leg fees, SETTLEMENT funding, REBATE logs, and MNT discounts."""
    exit_fills: dict[tuple[str, str], list[tuple[dict[str, Any], float | None]]] = {}
    closed_orders = {
        (str(r.get("symbol") or "").upper(), str(r["orderId"])): str(r.get("side") or "Sell").lower()
        for r in closed_pnl_rows if r.get("orderId")
    }
    open_pool_by_bucket: dict[tuple[str, str], list[dict[str, Any]]] = {}
    active: dict[tuple[str, str], dict[str, Any]] = {}
    cycle_by_exit: dict[tuple[str, str], dict[str, Any] | None] = {}
    reported_qty: dict[tuple[str, str], Decimal] = {}
    unique_execs = []
    seen_exec_ids = set()
    for ex in executions:
        exec_id = ex.get("execId")
        if exec_id not in (None, ""):
            key = (str(ex.get("symbol") or "").upper(), str(exec_id))
            if key in seen_exec_ids:
                continue
            seen_exec_ids.add(key)
        unique_execs.append(ex)
        key = (str(ex.get("symbol") or "").upper(), str(ex.get("orderId") or ""))
        if closed_orders.get(key) == str(ex.get("side") or "").lower() and ex.get("execType") not in {"Funding", "Settle"}:
            _, closed = _exec_sizes(ex, True)
            reported_qty[key] = reported_qty.get(key, Decimal(0)) + closed
    boundaries = []
    for row in closed_pnl_rows:
        key = (str(row.get("symbol") or "").upper(), str(row.get("orderId") or ""))
        gap = abs(Decimal(str(row.get("closedSize") or row.get("qty") or 0))) - reported_qty.get(key, 0)
        if gap > 0:
            boundaries.append({
                "symbol": key[0], "orderId": key[1], "side": row.get("side"),
                "execTime": row.get("updatedTime") or row.get("createdTime"),
                "closedSize": gap, "execQty": gap, "_missing_fill": True,
                "statement_exit_price": row.get("avgExitPrice"),
            })
    sorted_execs = sorted(
        [*unique_execs, *boundaries],
        key=lambda x: (int(x.get("execTime") or 0), bool(x.get("_missing_fill")), str(x.get("execId") or "")),
    )
    for idx, ex in enumerate(sorted_execs):
        oid = str(ex.get("orderId") or "")
        sym = str(ex.get("symbol") or "").upper()
        order_key = (sym, oid)
        side_token = str(ex.get("side") or "").lower()
        if not sym or side_token not in {"buy", "sell"} or ex.get("execType") in {"Funding", "Settle"}:
            continue
        entry_side = "LONG" if side_token == "buy" else "SHORT"
        close_side = "SHORT" if entry_side == "LONG" else "LONG"
        is_close_order = closed_orders.get(order_key) == side_token
        qty, closed = _exec_sizes(ex, is_close_order)
        ts = int(ex.get("execTime") or 0)
        px = ex.get("execPrice")
        fee = usd_fee(ex.get("execFee"), ex.get("feeCurrency") or "USDT")
        role = ("maker" if ex["isMaker"] else "taker") if "isMaker" in ex else ""
        close_fee = _fee_share(fee, closed, qty)
        if is_close_order and not ex.get("_missing_fill") and (closed > 0 or not qty):
            exit_fills.setdefault(order_key, []).append((ex, close_fee))
        if closed > 0:
            bucket = (sym, close_side)
            cycle = active.get(bucket)
            if cycle and qty > 0 and closed <= min(qty, cycle["remaining"]):
                fill = event_fill(ts, closed, px, False, close_fee, oid, role=role, gross=ex.get("execPnl"))
                if ex.get("_missing_fill"):
                    fill["statement_exit_price"] = ex["statement_exit_price"]
                cycle["fills"].append(fill)
                if order_key not in cycle_by_exit or cycle_by_exit[order_key] is cycle:
                    cycle_by_exit[order_key] = cycle
                else:
                    cycle_by_exit[order_key] = None
                cycle["remaining"] -= closed
            if cycle and (cycle["remaining"] <= 0 or closed > qty):
                active.pop(bucket, None)
            elif cycle and cycle_by_exit.get(order_key) is not cycle:
                active.pop(bucket, None)
        if qty > closed or (qty == 0 and closed == 0 and order_key not in closed_orders):
            bucket = (sym, entry_side)
            opened = qty - closed
            slot = {
                "ex": ex, "orig_qty": qty, "available": opened,
                "ts": ts, "anchor": oid or str(ex.get("execId") or f"open_{idx}"),
            }
            open_pool_by_bucket.setdefault(bucket, []).append(slot)
            if opened > 0:
                cycle = active.setdefault(bucket, {
                    "anchor": f"cycle_{idx}", "slots": [], "fills": [], "remaining": Decimal(0),
                })
                cycle["slots"].append(slot)
                cycle["fills"].append(event_fill(ts, opened, px, True,
                                                _fee_share(fee, opened, qty), oid, role=role))
                cycle["remaining"] += opened

    funding_by_sym: dict[str, list[dict[str, Any]]] = {}
    consumed_fund_ids: set[str] = set()

    for idx, tx in enumerate(tx_logs or []):
        tx_id = str(tx.get("id") or f"tx_{idx}")
        sym = str(tx.get("symbol") or "").upper()
        tx_type = str(tx.get("type") or "").strip().upper()
        if tx_type == "SETTLEMENT" and sym:
            f_val = float(tx.get("funding") if tx.get("funding") not in (None, "") else (tx.get("cashFlow") or 0.0))
            funding_by_sym.setdefault(sym, []).append({**tx, "_id": tx_id, "_val": f_val})

    sorted_rows = sorted(
        closed_pnl_rows,
        key=lambda r: (int(r.get("updatedTime") or 0), int(r.get("createdTime") or 0)),
    )

    row_drafts: list[dict[str, Any]] = []
    for row in sorted_rows:
        raw_sym = str(row.get("symbol") or "").upper()
        if not raw_sym:
            continue
        order_id = str(row.get("orderId") or "")
        close_side = str(row.get("side") or "Sell").lower()
        side = "LONG" if close_side == "sell" else "SHORT"
        expected_qty = abs(Decimal(str(row.get("closedSize") or row.get("qty") or 0)))
        qty = float(expected_qty)
        entry_px = float(row.get("avgEntryPrice") or 0.0)
        exit_px = float(row.get("avgExitPrice") or 0.0)
        entry_notional = float(row.get("cumEntryValue") or (entry_px * qty))
        exit_notional = float(row.get("cumExitValue") or (exit_px * qty))
        open_ms = int(row.get("createdTime") or 0)
        close_ms = int(row.get("updatedTime") or open_ms)

        order_key = (raw_sym, order_id)
        priced_exits = exit_fills.get(order_key, [])
        exit_execs = [ex for ex, _ in priced_exits]
        cycle = cycle_by_exit.get(order_key)
        entry_pool = cycle["slots"] if cycle else open_pool_by_bucket.get((raw_sym, side), [])
        entry_execs = []
        entry_fees = []
        rem_need = expected_qty
        cycle_anchor = cycle["anchor"] if cycle else ""
        for slot in entry_pool:
            if slot["ts"] > close_ms or slot["available"] is None:
                continue
            available = slot["available"]
            take = min(rem_need, available)
            ex = slot["ex"]
            fee = usd_fee(ex.get("execFee"), ex.get("feeCurrency") or "USDT")
            entry_fees.append(_fee_share(fee, take, slot["orig_qty"]))
            # Consume a size-less legacy row once for its maker and fee currency metadata.
            slot["available"] = available - take if available > take else None
            rem_need -= take
            entry_execs.append(ex)
            if not cycle_anchor:
                cycle_anchor = str(slot["anchor"])
            if not rem_need:
                break

        if entry_execs:
            earliest_en_ts = min(int(ex.get("execTime") or open_ms) for ex in entry_execs)
            if earliest_en_ts > 0 and (open_ms <= 0 or earliest_en_ts < open_ms):
                open_ms = earliest_en_ts

        exit_fees = [fee for _, fee in priced_exits]
        entry_known = expected_qty > 0 and rem_need == 0 and all(fee is not None for fee in entry_fees)
        exit_known = (expected_qty > 0 and reported_qty.get(order_key) == expected_qty
                      and all(fee is not None for fee in exit_fees))
        entry_gross_fee = sum_fees(fee for fee in entry_fees if fee is not None)
        exit_gross_fee = sum_fees(fee for fee in exit_fees if fee is not None)
        if row.get("openFee") not in (None, ""):
            entry_gross_fee = float(row["openFee"])
            entry_known = True
        if row.get("closeFee") not in (None, ""):
            exit_gross_fee = float(row["closeFee"])
            exit_known = True

        row_drafts.append(
            {
                "raw_sym": raw_sym,
                "order_id": order_id,
                "side": side,
                "qty": qty,
                "expected_qty": expected_qty,
                "row_qty": abs(float(row.get("qty") or 0.0)),
                "entry_px": entry_px,
                "exit_px": exit_px,
                "entry_notional": entry_notional,
                "exit_notional": exit_notional,
                "leverage": float(row.get("leverage") or 0.0),
                "open_ms": open_ms,
                "close_ms": close_ms,
                "entry_execs": entry_execs,
                "exit_execs": exit_execs,
                "has_open_fee": row.get("openFee") not in (None, ""),
                "entry_known": entry_known,
                "exit_known": exit_known,
                "entry_gross_fee": entry_gross_fee,
                "exit_gross_fee": exit_gross_fee,
                "closed_pnl": float(row["closedPnl"]) if row.get("closedPnl") not in (None, "") else None,
                "cycle_anchor": cycle_anchor,
                "cycle": cycle,
            }
        )

    grouped_drafts: list[list[dict[str, Any]]] = []
    anchor_map: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for dr in row_drafts:
        anc = dr["cycle_anchor"]
        if anc:
            gk = (dr["raw_sym"], dr["side"], anc)
            if gk not in anchor_map:
                grp_list: list[dict[str, Any]] = []
                anchor_map[gk] = grp_list
                grouped_drafts.append(grp_list)
            anchor_map[gk].append(dr)
        else:
            grouped_drafts.append([dr])

    windows = []
    for grp in grouped_drafts:
        entries = {str(e["orderId"]) for d in grp for e in d["entry_execs"] if e.get("orderId")}
        exits = {d["order_id"] for d in grp if d["order_id"]}
        windows.append(RebateWindow(grp[0]["raw_sym"], min(d["open_ms"] for d in grp),
                                    max(d["close_ms"] for d in grp), entries, exits))
    receipts = match_receipts(windows, bybit_rebate_receipts(tx_logs or []))
    records: list[dict[str, Any]] = []
    for index, grp in enumerate(grouped_drafts):
        last_dr = grp[-1]
        raw_sym = last_dr["raw_sym"]
        side = last_dr["side"]
        qty = sum(d["qty"] for d in grp)
        entry_notional = sum(d["entry_notional"] for d in grp)
        exit_notional = sum(d["exit_notional"] for d in grp)
        entry_px = (entry_notional / qty) if qty > 0 else last_dr["entry_px"]
        exit_px = (exit_notional / qty) if qty > 0 else last_dr["exit_px"]
        open_ms = min(d["open_ms"] for d in grp)
        close_ms = max(d["close_ms"] for d in grp)
        entry_execs = [e for d in grp for e in d["entry_execs"]]
        exit_execs = [e for d in grp for e in d["exit_execs"]]
        cycle = last_dr["cycle"]
        cycle_fills = cycle["fills"] if cycle else []
        matched_exit_qty = sum(f["qty"] for f in cycle_fills if not f["is_entry"])
        events = []
        expected_qty = sum(d["expected_qty"] for d in grp)
        if matched_exit_qty > expected_qty:
            cycle_fills = [f for f in cycle_fills if f["time_ms"] <= close_ms]
            matched_exit_qty = sum(f["qty"] for f in cycle_fills if not f["is_entry"])
        allocation_events = []
        if cycle_fills and matched_exit_qty == expected_qty:
            # Native close quantities release pooled entry fees even before every exit fill arrives.
            # Keep statement-only boundaries out of the public execution chronology.
            if any("statement_exit_price" in f for f in cycle_fills):
                allocation_fills = [{**f, "price": f["statement_exit_price"]} if "statement_exit_price" in f else f
                                    for f in cycle_fills]
                allocation_events = build_position_events(allocation_fills, side=side, linear=True)
            else:
                events = build_position_events(cycle_fills, side=side, linear=True)
                allocation_events = events
        if allocation_events:
            exits_by_order: dict[str, list[dict[str, Any]]] = {}
            for event in allocation_events:
                if event["action"] in {"REDUCE", "CLOSE"}:
                    exits_by_order.setdefault(event["order_id"], []).append(event)
            for draft in grp:
                matched = exits_by_order.get(draft["order_id"], [])
                if matched and not draft["has_open_fee"]:
                    fees = [e["allocated_entry_fee_usd"] for e in matched]
                    if all(fee is not None for fee in fees):
                        draft["entry_gross_fee"] = sum_fees(fees)
                    else:
                        draft["entry_known"] = False
        entry_gross_fee = sum_fees(d["entry_gross_fee"] for d in grp)
        exit_gross_fee = sum_fees(d["exit_gross_fee"] for d in grp)

        entry_known = all(d["entry_known"] for d in grp)
        exit_known = all(d["exit_known"] for d in grp)

        # The execution currency proves how a fee was paid. It does not prove
        # the pre-discount rate or a dollar discount, even on a fully settled leg.
        entry_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in entry_execs)
        exit_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in exit_execs)

        en_makers = any(bool(e.get("isMaker")) for e in entry_execs)
        en_takers = any(not bool(e.get("isMaker")) for e in entry_execs)
        ex_makers = any(bool(e.get("isMaker")) for e in exit_execs)
        ex_takers = any(not bool(e.get("isMaker")) for e in exit_execs)
        entry_is_maker = en_makers and not en_takers
        exit_is_maker = ex_makers and not ex_takers
        entry_mode_code = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        exit_mode_code = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")
        entry_bps = (entry_gross_fee / entry_notional * 10_000) if entry_notional > 0 else 0.0
        exit_bps = (exit_gross_fee / exit_notional * 10_000) if exit_notional > 0 else 0.0

        # Match SETTLEMENT funding logs within [open_ms, close_ms]
        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_sym.get(raw_sym, []):
            if fl["_id"] in consumed_fund_ids:
                continue
            fts = int(fl.get("transactionTime") or 0)
            if open_ms - 5_000 <= fts <= close_ms + 5_000:
                consumed_fund_ids.add(fl["_id"])
                funding_pnl += float(fl["_val"])
                funding_receipts.append((fts, fl["_val"]))

        total_fee = sum_fees((entry_gross_fee, exit_gross_fee))

        matched = receipts[index]
        matched_reb_amt = sum_fees(c.amount for c, _ in matched)
        eff_ratio = max(0.0, min(1.0, rebate_ratio)) if entry_known and exit_known and not matched else 0.0
        entry_settled = sum_fees(c.amount for c, leg in matched if leg == "entry")
        exit_settled = sum_fees(c.amount for c, leg in matched if leg == "exit")
        entry_pending = max(0.0, entry_gross_fee) * eff_ratio
        exit_pending = max(0.0, exit_gross_fee) * eff_ratio
        entry_rebate = sum_fees((entry_settled, entry_pending))
        exit_rebate = sum_fees((exit_settled, exit_pending))
        pending_rebate = sum_fees((entry_pending, exit_pending))
        total_rebate = sum_fees((matched_reb_amt, pending_rebate))
        entry_net_fee = sum_fees((entry_gross_fee, -entry_rebate))
        exit_net_fee = sum_fees((exit_gross_fee, -exit_rebate))

        for draft in grp:
            if draft["closed_pnl"] is not None and draft["entry_known"] and draft["exit_known"]:
                draft["gross_pnl"] = draft["closed_pnl"] + draft["entry_gross_fee"] + draft["exit_gross_fee"]
            else:
                draft["gross_pnl"] = (draft["exit_notional"] - draft["entry_notional"]) * (1 if side == "LONG" else -1)
        gross_pnl = round(sum(d["gross_pnl"] for d in grp), 6)
        for draft in grp:
            if draft["closed_pnl"] is None and draft["entry_known"] and draft["exit_known"]:
                draft["closed_pnl"] = draft["gross_pnl"] - draft["entry_gross_fee"] - draft["exit_gross_fee"]
        net_known = all(d["closed_pnl"] is not None for d in grp)
        book_pnl = sum_fees((sum_fees(d["closed_pnl"] for d in grp), funding_pnl)) if net_known else 0.0
        net_pnl = sum_fees((book_pnl, total_rebate)) if net_known else 0.0
        remaining = cycle["remaining"] if cycle else 0
        is_partial_bb = remaining > 0 or len(grp) > 1 or any(d["qty"] < d["row_qty"] for d in grp)

        bb_exit_batches: list[dict[str, Any]] = []
        if len(grp) > 1:
            rem_bb_gpnl = gross_pnl
            for b_i, d_it in enumerate(grp):
                b_last = b_i == len(grp) - 1
                b_exs = d_it["exit_execs"]
                b_fee = float(d_it["exit_gross_fee"])
                b_mnt = any(str(e.get("feeCurrency") or "").upper() == "MNT" for e in b_exs)
                b_settled = sum_fees(c.amount for c, leg in matched if leg == "exit" and c.order == d_it["order_id"])
                b_pending = max(0.0, b_fee) * eff_ratio
                b_reb = sum_fees((b_settled, b_pending))
                b_net_f = sum_fees((b_fee, -b_reb))
                b_mk = any(bool(e.get("isMaker")) for e in b_exs)
                b_tk = any(not bool(e.get("isMaker")) for e in b_exs)
                b_role = "MAKER" if (b_mk and not b_tk) else "TAKER"
                b_mode = "MIXED" if (b_mk and b_tk) else ("LIMIT_MAKER" if b_mk else "MARKET_TAKER")
                b_not = float(d_it["exit_notional"])
                b_bps = round(b_fee / b_not * 10_000, 2) if b_not > 0 else 0.0
                b_gpnl = rem_bb_gpnl if b_last else d_it["gross_pnl"]
                rem_bb_gpnl -= b_gpnl
                b_ts = int(d_it["close_ms"])
                bb_exit_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": d_it["order_id"],
                        "qty": round(float(d_it["qty"]), 6),
                        "role": b_role,
                        "mode_code": b_mode,
                        "fee_known": d_it["exit_known"],
                        "fee_bps": b_bps if d_it["exit_known"] else None,
                        "time_ms": b_ts,
                        "time_str": _fmt_bj_ms(b_ts),
                        "avg_price": round(float(d_it["exit_px"]), 6),
                        "notional_usd": round(b_not, 2),
                        "gross_fee_usd": b_fee,
                        "discount_saved_usd": 0.0,
                        "discount_asset": "MNT" if b_mnt else "",
                        "settled_rebate_usd": b_settled, "pending_rebate_usd": b_pending,
                        "rebate_status": rebate_state(b_settled, b_pending), "rebate_usd": b_reb,
                        "net_fee_usd": b_net_f,
                        "gross_pnl_usd": round(b_gpnl, 4),
                        "net_pnl_usd": round(b_gpnl - b_net_f, 4) if d_it["exit_known"] else None,
                    }
                )

        sym = _normalize_bybit_symbol(raw_sym)
        bb_levs = [float(d.get("leverage") or 0.0) for d in grp if float(d.get("leverage") or 0.0) > 0]
        bb_eff_lev = bb_levs[-1] if bb_levs else 0.0
        bb_margin = sum(
            float(d["entry_notional"]) / float(d["leverage"])
            for d in grp
            if float(d.get("entry_notional") or 0.0) > 0 and float(d.get("leverage") or 0.0) > 0
        )
        bb_roi_fields = trade_roi_fields(
            book_pnl=book_pnl if net_known else None,
            entry_notional=entry_notional,
            leverage=bb_eff_lev,
            exchange_margin=bb_margin if (len(set(bb_levs)) > 1 and bb_margin > 0) else None,
            net_pnl=net_pnl if net_known else None,
        )
        records.append(
            {
                **cycle_journal_keys(
                    [f"bybit_{d['order_id'] or sym}_{d['close_ms']}" for d in grp], is_partial_bb,
                ),
                "position_events": events,
                "venue_id": "bybit",
                "venue_name": "Bybit",
                "venue_name_zh": "Bybit",
                "symbol": sym,
                "side": side,
                "qty": round(qty, 6),
                **bb_roi_fields,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(gross_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "rebates_by_day": dated_cash([(c.time, c.amount) for c, _ in matched]),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": book_pnl,
                "total_fee_usd": total_fee,
                "net_pnl_known": net_known,
                **({"statement_net_by_day": dated_cash([(d["close_ms"], d["closed_pnl"]) for d in grp])}
                   if net_known and not (entry_known and exit_known) else {}),
                "total_fee_known": entry_known and exit_known,
                "total_rebate_usd": total_rebate,
                "settled_rebate_usd": matched_reb_amt,
                "pending_rebate_usd": pending_rebate,
                "realized_net_pnl_usd": sum_fees((book_pnl, matched_reb_amt)) if net_known else 0.0,
                "_settled_rebate_bills": {c.id: leg for c, leg in matched},
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": sum_fees((total_fee, -total_rebate)),
                "net_pnl_usd": net_pnl,
                "rebate_status": rebate_state(matched_reb_amt, pending_rebate),
                "is_partial_close": is_partial_bb,
                "entry_leg": {
                    "role": "MAKER" if entry_is_maker else "TAKER",
                    "mode_code": entry_mode_code,
                    "fee_known": entry_known,
                    "fee_bps": round(entry_bps, 2) if entry_known else None,
                    "time_ms": open_ms,
                    "avg_price": round(entry_px, 6),
                    "notional_usd": round(entry_notional, 2),
                    "gross_fee_usd": entry_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "MNT" if entry_mnt else "",
                    "rebate_usd": entry_rebate,
                    "rebate_pct": round((entry_rebate / entry_gross_fee) * 100.0, 2) if entry_gross_fee > 0 else round(eff_ratio * 100.0, 2),
                    "net_fee_usd": entry_net_fee,
                    "settled_rebate_usd": entry_settled, "pending_rebate_usd": entry_pending,
                    "rebate_status": rebate_state(entry_settled, entry_pending),
                    "settled_at": _fmt_bj_ms(max(c.time for c, leg in matched if leg == "entry")) if entry_settled else "",
                },
                "exit_leg": {
                    "role": "MAKER" if exit_is_maker else "TAKER",
                    "mode_code": exit_mode_code,
                    "fee_known": exit_known,
                    "fee_bps": round(exit_bps, 2) if exit_known else None,
                    "time_ms": close_ms,
                    "avg_price": round(exit_px, 6),
                    "notional_usd": round(exit_notional, 2),
                    "gross_fee_usd": exit_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "MNT" if exit_mnt else "",
                    "rebate_usd": exit_rebate,
                    "rebate_pct": round((exit_rebate / exit_gross_fee) * 100.0, 2) if exit_gross_fee > 0 else round(eff_ratio * 100.0, 2),
                    "net_fee_usd": exit_net_fee,
                    "settled_rebate_usd": exit_settled, "pending_rebate_usd": exit_pending,
                    "rebate_status": rebate_state(exit_settled, exit_pending),
                    "settled_at": _fmt_bj_ms(max(c.time for c, leg in matched if leg == "exit")) if exit_settled else "",
                },
                "exit_batches": bb_exit_batches,
            }
        )
    for pos in positions or ():
        symbol = str(pos.get("symbol") or "").upper()
        token = str(pos.get("side") or "").lower()
        if token not in {"buy", "sell"}:
            continue
        side = "LONG" if token == "buy" else "SHORT"
        cycle = active.get((symbol, side))
        if cycle:
            raw = project_live_reduction(
                venue="bybit", symbol=_normalize_bybit_symbol(symbol), side=side, fills=cycle["fills"],
                remaining_qty=pos.get("size"), avg_entry_price=pos.get("avgPrice"), journals={}, history=records,
            )
            if raw:
                records.append({**normalize_internal_record_to_public_trade(
                    raw, venue_id="bybit", venue_name="Bybit", venue_name_zh="Bybit", color_token="",
                ), "_journal_keys": raw.get("_journal_keys", [])})
    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
