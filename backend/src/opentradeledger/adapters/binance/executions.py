from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.binance.fees import (
    BN_FALLBACK_BNB_DISCOUNT_FACTOR,
    BN_PENDING_REBATE_WINDOW_SEC,
    _bnb_usd_at,
    _build_bn_leg,
    _build_bnb_price_lookup,
    _commission_resolver,
)
from opentradeledger.adapters.cycle_evidence import event_fill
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


def _slice_entries(pool: list[dict[str, Any]], share: Decimal) -> list[dict[str, Any]]:
    if share >= Decimal("1") - Decimal("1e-11"):
        taken = list(pool)
        pool.clear()
        return taken
    taken = []
    for en in pool:
        a_qty = en["qty"] * share
        a_not = en["notional"] * share
        a_rpnl = en["rpnl"] * share
        a_fee = en["fee_usd"] * share
        a_credit = en["fee_credit"] * share
        a_bnb = en["bnb_qty"] * share
        a_sav = en["bnb_saved_usd"] * share
        a_sreb = en["settled_reb_usd"] * share
        a_srebb = en["settled_reb_bnb"] * share
        a_preb = en["pending_reb_usd"] * share

        en["qty"] -= a_qty
        en["notional"] -= a_not
        en["rpnl"] -= a_rpnl
        en["fee_usd"] -= a_fee
        en["fee_credit"] -= a_credit
        en["bnb_qty"] -= a_bnb
        en["bnb_saved_usd"] -= a_sav
        en["settled_reb_usd"] -= a_sreb
        en["settled_reb_bnb"] -= a_srebb
        en["pending_reb_usd"] -= a_preb

        taken.append(
            {
                **en,
                "qty": a_qty,
                "notional": a_not,
                "rpnl": a_rpnl,
                "fee_usd": a_fee,
                "fee_credit": a_credit,
                "bnb_qty": a_bnb,
                "bnb_saved_usd": a_sav,
                "settled_reb_usd": a_sreb,
                "settled_reb_bnb": a_srebb,
                "pending_reb_usd": a_preb,
            }
        )
        en["bnb_counted"] = True
    return taken


def _build_binance_closed_records(
    *,
    binance_fills: Sequence[Mapping[str, Any]],
    binance_income: Sequence[Mapping[str, Any]],
    binance_orders: Sequence[Mapping[str, Any]],
    binance_cashflows: Sequence[Mapping[str, Any]],
    binance_bnb_prices: Mapping[str, Any] | None,
    binance_commission_rates: Mapping[str, Mapping[str, Any]] | None,
    journals: Mapping[str, Mapping[str, Any]],
    now_f: float,
    account_id: str = "binance",
    observed_leverages: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    px_by_day, dated_bnb = _build_bnb_price_lookup(binance_bnb_prices, binance_cashflows)
    obs_lev_by_key: dict[tuple[str, str], list[tuple[int, int, float]]] = defaultdict(list)
    for item in observed_leverages or ():
        if not isinstance(item, Mapping):
            continue
        o_sym = str(item.get("symbol") or "").strip().upper().replace("_", "")
        o_side = str(item.get("side") or "").strip().upper()
        o_lev = dec(item.get("leverage"))
        f_ms = int(float(item.get("first_seen_ms") or item.get("seen_ms") or 0))
        l_ms = int(float(item.get("last_seen_ms") or f_ms))
        if o_sym and o_side in ("LONG", "SHORT") and o_lev > 0 and f_ms > 0:
            obs_lev_by_key[(o_sym, o_side)].append((f_ms, max(f_ms, l_ms), float(o_lev)))

    def _match_observed_leverage(sym_u: str, side_u: str, open_ms: int, close_ms: int) -> float | None:
        cands = obs_lev_by_key.get((sym_u.replace("_", ""), side_u))
        if not cands or open_ms <= 0 or close_ms <= 0:
            return None
        tol_ms = 2000
        matched = [
            (l_ms, lev_v)
            for f_ms, l_ms, lev_v in cands
            if f_ms <= close_ms + tol_ms and l_ms >= open_ms - tol_ms
        ]
        if not matched:
            return None
        matched.sort(key=lambda pair: pair[0])
        return matched[-1][1]

    order_type_by_key: dict[tuple[str, str], str] = {}
    for o in binance_orders:
        sym_o = str(o.get("symbol") or "").upper()
        oid_o = str(o.get("orderId") or "").strip()
        if sym_o and oid_o:
            order_type_by_key[(sym_o, oid_o)] = str(o.get("origType") or o.get("type") or "")

    _resolve_bn_base_rate = _commission_resolver(binance_fills, binance_commission_rates)

    rebates_by_trade: dict[tuple[str, str], dict[str, Any]] = {}
    account_rebate_rates = defaultdict(Decimal)
    all_rebate_rows = []
    native_receipts = defaultdict(list)
    funding_by_sym: dict[str, list[tuple[int, float, Decimal]]] = defaultdict(list)

    for idx_inc, inc in enumerate(binance_income):
        inc_tp = str(inc.get("incomeType") or "").upper()
        sym_i = str(inc.get("symbol") or "").strip().upper()
        asset_i = str(inc.get("asset") or "").strip().upper()
        amt_i = dec(inc.get("income"))
        ts_i = norm_sec(inc.get("time"))
        val_usd = (amt_i * _bnb_usd_at(ts_i, px_by_day, dated_bnb)) if asset_i == "BNB" else amt_i

        if inc_tp == "COMMISSION_REBATE" and amt_i > 0:
            tid_i = str(inc.get("tradeId") or "").strip()
            if not asset_i or ts_i <= 0:
                continue
            if asset_i not in {"USD", "USDT", "USDC", "BNB"}:
                val_usd = Decimal("0")
            k_tr = (sym_i, tid_i)
            bnb_q = amt_i if asset_i == "BNB" else Decimal("0")
            if sym_i and tid_i:
                native_receipts[k_tr].append((inc.get("_recipient_account_id", account_id), asset_i, amt_i))
                slot = rebates_by_trade.setdefault(
                    k_tr,
                    {"rebate_usd": Decimal("0"), "rebate_bnb": Decimal("0"), "asset": asset_i, "time_sec": int(ts_i)},
                )
                if inc.get("_recipient_account_id", account_id) == account_id:
                    account_rebate_rates[k_tr] += val_usd
                slot["rebate_usd"] += val_usd
                slot["rebate_bnb"] += bnb_q
                if int(ts_i) > slot["time_sec"]:
                    slot["time_sec"] = int(ts_i)
            all_rebate_rows.append((k_tr, ts_i, val_usd, bnb_q, sym_i, asset_i, inc))
        elif inc_tp == "FUNDING_FEE" and amt_i != 0:
            funding_by_sym[sym_i].append((idx_inc, ts_i, val_usd))

    matched_reb_total_usd = Decimal("0")
    matched_fee_total_usd = Decimal("0")
    for f_pre in binance_fills:
        sym_p = str(f_pre.get("symbol") or "").strip().upper()
        tid_p = str(f_pre.get("id") or "").strip()
        if not sym_p or not tid_p or (sym_p, tid_p) not in account_rebate_rates:
            continue
        comm_p = abs(dec(f_pre.get("commission")))
        if comm_p <= 0:
            continue
        ca_p = str(f_pre.get("commissionAsset") or "USDT").strip().upper()
        if ca_p not in {"USD", "USDT", "USDC", "BNB"}:
            continue
        ts_p = norm_sec(f_pre.get("time"))
        fee_p_usd = (comm_p * _bnb_usd_at(ts_p, px_by_day, dated_bnb)) if ca_p == "BNB" else comm_p
        if fee_p_usd > 0:
            matched_fee_total_usd += fee_p_usd
            matched_reb_total_usd += account_rebate_rates[(sym_p, tid_p)]

    bn_live_rebate_rate = (
        min(Decimal("0.95"), matched_reb_total_usd / matched_fee_total_usd)
        if matched_fee_total_usd > 0
        else Decimal("0")
    )

    claimed_rebate_keys: set[tuple[str, str]] = set()
    claimed_funding_ids: set[int] = set()

    fills_by_bucket: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for f in binance_fills:
        sym_f = str(f.get("symbol") or "").strip().upper()
        pside_f = str(f.get("positionSide") or "BOTH").strip().upper()
        if sym_f:
            fills_by_bucket[(sym_f, pside_f)].append(f)

    def _enrich_fill(raw_f: Mapping[str, Any], sym_u: str, share: Decimal = Decimal("1")) -> dict[str, Any]:
        ts_ms = norm_ms(raw_f.get("time"))
        ts_f = norm_sec(raw_f.get("time"))
        qty_f = abs(dec(raw_f.get("qty"))) * share
        px_f = dec(raw_f.get("price"))
        notional_f = (abs(dec(raw_f.get("quoteQty"))) or (abs(dec(raw_f.get("qty"))) * px_f)) * share
        rpnl_f = dec(raw_f.get("realizedPnl")) * share
        signed_commission = dec(raw_f.get("commission")) * share
        comm_raw = max(Decimal("0"), signed_commission)
        comm_asset = str(raw_f.get("commissionAsset") or "USDT").strip().upper()
        is_maker = bool(raw_f.get("maker"))
        role_str = "maker" if is_maker else "taker"
        oid_s = str(raw_f.get("orderId") or "").strip()
        tid_s = str(raw_f.get("id") or "").strip()

        if comm_asset == "BNB" and comm_raw > 0:
            bnb_px = _bnb_usd_at(ts_f, px_by_day, dated_bnb)
            fee_usd = comm_raw * bnb_px
            live_base_rate = _resolve_bn_base_rate(sym_u, role_str)
            if live_base_rate is not None and live_base_rate > 0 and notional_f > 0:
                base_fee_usd = notional_f * live_base_rate
                bnb_saved = max(Decimal("0"), base_fee_usd - fee_usd)
            else:
                bnb_saved = fee_usd / BN_FALLBACK_BNB_DISCOUNT_FACTOR * (
                    Decimal("1") - BN_FALLBACK_BNB_DISCOUNT_FACTOR
                )
            bnb_qty = comm_raw
        else:
            fee_usd = comm_raw
            bnb_saved = Decimal("0")
            bnb_qty = Decimal("0")

        currency_priced = comm_asset in {"USD", "USDT", "USDC", "BNB"} or signed_commission == 0
        if not currency_priced:
            fee_usd = Decimal(0)
        native_credit = max(Decimal("0"), -signed_commission) if currency_priced else Decimal(0)
        fee_credit = native_credit * _bnb_usd_at(ts_f, px_by_day, dated_bnb) if comm_asset == "BNB" else native_credit
        s_reb_usd = fee_credit
        s_reb_bnb = Decimal("0")
        p_reb_usd = Decimal("0")
        reb_sec = 0
        k_reb = (sym_u, tid_s)
        if tid_s and k_reb in rebates_by_trade:
            rb_obj = rebates_by_trade[k_reb]
            claimed_rebate_keys.add(k_reb)
            s_reb_usd += rb_obj["rebate_usd"] * share
            s_reb_bnb = rb_obj["rebate_bnb"] * share
            reb_sec = int(rb_obj["time_sec"])
        elif fee_usd > 0 and bn_live_rebate_rate > 0 and (now_f - ts_f) <= BN_PENDING_REBATE_WINDOW_SEC:
            p_reb_usd = fee_usd * bn_live_rebate_rate

        return {
            "ts_ms": ts_ms,
            "ts_sec": ts_f,
            "qty": qty_f,
            "px": px_f,
            "notional": notional_f,
            "rpnl": rpnl_f,
            "has_rpnl": raw_f.get("realizedPnl") not in (None, ""),
            "execution_id": int(raw_f.get("id") or 0),
            "receipt_key": (sym_u, tid_s),
            "fill_qty": abs(dec(raw_f.get("qty"))),
            "native_fee_credit": max(Decimal(0), -dec(raw_f.get("commission"))),
            "currency_priced": currency_priced,
            "event_fee_known": raw_f.get("commission") not in (None, "") and (
                signed_commission == 0 or comm_asset in {"USD", "USDT", "USDC"} or (
                    comm_asset == "BNB" and fmt_bj(ts_f, "%Y-%m-%d") in px_by_day
                )
            ),
            "fee_usd": fee_usd,
            "fee_credit": fee_credit,
            "fee_asset": comm_asset,
            "bnb_qty": bnb_qty,
            "bnb_saved_usd": bnb_saved,
            "settled_reb_usd": s_reb_usd,
            "settled_reb_bnb": s_reb_bnb,
            "pending_reb_usd": p_reb_usd,
            "reb_sec": reb_sec,
            "has_native_role": raw_f.get("maker") is not None,
            "role": role_str,
            "order_id": oid_s,
            "order_type": order_type_by_key.get((sym_u, oid_s), ""),
            "bnb_counted": False,
        }

    records: list[dict[str, Any]] = []
    used_record_keys: set[str] = set()
    total_bnb_burned_qty = Decimal("0")
    total_bnb_rebate_qty = Decimal("0")
    total_bnb_saved_usd = Decimal("0")

    def _emit_close_order(
        sym_u: str,
        side_str: str,
        entry_items: list[dict[str, Any]],
        exit_items: list[dict[str, Any]],
        *,
        position_events: list[dict[str, Any]],
        is_partial_close: bool = False,
    ) -> None:
        nonlocal total_bnb_burned_qty, total_bnb_rebate_qty, total_bnb_saved_usd
        if not exit_items:
            return
        contract = normalize_contract_symbol(sym_u)
        t_open = min((float(x["ts_sec"]) for x in (entry_items or exit_items)), default=0.0)
        t_close = max((float(x["ts_sec"]) for x in exit_items), default=t_open)
        t_open_ms = min((int(x["ts_ms"]) for x in (entry_items or exit_items)), default=0)
        t_close_ms = max((int(x["ts_ms"]) for x in exit_items), default=t_open_ms)

        funding_receipts = []
        fund_usd = Decimal("0")
        for f_id, f_ts, f_val in funding_by_sym.get(sym_u, []):
            if f_id in claimed_funding_ids:
                continue
            if (t_open - 5.0) <= f_ts <= (t_close + 5.0):
                claimed_funding_ids.add(f_id)
                fund_usd += f_val
                funding_receipts.append((norm_ms(f_ts), f_val))

        en_leg = _build_bn_leg(entry_items, is_exit=False)
        ex_leg = _build_bn_leg(exit_items, is_exit=True)
        bn_exit_batches: list[dict[str, Any]] = []
        bn_by_oid: dict[str, list[dict[str, Any]]] = {}
        for idx_x, x_it in enumerate(exit_items):
            oid_k = str(x_it.get("order_id") or "").strip() or f"fill_{x_it['ts_ms']}_{idx_x}"
            bn_by_oid.setdefault(oid_k, []).append(x_it)
        if len(bn_by_oid) > 1:
            ordered_bn_grps = sorted(
                bn_by_oid.values(),
                key=lambda g_it: max(int(y["ts_ms"]) for y in g_it),
            )
            for b_i, g_items in enumerate(ordered_bn_grps):
                b_leg_bn = _build_bn_leg(g_items, is_exit=True)
                b_q_bn = sum((y["qty"] for y in g_items), Decimal("0"))
                b_gpnl_bn = sum((y["rpnl"] for y in g_items), Decimal("0"))
                bn_exit_batches.append(
                    {
                        **b_leg_bn,
                        "batch_index": b_i + 1,
                        "order_id": str(g_items[0].get("order_id") or ""),
                        "qty": f2(b_q_bn, 6),
                        "gross_pnl_usd": f2(b_gpnl_bn, 4),
                    }
                )

        all_it = entry_items + exit_items
        amounts = defaultdict(Decimal)
        fee_credits = defaultdict(Decimal)
        for item in all_it:
            fraction = item["qty"] / item["fill_qty"]
            for recipient, currency, amount in native_receipts.get(item["receipt_key"], ()):
                amounts[recipient, currency] += amount * fraction
            if item["native_fee_credit"]:
                fee_credits[item["fee_asset"]] += item["native_fee_credit"] * fraction
        evidence = [
            {"recipient_account_id": recipient, "source_basis": "receipt", "currency": currency, "amount": format(amount, "f")}
            for (recipient, currency), amount in amounts.items()
        ]
        evidence.extend({"recipient_account_id": account_id, "source_basis": "receipt", "currency": currency,
                         "amount": format(amount, "f"), "fill_fee": True}
                        for currency, amount in fee_credits.items())
        estimate = sum((i["pending_reb_usd"] for i in all_it), Decimal(0))
        if estimate:
            evidence.append({"source_basis": "unknown", "currency": "USD", "amount": format(estimate, "f")})
        for it in all_it:
            if it["bnb_qty"] > 0:
                total_bnb_burned_qty += it["bnb_qty"]
                total_bnb_saved_usd += it["bnb_saved_usd"]
            total_bnb_rebate_qty += it["settled_reb_bnb"]

        gross_pnl = sum((it["rpnl"] for it in all_it), Decimal("0"))
        tot_fee = sum((it["fee_usd"] for it in all_it), Decimal("0"))
        s_reb = sum((it["settled_reb_usd"] for it in all_it), Decimal("0"))
        p_reb = sum((it["pending_reb_usd"] for it in all_it), Decimal("0"))
        bnb_saved_rec = sum((it["bnb_saved_usd"] for it in all_it), Decimal("0"))
        bnb_qty_rec = sum((it["bnb_qty"] for it in all_it), Decimal("0"))
        eff_reb = s_reb + p_reb
        book_pnl = gross_pnl + fund_usd - tot_fee
        real_net = book_pnl + s_reb
        exp_net = book_pnl + eff_reb
        net_known = en_leg["fee_known"] and ex_leg["fee_known"]
        if not net_known:
            book_pnl = real_net = exp_net = Decimal(0)
        qty_closed = sum((it["qty"] for it in exit_items), Decimal("0"))
        hold_s = max(0, int(t_close - t_open))

        if p_reb > 0 and s_reb > 0:
            r_state = "PARTIAL_PENDING"
        elif p_reb > 0:
            r_state = "PENDING"
        else:
            r_state = "SETTLED"

        assets_rec = {it["fee_asset"] for it in all_it if it["fee_usd"] > 0}
        rec_fee_asset = "BNB" if assets_rec == {"BNB"} else ("MIXED" if "BNB" in assets_rec else "USDT")

        base_rk = f"bn_fut_{contract}_{int(t_open)}_{int(t_close)}_{side_str.lower()}"
        close_oid = str(exit_items[-1].get("order_id") or "").strip()
        record_key = base_rk if base_rk not in used_record_keys else f"{base_rk}_{close_oid or len(records)}"
        used_record_keys.add(record_key)

        legacy_bn_keys: list[str] = [base_rk]
        for ex_it in exit_items:
            ex_t_i = int(float(ex_it["ts_sec"]))
            ex_oid_i = str(ex_it.get("order_id") or "").strip()
            rk_i = f"bn_fut_{contract}_{int(t_open)}_{ex_t_i}_{side_str.lower()}"
            legacy_bn_keys.append(rk_i)
            if ex_oid_i:
                legacy_bn_keys.append(f"{rk_i}_{ex_oid_i}")
        j_entry = merge_legacy_journal_entries(journals, record_key, legacy_bn_keys)
        obs_lev = _match_observed_leverage(sym_u, side_str.upper(), t_open_ms, t_close_ms)
        bn_roi_fields = (
            trade_roi_fields(
                book_pnl=book_pnl if net_known else None,
                entry_notional=dec(en_leg.get("notional_usd")),
                leverage=obs_lev,
                net_pnl=exp_net if net_known else None,
                basis_override="observed_live_leverage",
            )
            if obs_lev is not None
            else {}
        )
        records.append(
            {
                "record_key": record_key,
                "rebate_attributions": evidence,
                "exchange": "BINANCE",
                "exchange_zh": "币安",
                "contract": contract,
                "side": side_str.upper(),
                "is_partial_close": is_partial_close,
                **bn_roi_fields,
                "qty_base": f2(qty_closed, 6),
                "open_time_sec": int(t_open),
                "close_time_sec": int(t_close),
                "open_time_ms": t_open_ms,
                "close_time_ms": t_close_ms,
                "open_datetime_bj": fmt_bj(t_open, "%Y-%m-%d %H:%M:%S"),
                "close_datetime_bj": fmt_bj(t_close, "%Y-%m-%d %H:%M:%S"),
                "close_date_bj": fmt_bj(t_close, "%Y-%m-%d"),
                "holding_seconds": hold_s,
                "holding_zh": format_duration_zh(hold_s),
                "entry_leg": en_leg,
                "exit_leg": ex_leg,
                "exit_batches": bn_exit_batches,
                "position_events": position_events,
                "funding_by_day": dated_cash(funding_receipts),
                "rebates_by_day": dated_cash([(norm_ms(x["reb_sec"]), x["settled_reb_usd"] - x["fee_credit"]) for x in all_it]),
                "gross_pnl_usd": f2(gross_pnl, 4),
                "funding_pnl_usd": f2(fund_usd, 4),
                "total_fee_usd": float(tot_fee),
                "total_fee_known": net_known,
                "net_pnl_known": net_known,
                "fee_asset": rec_fee_asset,
                "bnb_fee_qty": float(bnb_qty_rec),
                "bnb_discount_saved_usd": float(bnb_saved_rec),
                "settled_rebate_usd": float(s_reb),
                "pending_rebate_usd": float(p_reb),
                "net_fee_usd": float(tot_fee - eff_reb),
                "effective_rebate_pct": f2((eff_reb / tot_fee * Decimal("100")), 2) if tot_fee > 0 else 0.0,
                "rebate_state": r_state,
                "gate_book_pnl_usd": f2(book_pnl, 4),
                "realized_net_pnl_usd": f2(real_net, 4),
                "expected_net_pnl_usd": f2(exp_net, 4),
                "_raw_realized_net": real_net,
                "_raw_book_pnl": book_pnl,
                "_raw_settled_rebate": s_reb,
                "tags": list(j_entry.get("tags") or []),
                "note": str(j_entry.get("note") or ""),
            }
        )

    for (sym_u, pside), raw_list in sorted(fills_by_bucket.items()):
        sorted_fills = sorted(
            raw_list,
            key=lambda x: (int(float(x.get("time") or 0)), int(float(x.get("id") or 0))),
        )
        cur_entries: list[dict[str, Any]] = []
        pending_exit_group: list[dict[str, Any]] = []
        pos_q = Decimal("0")
        cur_side = pside if pside in ("LONG", "SHORT") else "LONG"

        def _flush_exit_group(side_emit: str) -> None:
            nonlocal pos_q, pending_exit_group
            if not pending_exit_group:
                return
            ordered = [(f, True) for f in cur_entries] + [(f, False) for f in pending_exit_group]
            ordered.sort(key=lambda item: (item[0]["ts_ms"], item[0]["execution_id"]))
            evidence = [
                event_fill(f["ts_ms"], f["qty"], f["px"], is_entry, (f["fee_usd"] - f["fee_credit"]) if f["event_fee_known"] else None,
                           f["order_id"], gross=f["rpnl"] if not is_entry and f["has_rpnl"] else None,
                           role=f["role"] if f["has_native_role"] else "")
                for f, is_entry in ordered
            ]
            for (fill, _), item in zip(ordered, evidence):
                if fill["event_fee_known"]:
                    rebate = fill["settled_reb_usd"] + fill["pending_reb_usd"]
                    item["rebate_status"] = "PENDING" if fill["pending_reb_usd"] > 0 else "SETTLED"
                    item["rebate_usd"] = rebate
                    item["net_fee_usd"] = fill["fee_usd"] - rebate
                    if fill["notional"] > 0:
                        item["fee_bps"] = fill["fee_usd"] * 10000 / fill["notional"]
            events = build_position_events(evidence, side=side_emit)
            for (fill, is_entry), event in zip(ordered, events):
                if not is_entry and not fill["has_rpnl"] and event["gross_pnl_usd"] is not None:
                    fill["rpnl"] = dec(event["gross_pnl_usd"])
            ex_q = sum((x["qty"] for x in pending_exit_group), Decimal("0"))
            distinct_oids = {
                str(x.get("order_id") or "").strip()
                for x in pending_exit_group
                if str(x.get("order_id") or "").strip()
            }
            if pos_q <= Decimal("1e-9") or ex_q >= pos_q - Decimal("1e-9"):
                alloc_en = _slice_entries(cur_entries, Decimal("1"))
                pos_q = Decimal("0")
                _emit_close_order(
                    sym_u,
                    side_emit,
                    alloc_en,
                    pending_exit_group,
                    position_events=events, is_partial_close=len(distinct_oids) > 1,
                )
            else:
                share = ex_q / pos_q
                alloc_en = _slice_entries(cur_entries, share)
                pos_q = max(Decimal("0"), pos_q - ex_q)
                _emit_close_order(sym_u, side_emit, alloc_en, pending_exit_group, position_events=events, is_partial_close=True)
            pending_exit_group = []

        for rf in sorted_fills:
            f_side = str(rf.get("side") or "BUY").strip().upper()
            q_abs = abs(dec(rf.get("qty")))
            if q_abs <= 0:
                continue

            if pside in ("LONG", "SHORT"):
                is_entry = (pside == "LONG" and f_side == "BUY") or (pside == "SHORT" and f_side == "SELL")
                if is_entry:
                    rem_open = pos_q - sum((x["qty"] for x in pending_exit_group), Decimal("0"))
                    if pending_exit_group and rem_open <= Decimal("1e-9"):
                        _flush_exit_group(pside)
                    cur_entries.append(_enrich_fill(rf, sym_u))
                    pos_q += q_abs
                else:
                    pending_exit_group.append(_enrich_fill(rf, sym_u))
                    if sum((x["qty"] for x in pending_exit_group), Decimal("0")) >= pos_q - Decimal("1e-9"):
                        _flush_exit_group(pside)
            else:
                if pos_q <= Decimal("1e-9") and not pending_exit_group:
                    cur_side = "LONG" if f_side == "BUY" else "SHORT"
                    cur_entries.append(_enrich_fill(rf, sym_u))
                    pos_q = q_abs
                elif (cur_side == "LONG" and f_side == "BUY") or (cur_side == "SHORT" and f_side == "SELL"):
                    rem_open = pos_q - sum((x["qty"] for x in pending_exit_group), Decimal("0"))
                    if pending_exit_group and rem_open <= Decimal("1e-9"):
                        _flush_exit_group(cur_side)
                    cur_entries.append(_enrich_fill(rf, sym_u))
                    pos_q += q_abs
                else:
                    rem_after_prev = pos_q - sum((x["qty"] for x in pending_exit_group), Decimal("0"))
                    if q_abs <= rem_after_prev + Decimal("1e-9"):
                        pending_exit_group.append(_enrich_fill(rf, sym_u))
                        if sum((x["qty"] for x in pending_exit_group), Decimal("0")) >= pos_q - Decimal("1e-9"):
                            _flush_exit_group(cur_side)
                    else:
                        close_share = max(Decimal("0"), rem_after_prev / q_abs)
                        open_share = Decimal("1") - close_share
                        if close_share > 0:
                            closing = _enrich_fill(rf, sym_u, share=close_share)
                            closing["rpnl"] = dec(rf.get("realizedPnl"))
                            pending_exit_group.append(closing)
                        _flush_exit_group(cur_side)
                        cur_side = "SHORT" if cur_side == "LONG" else "LONG"
                        opening = _enrich_fill(rf, sym_u, share=open_share)
                        opening["rpnl"] = Decimal("0")
                        cur_entries = [opening]
                        pos_q = q_abs * open_share

        if pending_exit_group:
            _flush_exit_group(cur_side)

    unmatched_reb_usd = Decimal("0")
    unmatched_reb_by_sym: dict[str, Decimal] = defaultdict(Decimal)
    daily_extra_pnl: dict[str, Decimal] = defaultdict(Decimal)
    daily_unmatched_funding: dict[str, Decimal] = defaultdict(Decimal)
    earliest_bn_sec = 0.0

    unassigned = []
    for k_tr, ts_r, r_usd, r_bnb, sym_r, asset_r, income_row in all_rebate_rows:
        if ts_r > 0 and (earliest_bn_sec == 0.0 or ts_r < earliest_bn_sec):
            earliest_bn_sec = ts_r
        if k_tr[1] and k_tr in claimed_rebate_keys:
            continue
        if not income_row.get("_linked_elsewhere"):
            unassigned.append({"recipient_account_id": account_id, "source_basis": "unknown", "currency": asset_r,
                               "amount": str(income_row["income"]), "time_ms": norm_ms(income_row["time"]),
                               "symbol": sym_r, "source_type": "COMMISSION_REBATE",
                               "source_id": str(income_row.get("tranId") or ""),
                               "trade_id": str(income_row.get("_original_trade_id") or income_row.get("tradeId") or "")})
        unmatched_reb_usd += r_usd
        total_bnb_rebate_qty += r_bnb
        if sym_r:
            unmatched_reb_by_sym[sym_r] += r_usd
        if ts_r > 0:
            daily_extra_pnl[fmt_bj(ts_r, "%Y-%m-%d")] += r_usd

    unmatched_fund_usd = Decimal("0")
    for sym_f, flist in funding_by_sym.items():
        for f_id, f_ts, f_val in flist:
            if f_ts > 0 and (earliest_bn_sec == 0.0 or f_ts < earliest_bn_sec):
                earliest_bn_sec = f_ts
            if f_id not in claimed_funding_ids:
                unmatched_fund_usd += f_val
                if f_ts > 0:
                    d_f = fmt_bj(f_ts, "%Y-%m-%d")
                    daily_extra_pnl[d_f] += f_val
                    daily_unmatched_funding[d_f] += f_val

    for rec in records:
        if rec["open_time_sec"] > 0 and (earliest_bn_sec == 0.0 or rec["open_time_sec"] < earliest_bn_sec):
            earliest_bn_sec = float(rec["open_time_sec"])

    bn_meta = {
        "unassigned_rebate_receipts": unassigned,
        "unmatched_rebate_usd": unmatched_reb_usd,
        "unmatched_rebate_by_sym": dict(unmatched_reb_by_sym),
        "unmatched_funding_usd": unmatched_fund_usd,
        "daily_extra_pnl": dict(daily_extra_pnl),
        "daily_unmatched_funding": dict(daily_unmatched_funding),
        "bnb_burned_qty": total_bnb_burned_qty,
        "bnb_discount_saved_usd": total_bnb_saved_usd,
        "live_rebate_rate": bn_live_rebate_rate,
        "earliest_day_bj": fmt_bj(earliest_bn_sec, "%Y-%m-%d") if earliest_bn_sec > 0 else "",
        "px_by_day": px_by_day,
        "dated_bnb": dated_bnb,
    }
    return records, bn_meta
