from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, usd_fee
from opentradeledger.adapters.htx.records import (
    _margin_account,
    _native_match_id,
    _scoped_record_key,
    htx_financial_key,
    htx_match_unique_key,
    normalize_htx_symbol,
)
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


def htx_match_realized_pnl(m: dict[str, Any]) -> float:
    if m.get("real_profit") not in (None, ""):
        return float(m["real_profit"])
    if m.get("offset_profitloss") not in (None, ""):
        return float(m["offset_profitloss"])
    return float(m.get("profit") or 0.0)


def normalize_htx_closed_trades(
    matches: list[dict[str, Any]],
    financials: Optional[list[dict[str, Any]]] = None,
    *,
    incomplete_financial_accounts: frozenset[str] = frozenset(),
    observed_leverages: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Reconstructs closed USDT-M swap trades on HTX from `swap_cross_matchresults` & `swap_financial_record`."""
    obs_lev_idx = index_observed_leverages(observed_leverages)
    funding_by_sym: dict[tuple[str, str], list[dict[str, Any]]] = {}
    rebate_rows_by_account: dict[str, list[dict[str, Any]]] = {}
    consumed_fund: set[str] = set()
    for rec in financials or []:
        if not isinstance(rec, dict):
            continue
        # HTX financial_record types 30/31 are funding, 29 is a fee rebate.
        kind = str(rec.get("type") or "")
        if kind == "29":
            rebate_rows_by_account.setdefault(_margin_account(rec), []).append(rec)
        elif kind in {"30", "31"}:
            sym = normalize_htx_symbol(str(rec.get("contract_code") or ""))
            if sym:
                fid = htx_financial_key(rec)
                funding_by_sym.setdefault((sym, _margin_account(rec)), []).append({
                    "_id": fid, "ts": int(rec.get("ts") or 0), "amt": float(rec.get("amount") or 0.0),
                })

    dedup_matches: dict[str, dict[str, Any]] = {}
    for idx_m, m_row in enumerate(matches):
        if isinstance(m_row, dict):
            dedup_matches[htx_match_unique_key(m_row, fallback_idx=idx_m)] = m_row
    unique_matches = list(dedup_matches.values())

    # Preserve existing cross-margin journal IDs when they identify a single
    # receipt. The two match endpoints do not share a documented ID namespace.
    cross_key_counts = Counter(
        (_native_match_id(row), int(row.get("create_date") or row.get("ts") or 0))
        for row in unique_matches if _margin_account(row) == "USDT"
    )
    paid_by_account: dict[str, list[float]] = {}
    for row in unique_matches:
        paid = max(0.0, -(usd_fee(row.get("trade_fee"), row.get("fee_asset") or "USDT") or 0.0))
        paid_by_account.setdefault(_margin_account(row), []).append(paid)
    rebate_ratios = {}
    for account, rows in rebate_rows_by_account.items():
        receipts = snapshot_rebate_receipts("htx", {"financials": rows})
        rebate = sum_fees(float(r.amount) for r in receipts if r.currency in {"USDT", "USD", "USDC"})
        paid = sum_fees(paid_by_account.get(account, []))
        if paid > 0:
            rebate_ratios[account] = min(0.95, rebate / paid)

    sorted_matches = sorted(
        unique_matches,
        key=lambda r: (int(r.get("create_date") or r.get("ts") or 0), htx_match_unique_key(r)),
    )

    open_lots: dict[tuple[str, str, str], dict[str, Any]] = {}
    records: list[dict[str, Any]] = []

    def _emit_htx_record(
        *,
        sym: str,
        account: str,
        trade_side: str,
        qty: float,
        contract_count: float | None,
        open_ms: int,
        close_ms: int,
        en_px: float,
        ex_px: float,
        en_notional: float,
        ex_notional: float,
        en_fee: float,
        ex_fee: float,
        en_reb: float,
        ex_reb: float,
        has_native_credit: bool,
        en_known: bool,
        ex_known: bool,
        entry_history_complete: bool,
        en_makers: bool,
        en_takers: bool,
        ex_makers: bool,
        ex_takers: bool,
        offset_pl: float,
        mid_id: str,
        is_partial: bool,
        exit_batches: list[dict[str, Any]] | None = None,
        journal_keys: list[str] | None = None,
        position_events: list[dict[str, Any]] | None = None,
    ) -> None:
        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_sym.get((sym, account), []):
            if fl["_id"] in consumed_fund:
                continue
            if open_ms - 5_000 <= fl["ts"] <= close_ms + 5_000:
                consumed_fund.add(fl["_id"])
                funding_pnl += float(fl["amt"])
                funding_receipts.append((fl["ts"], fl["amt"]))

        total_fee = sum_fees((en_fee, ex_fee))
        total_rebate = sum_fees((en_reb, ex_reb))
        allocated = sum_fees((en_fee * rebate_ratios.get(account, 0.0), ex_fee * rebate_ratios.get(account, 0.0)))
        book_pnl = round(offset_pl - total_fee + funding_pnl, 6)
        net_pnl = round(book_pnl + total_rebate, 6)
        en_maker = en_makers and not en_takers
        ex_maker = ex_makers and not ex_takers
        en_mode = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        ex_mode = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")

        fee_known = en_known and ex_known
        funding_known = (entry_history_complete and account not in incomplete_financial_accounts
                         and "*" not in incomplete_financial_accounts)
        net_known = fee_known and funding_known
        if not net_known:
            book_pnl = net_pnl = 0.0
        htx_obs_lev = match_observed_leverage(
            obs_lev_idx, symbol=sym, side=trade_side, open_ms=open_ms, close_ms=close_ms,
        )
        htx_roi_fields = (
            trade_roi_fields(
                book_pnl=book_pnl if net_known else None,
                entry_notional=en_notional,
                leverage=htx_obs_lev,
                net_pnl=net_pnl if net_known else None,
                basis_override="observed_live_leverage",
            )
            if htx_obs_lev is not None
            else {}
        )
        records.append(
            {
                **cycle_journal_keys(journal_keys or [f"htx_{mid_id}_{close_ms}"], is_partial),
                "position_events": position_events or [],
                "venue_id": "htx",
                "venue_name": "HTX",
                "venue_name_zh": "火币 HTX",
                "symbol": sym,
                "side": trade_side,
                "qty": round(qty, 6),
                "contract_count": contract_count,
                **htx_roi_fields,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(offset_pl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": round(book_pnl, 4),
                "total_fee_known": fee_known,
                "funding_pnl_known": funding_known,
                "fill_quantity_complete": entry_history_complete,
                "net_pnl_known": net_known,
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
                    "rebate_pct": round((en_reb / en_fee) * 100.0, 2) if en_fee > 0 else (100.0 if en_reb > 0 else 0.0),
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
                    "rebate_pct": round((ex_reb / ex_fee) * 100.0, 2) if ex_fee > 0 else (100.0 if ex_reb > 0 else 0.0),
                    "net_fee_usd": sum_fees((ex_fee, -ex_reb)),
                    "rebate_status": "SETTLED" if ex_reb else "NONE",
                    "settled_at": "",
                },
                "exit_batches": list(exit_batches or []),
            }
        )

    def _flush_htx_lot(sym: str, account: str, trade_side: str, lot: dict[str, Any], *, full_close: bool) -> None:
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
        rebate_ratio = rebate_ratios.get(account, 0.0)
        en_reb = float(lot["rebate"]) * ratio + (en_fee * rebate_ratio)
        ex_notional = sum(float(x["notional"]) for x in exits)
        ex_px = (ex_notional / closed_q) if closed_q > 0 else float(exits[-1]["px"])
        ex_fee = sum_fees(float(x["fee_paid"]) for x in exits)
        ex_reb = sum_fees(float(x["maker_rebate"]) for x in exits) + (ex_fee * rebate_ratio)
        evidence = lot["event_fills"]
        units = {f["qty_unit"] for f in evidence}
        events = build_position_events(evidence, side=trade_side, linear=units == {"base"}) if len(units) == 1 else []
        for fill, event in zip(exits, (e for e in events if e["action"] in {"REDUCE", "CLOSE"})):
            if event["gross_pnl_usd"] is not None:
                fill["offset_pl"] = event["gross_pnl_usd"]
        offset_pl_sum = sum(float(x["offset_pl"]) for x in exits)
        has_turnover_all = all(x["has_turnover"] for x in exits)
        c_cnt = sum(float(x["vol"]) for x in exits) if has_turnover_all else None
        distinct_oids = {str(x["oid"]) for x in exits if x.get("oid")}
        distinct_ts = {int(x["ts"]) for x in exits}
        is_partial = (not full_close) or len(distinct_oids) > 1 or (len(exits) > 1 and len(distinct_ts) > 1)
        htx_batches: list[dict[str, Any]] = []
        htx_by_oid: dict[str, list[dict[str, Any]]] = {}
        for idx_e, x_e in enumerate(exits):
            ok_e = str(x_e.get("oid") or "").strip() or f"ts_{x_e['ts']}_{idx_e}"
            htx_by_oid.setdefault(ok_e, []).append(x_e)
        if len(htx_by_oid) > 1 and (len(distinct_oids) > 1 or len(distinct_ts) > 1):
            ordered_htx = sorted(htx_by_oid.values(), key=lambda g_e: max(int(y["ts"]) for y in g_e))
            for b_i, g_e in enumerate(ordered_htx):
                bq = sum(float(y["qty"]) for y in g_e)
                bnot = sum(float(y["notional"]) for y in g_e)
                bpx = (bnot / bq) if bq > 0 else float(g_e[-1]["px"])
                bfee = sum_fees(float(y["fee_paid"]) for y in g_e)
                breb = sum_fees(float(y["maker_rebate"]) for y in g_e) + (bfee * rebate_ratio)
                batch_known = all(y["fee_known"] for y in g_e)
                bnetf = sum_fees((bfee, -breb))
                bgpnl = sum(float(y["offset_pl"]) for y in g_e)
                bmk = any(bool(y["is_maker"]) for y in g_e)
                btk = any(not bool(y["is_maker"]) for y in g_e)
                bts = max(int(y["ts"]) for y in g_e)
                bvol = sum(float(y["vol"]) for y in g_e) if all(y["has_turnover"] for y in g_e) else None
                htx_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": str(g_e[0].get("oid") or ""),
                        "qty": round(bq, 6),
                        **({"contract_count": bvol} if bvol is not None else {}),
                        "role": "MAKER" if (bmk and not btk) else "TAKER",
                        "mode_code": "MIXED" if (bmk and btk) else ("LIMIT_MAKER" if bmk else "MARKET_TAKER"),
                        "fee_known": batch_known,
                        "fee_bps": round(bfee / bnot * 10_000, 2) if batch_known and bnot > 0 else None,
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
                        "net_pnl_usd": round(bgpnl - bfee + breb, 4) if batch_known else None,
                    }
                )
        _emit_htx_record(
            sym=sym,
            account=account,
            trade_side=trade_side,
            qty=closed_q,
            contract_count=c_cnt,
            open_ms=open_ms,
            close_ms=close_ms,
            en_px=en_px,
            ex_px=ex_px,
            en_notional=en_notional,
            ex_notional=ex_notional,
            en_fee=en_fee,
            ex_fee=ex_fee,
            en_reb=en_reb,
            ex_reb=ex_reb,
            has_native_credit=bool(lot["rebate"] or any(x["maker_rebate"] for x in exits)),
            en_known=lot["entry_fees_known"],
            entry_history_complete=lot["entry_history_complete"],
            ex_known=all(x["fee_known"] for x in exits),
            en_makers=bool(lot["maker_notional"] > 0),
            en_takers=bool(lot["taker_notional"] > 0),
            ex_makers=any(bool(x["is_maker"]) for x in exits),
            ex_takers=any(not bool(x["is_maker"]) for x in exits),
            offset_pl=offset_pl_sum,
            mid_id=str(exits[-1]["mid_id"]),
            is_partial=is_partial,
            exit_batches=htx_batches,
            journal_keys=[f"htx_{x['mid_id']}_{x['ts']}" for x in exits],
            position_events=events,
        )

    for idx, m in enumerate(sorted_matches):
        sym = normalize_htx_symbol(str(m.get("contract_code") or m.get("symbol") or ""))
        if not sym:
            continue
        account = _margin_account(m)
        ts = int(m.get("create_date") or m.get("ts") or 0)
        px = float(m.get("trade_price") or m.get("price") or 0.0)
        turnover = abs(float(m.get("trade_turnover") or 0.0))
        vol = abs(float(m.get("trade_volume") or m.get("volume") or 0.0))
        qty = (turnover / px) if (turnover > 0 and px > 0) else vol
        if px <= 0 or qty <= 0:
            continue
        # HTX reports a debit as a negative wallet movement.
        raw = m.get("trade_fee")
        charged = usd_fee(-float(raw), m.get("fee_asset") or "USDT") if raw not in (None, "") else None
        fee_paid = max(0.0, charged or 0.0)
        maker_rebate = max(0.0, -(charged or 0.0))
        role_str = str(m.get("role") or "").lower()
        is_maker = role_str == "maker"
        offset = str(m.get("offset") or "").lower()
        direction = str(m.get("direction") or "").lower()
        offset_pl = htx_match_realized_pnl(m)
        oid_str = str(m.get("order_id") or m.get("order_id_str") or "").strip()
        mid_id = _native_match_id(m, idx)
        if account != "USDT" or cross_key_counts[(mid_id, ts)] > 1:
            mid_id = _scoped_record_key(m, mid_id)

        unit = "base" if turnover > 0 else "contracts"

        is_open = offset == "open" and abs(offset_pl) <= 1e-9
        if is_open:
            trade_side = "LONG" if direction == "buy" else "SHORT"
            lot = open_lots.setdefault(
                (sym, account, trade_side),
                {
                    "qty": 0.0,
                    "closed_qty": 0.0,
                    "notional": 0.0,
                    "fee": 0.0,
                    "rebate": 0.0,
                    "open_ms": float(ts),
                    "maker_notional": 0.0,
                    "taker_notional": 0.0,
                    "entry_fees_known": True,
                    "entry_history_complete": True,
                    "event_fills": [],
                    "exits": [],
                },
            )
            if (lot["qty"] - lot["closed_qty"]) <= 1e-12 and not lot["exits"]:
                lot["open_ms"] = float(ts)
            notional_m = turnover if turnover > 0 else (px * qty)
            lot["entry_fees_known"] &= charged is not None
            lot["event_fills"].append(event_fill(ts, qty, px, True, charged, oid_str, qty_unit=unit, role=role_str))
            lot["qty"] += qty
            lot["notional"] += notional_m
            lot["fee"] = sum_fees((lot["fee"], fee_paid))
            lot["rebate"] = sum_fees((lot["rebate"], maker_rebate))
            if is_maker:
                lot["maker_notional"] += notional_m
            else:
                lot["taker_notional"] += notional_m
            continue

        # Closing leg: closing a LONG sells ("sell"), closing a SHORT buys ("buy")
        trade_side = "LONG" if direction == "sell" else "SHORT"
        lot = open_lots.get((sym, account, trade_side))
        rem_open_q = (float(lot["qty"]) - float(lot["closed_qty"])) if lot else 0.0
        ex_notional = turnover if turnover > 0 else (px * qty)
        if lot and rem_open_q > 1e-12:
            # Oversized explicit closes indicate that earlier inventory is missing.
            if qty > rem_open_q + 1e-9:
                lot["entry_fees_known"] = False
                lot["entry_history_complete"] = False
                lot["event_fills"].clear()
            lot["event_fills"].append(event_fill(ts, qty, px, False, charged, oid_str,
                                                gross=offset_pl if any(m.get(k) not in (None, "") for k in
                                                                       ("real_profit", "offset_profitloss", "profit")) else None,
                                                qty_unit=unit, role=role_str))
            lot["exits"].append(
                {
                    "qty": qty,
                    "px": px,
                    "notional": ex_notional,
                    "fee_known": charged is not None,
                    "fee_paid": fee_paid,
                    "maker_rebate": maker_rebate,
                    "offset_pl": offset_pl,
                    "vol": vol,
                    "has_turnover": turnover > 0,
                    "is_maker": is_maker,
                    "ts": ts,
                    "oid": oid_str,
                    "mid_id": mid_id,
                }
            )
            lot["closed_qty"] += min(qty, rem_open_q)
            if float(lot["qty"]) - float(lot["closed_qty"]) <= 1e-9:
                _flush_htx_lot(sym, account, trade_side, lot, full_close=True)
                open_lots.pop((sym, account, trade_side), None)
        else:
            en_px = (px - offset_pl / qty) if trade_side == "LONG" else (px + offset_pl / qty)
            if en_px <= 0:
                en_px = px
            _emit_htx_record(
                sym=sym,
                account=account,
                trade_side=trade_side,
                qty=qty,
                contract_count=vol if turnover > 0 else None,
                open_ms=ts,
                close_ms=ts,
                en_px=en_px,
                ex_px=px,
                en_notional=en_px * qty,
                ex_notional=ex_notional,
                en_fee=0.0,
                ex_fee=fee_paid,
                en_reb=0.0,
                ex_reb=maker_rebate + (fee_paid * rebate_ratios.get(account, 0.0)),
                has_native_credit=bool(maker_rebate),
                en_known=False,
                entry_history_complete=False,
                ex_known=charged is not None,
                en_makers=False,
                en_takers=False,
                ex_makers=is_maker,
                ex_takers=not is_maker,
                offset_pl=offset_pl,
                mid_id=mid_id,
                is_partial=False,
            )

    for (sym_rem, account_rem, side_rem), lot_rem in list(open_lots.items()):
        if lot_rem.get("exits"):
            _flush_htx_lot(sym_rem, account_rem, side_rem, lot_rem, full_close=False)

    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
