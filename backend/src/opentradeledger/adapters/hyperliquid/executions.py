from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from opentradeledger.adapters.cycle_evidence import cycle_journal_keys, event_fill, usd_fee
from opentradeledger.adapters.hyperliquid.records import _norm_hl_symbol, funding_record_key
from opentradeledger.core.position_lifecycle import build_position_events, dated_cash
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


def normalize_hyperliquid_closed_trades(
    fills: list[dict[str, Any]],
    funding_rows: Optional[list[dict[str, Any]]] = None,
    *,
    observed_leverages: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Reconstructs closed perpetual trades with exact entry/exit fees, Maker rebates (`fee < 0`), and funding."""
    obs_lev_idx = index_observed_leverages(observed_leverages)
    sorted_fills = sorted(
        (f for f in fills if isinstance(f, dict) and not str(f.get("coin") or "").startswith("@")),
        key=lambda f: (int(f.get("time") or 0), int(f.get("tid") or 0)),
    )

    funding_by_coin: dict[str, list[dict[str, Any]]] = {}
    consumed_funding: set[tuple[int, str, str]] = set()
    for fr in funding_rows or []:
        if not isinstance(fr, dict):
            continue
        delta = fr.get("delta") if isinstance(fr.get("delta"), dict) else fr
        coin = str(delta.get("coin") or fr.get("coin") or "").strip().upper()
        if not coin:
            continue
        ts = int(fr.get("time") or delta.get("time") or 0)
        usdc = float(delta.get("usdc") or fr.get("usdc") or 0.0)
        fid = funding_record_key(fr)
        funding_by_coin.setdefault(coin, []).append({"_id": fid, "time": ts, "usdc": usdc})

    open_lots: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []

    def _emit_hl_record(
        *,
        coin_key: str,
        raw_coin: str,
        trade_side: str,
        qty: float,
        open_ms: int,
        close_ms: int,
        entry_px: float,
        exit_px: float,
        entry_notional: float,
        exit_notional: float,
        entry_gross_fee: float,
        exit_gross_fee: float,
        entry_rebate: float,
        exit_rebate: float,
        en_known: bool,
        ex_known: bool,
        net_known: bool,
        en_makers: bool,
        en_takers: bool,
        ex_makers: bool,
        ex_takers: bool,
        closed_pnl: float,
        tid_str: str,
        is_partial: bool,
        exit_batches: list[dict[str, Any]] | None = None,
        journal_keys: list[str] | None = None,
        position_events: list[dict[str, Any]] | None = None,
    ) -> None:
        funding_pnl = 0.0
        funding_receipts = []
        for fl in funding_by_coin.get(coin_key, []):
            if fl["_id"] in consumed_funding:
                continue
            if open_ms - 5_000 <= fl["time"] <= close_ms + 5_000:
                consumed_funding.add(fl["_id"])
                funding_pnl += float(fl["usdc"])
                funding_receipts.append((fl["time"], fl["usdc"]))

        total_fee = sum_fees((entry_gross_fee, exit_gross_fee))
        total_rebate = sum_fees((entry_rebate, exit_rebate))
        net_fee = sum_fees((total_fee, -total_rebate))
        book_pnl = round(closed_pnl - total_fee + funding_pnl, 6)
        net_pnl = round(book_pnl + total_rebate, 6)

        entry_bps = (entry_gross_fee / entry_notional * 10_000) if entry_notional > 0 else 0.0
        exit_bps = (exit_gross_fee / exit_notional * 10_000) if exit_notional > 0 else 0.0
        sym = _norm_hl_symbol(raw_coin)
        settled_str = _fmt_bj_ms(close_ms) if total_rebate > 0 else ""
        en_is_maker = en_makers and not en_takers
        ex_is_maker = ex_makers and not ex_takers
        en_mode = "MIXED" if (en_makers and en_takers) else ("LIMIT_MAKER" if en_makers else "MARKET_TAKER")
        ex_mode = "MIXED" if (ex_makers and ex_takers) else ("LIMIT_MAKER" if ex_makers else "MARKET_TAKER")

        if not net_known:
            book_pnl = net_pnl = 0.0
        hl_obs_lev = match_observed_leverage(
            obs_lev_idx, symbol=sym, side=trade_side, open_ms=open_ms, close_ms=close_ms,
        )
        hl_roi_fields = (
            trade_roi_fields(
                book_pnl=book_pnl if net_known else None,
                entry_notional=entry_notional,
                leverage=hl_obs_lev,
                net_pnl=net_pnl if net_known else None,
                basis_override="observed_live_leverage",
            )
            if hl_obs_lev is not None
            else {}
        )
        records.append(
            {
                **cycle_journal_keys(journal_keys or [f"hl_{tid_str}_{close_ms}"], is_partial),
                "position_events": position_events or [],
                "venue_id": "hyperliquid",
                "venue_name": "Hyperliquid",
                "venue_name_zh": "Hyperliquid",
                "symbol": sym,
                "side": trade_side,
                "qty": round(qty, 8),
                **hl_roi_fields,
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "gross_pnl_usd": round(closed_pnl, 4),
                "funding_pnl_usd": round(funding_pnl, 4),
                "funding_by_day": dated_cash(funding_receipts),
                "book_pnl_usd": round(book_pnl, 4),
                "total_fee_known": net_known,
                "net_pnl_known": net_known,
                "total_fee_usd": total_fee,
                "total_rebate_usd": total_rebate,
                "total_discount_saved_usd": 0.0,
                "net_fee_usd": net_fee,
                "net_pnl_usd": round(net_pnl, 4),
                "rebate_status": "SETTLED",
                "is_partial_close": is_partial,
                "entry_leg": {
                    "role": "MAKER" if en_is_maker else "TAKER",
                    "mode_code": en_mode,
                    "fee_known": en_known,
                    "fee_bps": round(entry_bps, 2) if en_known else None,
                    "time_ms": open_ms,
                    "avg_price": round(entry_px, 6),
                    "notional_usd": round(entry_notional, 2),
                    "gross_fee_usd": entry_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": entry_rebate,
                    "rebate_pct": 100.0 if entry_rebate > 0 and entry_gross_fee == 0 else (
                        round((entry_rebate / entry_gross_fee) * 100.0, 2) if entry_gross_fee > 0 else 0.0
                    ),
                    "net_fee_usd": sum_fees((entry_gross_fee, -entry_rebate)),
                    "rebate_status": "SETTLED",
                    "settled_at": settled_str,
                },
                "exit_leg": {
                    "role": "MAKER" if ex_is_maker else "TAKER",
                    "mode_code": ex_mode,
                    "fee_known": ex_known,
                    "fee_bps": round(exit_bps, 2) if ex_known else None,
                    "time_ms": close_ms,
                    "avg_price": round(exit_px, 6),
                    "notional_usd": round(exit_notional, 2),
                    "gross_fee_usd": exit_gross_fee,
                    "discount_saved_usd": 0.0,
                    "discount_asset": "",
                    "rebate_usd": exit_rebate,
                    "rebate_pct": 100.0 if exit_rebate > 0 and exit_gross_fee == 0 else (
                        round((exit_rebate / exit_gross_fee) * 100.0, 2) if exit_gross_fee > 0 else 0.0
                    ),
                    "net_fee_usd": sum_fees((exit_gross_fee, -exit_rebate)),
                    "rebate_status": "SETTLED",
                    "settled_at": settled_str,
                },
                "exit_batches": list(exit_batches or []),
            }
        )

    def _flush_hl_lot(coin_key: str, lot: dict[str, Any], *, full_close: bool) -> None:
        exits = lot.get("exits") or []
        if not exits:
            return
        closed_q = sum(float(x["sz"]) for x in exits)
        open_q = float(lot["qty"])
        alloc_ratio = 1.0 if (full_close or open_q <= 1e-12) else min(1.0, closed_q / open_q)
        open_ms = int(lot["open_ms"])
        close_ms = max(int(x["ts"]) for x in exits)
        entry_notional = float(lot["notional"]) * alloc_ratio
        entry_px = (float(lot["notional"]) / open_q) if open_q > 0 else float(exits[0]["px"])
        entry_gross_fee = float(lot["gross_fee"]) * alloc_ratio
        entry_rebate = float(lot["rebate"]) * alloc_ratio
        exit_notional = sum(float(x["notional"]) for x in exits)
        exit_px = (exit_notional / closed_q) if closed_q > 0 else float(exits[-1]["px"])
        exit_gross_fee = sum_fees(float(x["fee_paid"]) for x in exits)
        exit_rebate = sum_fees(float(x["maker_rebate"]) for x in exits)
        events = (
            build_position_events(lot["event_fills"], side=str(exits[-1]["trade_side"]), linear=True)
            if lot["from_flat"] else []
        )
        for fill, event in zip(exits, (e for e in events if e["action"] in {"REDUCE", "CLOSE"})):
            if event["gross_pnl_usd"] is not None:
                fill["closed_pnl"] = event["gross_pnl_usd"]
        closed_pnl_sum = sum(float(x["closed_pnl"]) for x in exits)
        distinct_oids = {str(x["oid"]) for x in exits if x.get("oid")}
        distinct_ts = {int(x["ts"]) for x in exits}
        is_partial = (not full_close) or len(distinct_oids) > 1 or (len(exits) > 1 and len(distinct_ts) > 1)
        hl_batches: list[dict[str, Any]] = []
        hl_by_oid: dict[str, list[dict[str, Any]]] = {}
        for idx_e, x_e in enumerate(exits):
            ok_e = str(x_e.get("oid") or "").strip() or f"ts_{x_e['ts']}_{idx_e}"
            hl_by_oid.setdefault(ok_e, []).append(x_e)
        if len(hl_by_oid) > 1:
            ordered_hl = sorted(hl_by_oid.values(), key=lambda g_e: max(int(y["ts"]) for y in g_e))
            for b_i, g_e in enumerate(ordered_hl):
                bq = sum(float(y["sz"]) for y in g_e)
                bnot = sum(float(y["notional"]) for y in g_e)
                bpx = (bnot / bq) if bq > 0 else float(g_e[-1]["px"])
                bfee = sum_fees(float(y["fee_paid"]) for y in g_e)
                breb = sum_fees(float(y["maker_rebate"]) for y in g_e)
                batch_known = all(y["fee_known"] for y in g_e)
                bnetf = sum_fees((bfee, -breb))
                bgpnl = sum(float(y["closed_pnl"]) for y in g_e)
                bmk = any(bool(y["is_maker"]) for y in g_e)
                btk = any(not bool(y["is_maker"]) for y in g_e)
                bts = max(int(y["ts"]) for y in g_e)
                hl_batches.append(
                    {
                        "batch_index": b_i + 1,
                        "order_id": str(g_e[0].get("oid") or ""),
                        "qty": round(bq, 8),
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
        _emit_hl_record(
            coin_key=coin_key,
            raw_coin=str(lot["raw_coin"]),
            trade_side=str(exits[-1]["trade_side"]),
            qty=closed_q,
            open_ms=open_ms,
            close_ms=close_ms,
            entry_px=entry_px,
            exit_px=exit_px,
            entry_notional=entry_notional,
            exit_notional=exit_notional,
            entry_gross_fee=entry_gross_fee,
            exit_gross_fee=exit_gross_fee,
            entry_rebate=entry_rebate,
            exit_rebate=exit_rebate,
            en_known=lot["entry_fees_known"],
            ex_known=all(x["fee_known"] for x in exits),
            net_known=lot["entry_fees_known"] and all(x["fee_known"] for x in exits),
            en_makers=bool(lot["maker_notional"] > 0),
            en_takers=bool(lot["taker_notional"] > 0),
            ex_makers=any(bool(x["is_maker"]) for x in exits),
            ex_takers=any(not bool(x["is_maker"]) for x in exits),
            closed_pnl=closed_pnl_sum,
            tid_str=str(exits[-1]["tid_str"]),
            is_partial=is_partial,
            exit_batches=hl_batches,
            journal_keys=[f"hl_{x['tid_str']}_{x['ts']}" for x in exits],
            position_events=events,
        )

    for idx, fill in enumerate(sorted_fills):
        raw_coin = str(fill.get("coin") or "").strip()
        if not raw_coin or "/" in raw_coin:
            continue
        coin_key = raw_coin.upper()
        px = float(fill.get("px") or 0.0)
        sz = abs(float(fill.get("sz") or 0.0))
        if px <= 0 or sz <= 0:
            continue
        ts = int(fill.get("time") or 0)
        charged = usd_fee(fill.get("fee"), fill.get("feeToken") or "USDC")
        fee_paid = max(0.0, charged or 0.0)
        maker_rebate = max(0.0, -(charged or 0.0))
        crossed = bool(fill.get("crossed", True))
        event_role = ("taker" if crossed else "maker") if fill.get("crossed") is not None else ""
        dir_str = str(fill.get("dir") or "").strip()
        closed_pnl = float(fill.get("closedPnl") or 0.0)
        side_tok = str(fill.get("side") or "").upper()
        tid_str = str(fill.get("tid") or fill.get("oid") or idx)
        oid_str = str(fill.get("oid") or "").strip()

        is_close = ("Close" in dir_str) or (">" in dir_str) or (abs(closed_pnl) > 1e-9)
        if not is_close:
            lot = open_lots.setdefault(
                coin_key,
                {
                    "raw_coin": raw_coin,
                    "qty": 0.0,
                    "closed_qty": 0.0,
                    "notional": 0.0,
                    "gross_fee": 0.0,
                    "rebate": 0.0,
                    "open_ms": float(ts),
                    "maker_notional": 0.0,
                    "taker_notional": 0.0,
                    "from_flat": abs(float(fill.get("startPosition") or 0.0)) <= 1e-12,
                    "entry_fees_known": True,
                    "event_fills": [],
                    "exits": [],
                },
            )
            if (lot["qty"] - lot["closed_qty"]) <= 1e-12 and not lot["exits"]:
                lot["open_ms"] = float(ts)
            lot["raw_coin"] = raw_coin
            lot["entry_fees_known"] &= charged is not None
            lot["event_fills"].append(event_fill(ts, sz, px, True, charged, oid_str, role=event_role))
            lot["qty"] += sz
            lot["notional"] += px * sz
            lot["gross_fee"] = sum_fees((lot["gross_fee"], fee_paid))
            lot["rebate"] = sum_fees((lot["rebate"], maker_rebate))
            if not crossed:
                lot["maker_notional"] += px * sz
            else:
                lot["taker_notional"] += px * sz
            continue

        # Determine closed trade direction: closing Long sells ("A"), closing Short buys ("B")
        if "Long" in dir_str and not dir_str.startswith("Short >"):
            trade_side = "LONG"
        elif "Short" in dir_str and not dir_str.startswith("Long >"):
            trade_side = "SHORT"
        else:
            trade_side = "LONG" if side_tok in {"A", "SELL"} else "SHORT"

        lot = open_lots.get(coin_key)
        rem_open_q = (float(lot["qty"]) - float(lot["closed_qty"])) if lot else 0.0
        if lot and rem_open_q > 1e-12:
            event_gross = closed_pnl if fill.get("closedPnl") not in (None, "") else None
            if sz <= rem_open_q + 1e-9:
                lot["event_fills"].append(event_fill(ts, sz, px, False, charged, oid_str, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "sz": sz,
                        "px": px,
                        "notional": px * sz,
                        "fee_known": charged is not None,
                        "fee_paid": fee_paid,
                        "maker_rebate": maker_rebate,
                        "closed_pnl": closed_pnl,
                        "is_maker": not crossed,
                        "ts": ts,
                        "oid": oid_str,
                        "tid_str": tid_str,
                        "trade_side": trade_side,
                    }
                )
                lot["closed_qty"] += sz
                if float(lot["qty"]) - float(lot["closed_qty"]) <= 1e-9:
                    _flush_hl_lot(coin_key, lot, full_close=True)
                    open_lots.pop(coin_key, None)
            else:
                close_sh = rem_open_q / sz
                open_sh = 1.0 - close_sh
                lot["event_fills"].append(event_fill(ts, rem_open_q, px, False,
                                                    charged * close_sh if charged is not None else None,
                                                    oid_str, gross=event_gross, role=event_role))
                lot["exits"].append(
                    {
                        "sz": rem_open_q,
                        "px": px,
                        "notional": px * rem_open_q,
                        "fee_known": charged is not None,
                        "fee_paid": fee_paid * close_sh,
                        "maker_rebate": maker_rebate * close_sh,
                        "closed_pnl": closed_pnl,
                        "is_maker": not crossed,
                        "ts": ts,
                        "oid": oid_str,
                        "tid_str": tid_str,
                        "trade_side": trade_side,
                    }
                )
                lot["closed_qty"] = float(lot["qty"])
                _flush_hl_lot(coin_key, lot, full_close=True)
                rem_sz = sz - rem_open_q
                open_lots[coin_key] = {
                    "raw_coin": raw_coin,
                    "qty": rem_sz,
                    "closed_qty": 0.0,
                    "notional": px * rem_sz,
                    "gross_fee": fee_paid * open_sh,
                    "rebate": maker_rebate * open_sh,
                    "open_ms": float(ts),
                    "maker_notional": (px * rem_sz) if not crossed else 0.0,
                    "taker_notional": (px * rem_sz) if crossed else 0.0,
                    "from_flat": True,
                    "entry_fees_known": charged is not None,
                    "event_fills": [event_fill(ts, rem_sz, px, True,
                                               charged * open_sh if charged is not None else None, oid_str, role=event_role)],
                    "exits": [],
                }
        else:
            if sz > 0:
                entry_px = (px - closed_pnl / sz) if trade_side == "LONG" else (px + closed_pnl / sz)
                if entry_px <= 0:
                    entry_px = px
            else:
                entry_px = px
            _emit_hl_record(
                coin_key=coin_key,
                raw_coin=raw_coin,
                trade_side=trade_side,
                qty=sz,
                open_ms=ts,
                close_ms=ts,
                entry_px=entry_px,
                exit_px=px,
                entry_notional=entry_px * sz,
                exit_notional=px * sz,
                entry_gross_fee=0.0,
                exit_gross_fee=fee_paid,
                entry_rebate=0.0,
                exit_rebate=maker_rebate,
                en_known=False,
                ex_known=charged is not None,
                net_known=charged is not None,
                en_makers=False,
                en_takers=False,
                ex_makers=not crossed,
                ex_takers=crossed,
                closed_pnl=closed_pnl,
                tid_str=tid_str,
                is_partial=False,
            )

    for ck_rem, lot_rem in list(open_lots.items()):
        if lot_rem.get("exits"):
            _flush_hl_lot(ck_rem, lot_rem, full_close=False)

    records.sort(key=lambda r: (r["close_time_ms"], r["open_time_ms"]), reverse=True)
    return records
