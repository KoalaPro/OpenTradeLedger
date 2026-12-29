from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from opentradeledger.adapters.bingx.fill_history import (
    fill_sort_key,
    fill_time,
    parse_bingx_ts_ms,
)
from opentradeledger.adapters.bingx.records import normalize_bingx_symbol
from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, usd_fee
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
from opentradeledger.core.rebate_evidence import snapshot_rebate_receipts
from opentradeledger.core.venue_primitives import (
    index_observed_leverages,
    match_observed_leverage,
    sum_fees,
    trade_roi_fields,
)

TZ_UTC8 = timezone(timedelta(hours=8))


def _fmt_bj_ms(ms: int) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_UTC8).strftime("%m-%d %H:%M")


def _bingx_fee_cost(fill: dict[str, Any]) -> float | None:
    # Swap fill fees are a wallet movement: a negative amount is a debit.
    raw = fill.get("commission")
    if raw in (None, ""):
        raw = fill.get("fee")
    movement = usd_fee(raw, fill.get("commissionAsset") or fill.get("feeAsset") or fill.get("currency") or "USDT")
    return -movement if movement is not None else None


def normalize_bingx_closed_trades(
    fills: list[dict[str, Any]],
    income_rows: Optional[list[dict[str, Any]]] = None,
    *,
    observed_leverages: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Reconstructs closed perpetual trades on BingX from `allFillOrders` & `income` ledger."""
    obs_lev_idx = index_observed_leverages(observed_leverages)
    receipts = snapshot_rebate_receipts("bingx", {"income": income_rows or []})
    rebates_total = sum_fees(float(r.amount) for r in receipts if r.currency in {"USDT", "USD", "USDC"})
    fees_total = sum(max(0.0, _bingx_fee_cost(f) or 0.0) for f in fills if isinstance(f, dict))
    rebate_ratio = min(0.95, rebates_total / fees_total) if fees_total > 0 and rebates_total > 0 else 0.0

    funding_by_sym: dict[str, list[dict[str, Any]]] = {}
    consumed_fund: set[str] = set()
    for idx, inc in enumerate(income_rows or []):
        if not isinstance(inc, dict):
            continue
        if str(inc.get("incomeType") or "").upper() == "FUNDING_FEE":
            sym = normalize_bingx_symbol(str(inc.get("symbol") or ""))
            ts = parse_bingx_ts_ms(inc.get("time"))
            fid = str(inc.get("tranId") or f"bf_{sym}_{ts}_{idx}")
            funding_by_sym.setdefault(sym, []).append({"_id": fid, "time": ts, "val": float(inc.get("income") or 0.0)})

    sorted_fills = sorted(
        (f for f in fills if isinstance(f, dict)),
        key=fill_sort_key,
    )

    open_lots: dict[tuple[str, str], dict[str, Any]] = {}
    records: list[dict[str, Any]] = []

    def _emit_bingx_record(
        *,
        sym: str,
        trade_side: str,
        qty: float,
        open_ms: int,
        close_ms: int,
        en_px: float,
        ex_px: float,
        en_notional: float,
        ex_notional: float,
        en_fee: float,
        ex_fee: float,
        en_known: bool,
        en_makers: bool,
        en_takers: bool,
        ex_makers: bool,
        ex_takers: bool,
        realized_pnl: float,
        oid_id: str,
        is_partial: bool,
        en_credit: float = 0.0,
        ex_credit: float = 0.0,
        ex_known: bool = True,
        exit_batches: list[dict[str, Any]] | None = None,
        journal_keys: list[str] | None = None,
        position_events: list[dict[str, Any]] | None = None,
    ) -> None:
        total_fee = sum_fees((en_fee, ex_fee))
        has_native_credit = bool(en_credit or ex_credit)
        allocated = sum_fees((en_fee * rebate_ratio, ex_fee * rebate_ratio))
        en_reb = en_credit + en_fee * rebate_ratio
        ex_reb = ex_credit + ex_fee * rebate_ratio
        total_rebate = sum_fees((en_reb, ex_reb))

        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_sym.get(sym, []):
            if fl["_id"] in consumed_fund:
                continue
            if open_ms - 5_000 <= fl["time"] <= close_ms + 5_000:
                consumed_fund.add(fl["_id"])
                funding_pnl += float(fl["val"])
                funding_receipts.append((fl["time"], fl["val"]))

        book_pnl = round(realized_pnl - total_fee + funding_pnl, 6)
        net_pnl = round(book_pnl + total_rebate, 6)
        en_maker = en_makers and not en_takers
        ex_maker = ex_makers and not ex_takers
        en_mode = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        ex_mode = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")

        fees_known = en_known and ex_known
        if not fees_known:
            book_pnl = net_pnl = 0.0
        bx_obs_lev = match_observed_leverage(
            obs_lev_idx, symbol=sym, side=trade_side, open_ms=open_ms, close_ms=close_ms,
        )
        bx_roi_fields = (
            trade_roi_fields(
                book_pnl=book_pnl if fees_known else None,
                entry_notional=en_notional,
                leverage=bx_obs_lev,
                net_pnl=net_pnl if fees_known else None,
                basis_override="observed_live_leverage",
            )
            if bx_obs_lev is not None
            else {}
        )
        records.append(
            {
                **cycle_journal_keys(journal_keys or [f"bingx_{oid_id}_{close_ms}"], is_partial),
                "position_events": position_events or [],
                "venue_id": "bingx",
                "venue_name": "BingX",
                "venue_name_zh": "BingX",
                "symbol": sym,
                "side": trade_side,
                "qty": round(qty, 8),
                **bx_roi_fields,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(realized_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": round(book_pnl, 4),
                "total_fee_known": fees_known,
                "net_pnl_known": fees_known,
                "total_fee_usd": total_fee,
                "total_rebate_usd": total_rebate,
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": sum_fees((total_fee, -total_rebate)),
                "net_pnl_usd": round(net_pnl, 4),
                **({"account_allocated_rebate_usd": allocated} if allocated > 0 else {}),
                **({"rebate_basis": "account_allocation"} if allocated > 0 and not has_native_credit else {}),
                "rebate_status": "SETTLED" if total_rebate > 0 else "NONE",
                "is_partial_close": is_partial,
                "entry_leg": {
                    "role": ("MAKER" if en_maker else "TAKER") if en_known else "UNKNOWN",
                    "mode_code": en_mode if en_known else "UNKNOWN",
                    "fee_known": en_known,
                    "fee_bps": round((en_fee / en_notional) * 10_000, 2) if (en_known and en_notional > 0) else None,
                    "time_ms": open_ms,
                    "avg_price": round(en_px, 6),
                    "notional_usd": round(en_notional, 2),
                    "gross_fee_usd": en_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": en_reb,
                    "rebate_pct": round(rebate_ratio * 100.0, 2),
                    "net_fee_usd": sum_fees((en_fee, -en_reb)),
                    "rebate_status": "SETTLED" if en_reb else "NONE",
                    "settled_at": "",
                },
                "exit_leg": {
                    "role": "MAKER" if ex_maker else "TAKER",
                    "mode_code": ex_mode,
                    "fee_known": ex_known,
                    "fee_bps": round((ex_fee / ex_notional) * 10_000, 2) if ex_known and ex_notional > 0 else None,
                    "time_ms": close_ms,
                    "avg_price": round(ex_px, 6),
                    "notional_usd": round(ex_notional, 2),
                    "gross_fee_usd": ex_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": ex_reb,
                    "rebate_pct": round(rebate_ratio * 100.0, 2),
                    "net_fee_usd": sum_fees((ex_fee, -ex_reb)),
                    "rebate_status": "SETTLED" if ex_reb else "NONE",
                    "settled_at": "",
                },
                "exit_batches": list(exit_batches or []),
            }
        )

    def _flush_bingx_lot(sym: str, trade_side: str, lot: dict[str, Any], *, full_close: bool) -> None:
        exits = lot.get("exits") or []
        if not exits:
            return
        closed_q = sum(float(x["qty"]) for x in exits)
        open_q = float(lot["qty"])
        ratio = 1.0 if (full_close or open_q <= 1e-12) else min(1.0, closed_q / open_q)
        open_ms = int(lot["open_ms"])
        close_ms = max(int(x["ts"]) for x in exits)
        en_notional = float(lot["notional"]) * ratio
        en_px = (float(lot["notional"]) / open_q) if open_q > 0 else float(exits[0]["px"])
        en_fee = float(lot["fee"]) * ratio
        ex_notional = sum(float(x["notional"]) for x in exits)
        ex_px = (ex_notional / closed_q) if closed_q > 0 else float(exits[-1]["px"])
        ex_fee = sum_fees(float(x["fee"]) for x in exits)
        events = build_position_events(lot["event_fills"], side=trade_side, linear=True)
        for fill, event in zip(exits, (e for e in events if e["action"] in {"REDUCE", "CLOSE"})):
            if event["gross_pnl_usd"] is not None:
                fill["realized_pnl"] = event["gross_pnl_usd"]
        rpnl_sum = sum(float(x["realized_pnl"]) for x in exits)
        distinct_oids = {str(x["oid_raw"]) for x in exits if x.get("oid_raw")}
        distinct_ts = {int(x["ts"]) for x in exits}
        is_partial = (not full_close) or len(distinct_oids) > 1 or (len(exits) > 1 and len(distinct_ts) > 1)
        bx_batches: list[dict[str, Any]] = []
        bx_by_oid: dict[str, list[dict[str, Any]]] = {}
        for idx_e, x_e in enumerate(exits):
            ok_e = str(x_e.get("oid_raw") or "").strip() or f"ts_{x_e['ts']}_{idx_e}"
            bx_by_oid.setdefault(ok_e, []).append(x_e)
        if len(bx_by_oid) > 1 and (len(distinct_oids) > 1 or len(distinct_ts) > 1):
            ordered_bx = sorted(bx_by_oid.values(), key=lambda g_e: max(int(y["ts"]) for y in g_e))
            for b_i, g_e in enumerate(ordered_bx):
                bq = sum(float(y["qty"]) for y in g_e)
                bnot = sum(float(y["notional"]) for y in g_e)
                bpx = (bnot / bq) if bq > 0 else float(g_e[-1]["px"])
                bfee = sum_fees(float(y["fee"]) for y in g_e)
                breb = sum_fees(y["credit"] for y in g_e) + bfee * rebate_ratio
                bnetf = sum_fees((bfee, -breb))
                bgpnl = sum(float(y["realized_pnl"]) for y in g_e)
                bmk = any(bool(y["is_maker"]) for y in g_e)
                btk = any(not bool(y["is_maker"]) for y in g_e)
                bts = max(int(y["ts"]) for y in g_e)
                bx_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": str(g_e[0].get("oid_raw") or ""),
                        "qty": round(bq, 8),
                        "role": "MAKER" if (bmk and not btk) else "TAKER",
                        "mode_code": "MIXED" if (bmk and btk) else ("LIMIT_MAKER" if bmk else "MARKET_TAKER"),
                        "fee_known": all(y["fee_known"] for y in g_e),
                        "fee_bps": round(bfee / bnot * 10_000, 2) if bnot > 0 else 0.0,
                        "time_ms": bts,
                        "time_str": _fmt_bj_ms(bts),
                        "avg_price": round(bpx, 6),
                        "notional_usd": round(bnot, 2),
                        "gross_fee_usd": bfee,
                        "discount_saved_usd": 0.0,
                        "discount_asset": "",
                        "rebate_usd": breb,
                        "net_fee_usd": bnetf,
                        "gross_pnl_usd": round(bgpnl, 4),
                        "net_pnl_usd": round(bgpnl - bnetf, 4),
                    }
                )
        _emit_bingx_record(
            sym=sym,
            trade_side=trade_side,
            qty=closed_q,
            open_ms=open_ms,
            close_ms=close_ms,
            en_px=en_px,
            ex_px=ex_px,
            en_notional=en_notional,
            ex_notional=ex_notional,
            en_fee=en_fee,
            ex_fee=ex_fee,
            en_credit=lot["credit"] * ratio,
            ex_credit=sum_fees(x["credit"] for x in exits),
            en_known=lot["fee_known"],
            ex_known=all(x["fee_known"] for x in exits),
            en_makers=bool(lot["maker_notional"] > 0),
            en_takers=bool(lot["taker_notional"] > 0),
            ex_makers=any(bool(x["is_maker"]) for x in exits),
            ex_takers=any(not bool(x["is_maker"]) for x in exits),
            realized_pnl=rpnl_sum,
            oid_id=str(exits[-1]["oid_id"]),
            is_partial=is_partial,
            exit_batches=bx_batches,
            journal_keys=[f"bingx_{x['oid_id']}_{x['ts']}" for x in exits],
            position_events=events,
        )

    for idx, f in enumerate(sorted_fills):
        sym = normalize_bingx_symbol(str(f.get("symbol") or ""))
        if not sym:
            continue
        ts = fill_time(f)
        px = float(f.get("price") or f.get("avgPrice") or 0.0)
        qty = abs(float(f.get("qty") or f.get("executedQty") or f.get("volume") or 0.0))
        if px <= 0 or qty <= 0:
            continue
        charged = _bingx_fee_cost(f)
        fee = max(0.0, charged or 0.0)
        credit = max(0.0, -(charged or 0.0))
        native_gross = f.get("realizedPnl") if f.get("realizedPnl") not in (None, "") else f.get("profit")
        realized_pnl = float(native_gross or 0)
        side_raw = str(f.get("side") or "").upper()
        pos_side = str(f.get("positionSide") or "").upper()
        role_raw = str(f.get("role") or ("MAKER" if f.get("maker") else "TAKER")).upper()
        event_role = role_raw if f.get("role") or f.get("maker") is not None else ""
        is_maker = "MAKER" in role_raw
        oid_raw = str(f.get("orderId") or "").strip()
        oid_id = str(f.get("orderId") or f.get("tradeId") or idx)

        if pos_side in {"LONG", "SHORT"}:
            trade_side = pos_side
            is_open = (pos_side == "LONG" and side_raw == "BUY") or (pos_side == "SHORT" and side_raw == "SELL")
        else:
            opposing_side = "SHORT" if side_raw == "BUY" else "LONG"
            is_open = (sym, opposing_side) not in open_lots and abs(realized_pnl) <= 1e-9
            trade_side = "LONG" if (side_raw == "BUY" if is_open else side_raw == "SELL") else "SHORT"

        lot_key = (sym, trade_side)
        if is_open and abs(realized_pnl) <= 1e-9:
            lot = open_lots.setdefault(
                lot_key,
                {
                    "qty": 0.0,
                    "closed_qty": 0.0,
                    "notional": 0.0,
                    "fee": 0.0,
                    "credit": 0.0,
                    "fee_known": True,
                    "open_ms": float(ts),
                    "maker_notional": 0.0,
                    "taker_notional": 0.0,
                    "event_fills": [],
                    "exits": [],
                },
            )
            if (lot["qty"] - lot["closed_qty"]) <= 1e-12 and not lot["exits"]:
                lot["open_ms"] = float(ts)
            lot["event_fills"].append(event_fill(ts, qty, px, True, charged, oid_raw, role=event_role))
            lot["qty"] += qty
            lot["notional"] += px * qty
            lot["fee"] = sum_fees((lot["fee"], fee))
            lot["credit"] = sum_fees((lot["credit"], credit))
            lot["fee_known"] = lot["fee_known"] and charged is not None
            if is_maker:
                lot["maker_notional"] += px * qty
            else:
                lot["taker_notional"] += px * qty
            continue

        lot = open_lots.get(lot_key)
        rem_open_q = (float(lot["qty"]) - float(lot["closed_qty"])) if lot else 0.0
        if lot and rem_open_q > 1e-12:
            event_gross = realized_pnl if native_gross not in (None, "") else None
            if qty <= rem_open_q + 1e-9:
                lot["event_fills"].append(event_fill(ts, qty, px, False, charged, oid_raw, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "qty": qty,
                        "px": px,
                        "notional": px * qty,
                        "fee_known": charged is not None,
                        "credit": credit,
                        "fee": fee,
                        "realized_pnl": realized_pnl,
                        "is_maker": is_maker,
                        "ts": ts,
                        "oid_raw": oid_raw,
                        "oid_id": oid_id,
                    }
                )
                lot["closed_qty"] += qty
                if float(lot["qty"]) - float(lot["closed_qty"]) <= 1e-9:
                    _flush_bingx_lot(sym, trade_side, lot, full_close=True)
                    open_lots.pop(lot_key, None)
            else:
                close_sh = rem_open_q / qty
                open_sh = 1.0 - close_sh
                lot["event_fills"].append(event_fill(ts, rem_open_q, px, False,
                                                    charged * close_sh if charged is not None else None,
                                                    oid_raw, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "qty": rem_open_q,
                        "px": px,
                        "notional": px * rem_open_q,
                        "fee_known": charged is not None,
                        "credit": credit * close_sh,
                        "fee": fee * close_sh,
                        "realized_pnl": realized_pnl,
                        "is_maker": is_maker,
                        "ts": ts,
                        "oid_raw": oid_raw,
                        "oid_id": oid_id,
                    }
                )
                lot["closed_qty"] = float(lot["qty"])
                _flush_bingx_lot(sym, trade_side, lot, full_close=True)
                open_lots.pop(lot_key, None)
                if pos_side not in {"LONG", "SHORT"}:
                    opp_side = "SHORT" if trade_side == "LONG" else "LONG"
                    rem_q = qty - rem_open_q
                    open_lots[(sym, opp_side)] = {
                        "qty": rem_q,
                        "closed_qty": 0.0,
                        "notional": px * rem_q,
                        "fee_known": charged is not None,
                        "credit": credit * open_sh,
                        "fee": fee * open_sh,
                        "open_ms": float(ts),
                        "maker_notional": (px * rem_q) if is_maker else 0.0,
                        "taker_notional": 0.0 if is_maker else (px * rem_q),
                        "event_fills": [event_fill(ts, rem_q, px, True,
                                                   charged * open_sh if charged is not None else None, oid_raw, role=event_role)],
                        "exits": [],
                    }
        else:
            en_px = (px - realized_pnl / qty) if trade_side == "LONG" else (px + realized_pnl / qty)
            if en_px <= 0:
                en_px = px
            _emit_bingx_record(
                sym=sym,
                trade_side=trade_side,
                qty=qty,
                open_ms=ts,
                close_ms=ts,
                en_px=en_px,
                ex_px=px,
                en_notional=en_px * qty,
                ex_notional=px * qty,
                en_fee=0.0,
                ex_credit=credit,
                ex_known=charged is not None,
                ex_fee=fee,
                en_known=False,
                en_makers=False,
                en_takers=False,
                ex_makers=is_maker,
                ex_takers=not is_maker,
                realized_pnl=realized_pnl,
                oid_id=oid_id,
                is_partial=False,
            )

    for (sym_rem, side_rem), lot_rem in list(open_lots.items()):
        if lot_rem.get("exits"):
            _flush_bingx_lot(sym_rem, side_rem, lot_rem, full_close=False)

    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
