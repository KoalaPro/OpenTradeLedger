from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterator
from decimal import Decimal
from operator import itemgetter
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.bitget.fees import (
    BG_PENDING_REBATE_WINDOW_SEC,
    _finalize_bg_leg,
    allocate_rebates,
)
from opentradeledger.adapters.bitget.rebate_receipts import bitget_rebate_receipts
from opentradeledger.adapters.transfer_valuation import transfer_usd
from opentradeledger.core.open_reductions import carry_open_reduction_notes, open_reduction_record
from opentradeledger.core.position_batch_pnl import position_fill_accounting, reported_amount
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    format_duration_zh,
    index_observed_leverages,
    match_observed_leverage,
    merge_legacy_journal_entries,
    norm_ms,
    norm_sec,
    normalize_contract_symbol,
    trade_roi_fields,
)


def _v3_withdrawal_quantity(row: Mapping[str, Any], coin: str, amount: Decimal) -> Decimal:
    """Return what leaves the ledger as principal after the network charge."""
    if row.get("size") in (None, ""):
        return abs(amount)
    size = abs(dec(row["size"]))
    # A Lightning invoice specifies the recipient's amount; its fee is separate.
    chain = str(row.get("chain") or "").lower()
    if coin == "BTC" and ("lightning" in chain or chain == "ln"):
        return size
    fee_coin = str(row.get("feeCoin") or row.get("feeCurrency") or coin).strip().upper()
    fee = abs(dec(row.get("fee")))
    return size - fee if fee_coin == coin and fee <= size else size


def _bill_type(row: Mapping[str, Any]) -> str:
    return str(row.get("businessType") or row.get("spotTaxType") or row.get("futureTaxType")
               or row.get("type") or row.get("billType") or "").strip().lower()


def _bill_timestamp(row: Mapping[str, Any]) -> Any:
    return row.get("ts") or row.get("createdTime") or row.get("cTime") or row.get("ctime") or row.get("updatedTime")


def _has_native_transfers(bills: Sequence[Mapping[str, Any]]) -> bool:
    return any(row.get("_source") in ("v3_deposit", "v3_withdraw") for row in bills)


def bitget_principal_flows(bills: Sequence[Mapping[str, Any]], peer_uids: frozenset | set = frozenset()) -> Iterator[tuple[str, Decimal, Any]]:
    has_native = _has_native_transfers(bills)
    seen = set()
    for row in bills:
        source = row.get("_source")
        coin = str(row.get("coin") or row.get("currency") or "USDT").strip().upper()
        amount = dec(row.get("amount") or row.get("size") or row.get("change"))
        when = _bill_timestamp(row)
        if not amount:
            continue
        if row.get("dest") == "internal_transfer":
            peer_field = "fromAddress" if source == "v3_deposit" else "toAddress" if source == "v3_withdraw" else None
            if peer_field and str(row.get(peer_field) or "") in peer_uids:
                continue
        status = str(row.get("status") or "success").strip().lower()
        if has_native:
            if status not in ("success", "completed", "done"):
                continue
            if source == "v3_deposit":
                yield coin, abs(amount), when
            elif source == "v3_withdraw":
                yield coin, -_v3_withdrawal_quantity(row, coin, amount), when
            continue
        if status in ("fail", "failed", "pending", "canceled", "cancelled"):
            continue
        kind = _bill_type(row)
        if any(k in kind for k in ("rebate", "commission_return", "invite", "cashback")):
            continue
        if amount > 0 and any(k in kind for k in ("deposit", "p2p_in", "fiat_buy", "c2c_buy")):
            quantity = amount
        elif ("freeze" not in kind and any(k in kind for k in ("withdraw", "p2p_out", "fiat_sell", "c2c_sell"))
              and (amount < 0 or str(row.get("groupType") or "").lower() != "withdraw")):
            quantity = -abs(amount)
        else:
            continue
        # Classic financial and tax records can report the same transfer.
        key = coin, int(norm_sec(when) // 120), quantity
        if key not in seen:
            seen.add(key)
            yield coin, quantity, when


def _build_bitget_closed_records(
    *,
    bitget_positions_history: Sequence[Mapping[str, Any]],
    open_positions: Sequence[Mapping[str, Any]] = (),
    bitget_fills: Sequence[Mapping[str, Any]],
    bitget_orders: Sequence[Mapping[str, Any]],
    bitget_bills: Sequence[Mapping[str, Any]],
    peer_uids: frozenset | set = frozenset(),
    bitget_fee_rates: Mapping[str, Mapping[str, Any]] | None,
    transfer_prices: Mapping[str, Any],
    spot_tickers: Mapping[str, Any],
    journals: Mapping[str, Mapping[str, Any]],
    now_f: float,
    observed_leverages: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    obs_lev_idx = index_observed_leverages(observed_leverages)
    bgb_px = dec(spot_tickers.get("BGB"), "0")
    sym_rates: dict[str, dict[str, Decimal]] = {}
    if isinstance(bitget_fee_rates, Mapping):
        for s_k, r_v in bitget_fee_rates.items():
            if isinstance(r_v, Mapping):
                sym_rates[str(s_k).strip().upper()] = {
                    "maker": abs(dec(r_v.get("makerFeeRate"))),
                    "taker": abs(dec(r_v.get("takerFeeRate"))),
                }

    order_by_id: dict[str, Mapping[str, Any]] = {
        str(bo.get("orderId")).strip(): bo for bo in bitget_orders if bo.get("orderId")
    }

    def _bg_coin_usd(coin: str, amt: Decimal) -> Decimal:
        cu = (coin or "USDT").strip().upper()
        if cu in ("USDT", "USDC", "FDUSD", "USD1", "USD"):
            return amt
        if cu == "BGB" and bgb_px > 0:
            return amt * bgb_px
        px = dec(spot_tickers.get(cu))
        return amt * px if px > 0 else Decimal("0")

    has_ext_flow = False
    net_principal = Decimal(0)
    unpriced_assets = set()
    for coin, quantity, when in bitget_principal_flows(bitget_bills, peer_uids):
        has_ext_flow = True
        value = transfer_usd(coin, quantity, when, transfer_prices)
        if value is None:
            unpriced_assets.add(coin)
        else:
            net_principal += value

    rebate_by_time: dict[float, Decimal] = defaultdict(Decimal)
    legacy_fingerprints = set()
    for bill in bitget_rebate_receipts(bitget_bills):
        ts = norm_sec(bill["ts"])
        value = _bg_coin_usd(bill["coin"], dec(bill["amount"]))
        if value > 0:
            # Each native ID is a distinct payment, including equal postings in the same second.
            rebate_by_time[ts] += value
            legacy_fingerprints.add((int(ts // 60), f"{value:.4f}"))

    for bl in bitget_bills:
        b_tp = _bill_type(bl)
        if bl.get("_source") in {"v2_spot_tax", "v3_funding_fin"} and b_tp.replace(" ", "_") == "rebate_rewards":
            continue  # Both versions have already passed through the native ID check.
        if not any(k in b_tp for k in ("rebate", "commission_return", "invite", "cashback")):
            continue
        coin = str(bl.get("coin") or bl.get("currency") or "USDT").upper()
        amount = dec(bl.get("amount") or bl.get("size") or bl.get("change"))
        ts = norm_sec(_bill_timestamp(bl))
        value = _bg_coin_usd(coin, amount)
        fingerprint = (int(ts // 60), f"{value:.4f}")
        if ts > 0 and value > 0 and fingerprint not in legacy_fingerprints:
            rebate_by_time[ts] += value
            legacy_fingerprints.add(fingerprint)

    rebate_events = sorted(rebate_by_time.items())
    latest_rebate_sec = max(rebate_by_time, default=0)
    total_rebate_pool_usd = sum((v for _, v in rebate_events), Decimal("0"))

    fills_by_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fl in bitget_fills:
        sym_f = str(fl.get("symbol") or "").strip().upper()
        if not sym_f:
            continue
        ts_ms = norm_ms(fl.get("createdTime") or fl.get("updatedTime") or fl.get("cTime") or fl.get("ctime") or fl.get("execTime"))
        ts_s = norm_sec(ts_ms)
        q_f = abs(dec(fl.get("execQty") or fl.get("baseVolume") or fl.get("size")))
        px_f = dec(fl.get("execPrice") or fl.get("price"))
        not_f = abs(dec(fl.get("execValue") or fl.get("quoteVolume"))) or (q_f * px_f)
        role_f = str(fl.get("tradeScope") or fl.get("execScope") or fl.get("role") or "").lower()
        is_m = "maker" in role_f
        oid_f = str(fl.get("orderId") or "").strip()
        trade_side = str(fl.get("tradeSide") or fl.get("side") or "").lower()
        pos_side_f = str(fl.get("posSide") or order_by_id.get(oid_f, {}).get("posSide") or "").strip().lower()
        if not pos_side_f and trade_side.endswith(("_long", "_short")):
            pos_side_f = trade_side.rsplit("_", 1)[-1]
        exec_pnl_f = reported_amount(fl.get("execPnl"))
        if exec_pnl_f is None:
            exec_pnl_f = reported_amount(fl.get("profit"))

        fee_detail = fl.get("feeDetail")
        fee_coin = "USDT"
        fee_raw = Decimal("0")
        bgb_saved = Decimal("0")
        bgb_qty = Decimal("0")
        if isinstance(fee_detail, list) and fee_detail:
            details = fee_detail
        elif isinstance(fee_detail, Mapping):
            details = [fee_detail]
        else:
            details = [fl]
        fee_known = True
        for detail in details:
            if not isinstance(detail, Mapping):
                fee_known = False
                continue
            fee_coin = str(detail.get("feeCoin") or "USDT").upper()
            raw_total = reported_amount(detail.get("totalFee"))
            if raw_total is not None:
                # Classic accounts report totalFee as a signed balance change.
                charge = -raw_total
            else:
                charge = reported_amount(detail.get("fee"))
                if charge is None:
                    charge = reported_amount(detail.get("execFee"))
                # UTA trade/fills reports a signed charge (positive = paid).
            if charge is None or (charge and not _bg_coin_usd(fee_coin, Decimal(1))):
                fee_known = False
                continue
            fee_raw += _bg_coin_usd(fee_coin, charge)
            if fee_coin == "BGB":
                bgb_qty += max(Decimal(0), charge)
            bgb_saved += abs(dec(detail.get("deductionFee")))

        if fee_coin == "BGB" and fee_raw > 0 and bgb_saved == 0:
            r_cfg = sym_rates.get(sym_f, {})
            live_r = r_cfg.get("maker" if is_m else "taker", Decimal("0"))
            if live_r > 0 and not_f > 0:
                bgb_saved = max(Decimal("0"), not_f * live_r - fee_raw)

        fills_by_sym[sym_f].append(
            {
                "id": str(fl.get("execId") or fl.get("tradeId") or ""),
                "order_id": oid_f,
                "pos_side": pos_side_f,
                "position_id": str(fl.get("positionId") or order_by_id.get(oid_f, {}).get("positionId") or ""),
                "side": str(fl.get("side") or "").lower(),
                "fee_known": fee_known,
                "ts_ms": ts_ms,
                "ts_sec": ts_s,
                "qty": q_f,
                "px": px_f,
                "notional": not_f,
                "exec_pnl": exec_pnl_f,
                "fee_usd": fee_raw,
                "fee_asset": fee_coin,
                "bgb_qty": bgb_qty,
                "bgb_saved": bgb_saved,
                "role": "maker" if is_m else "taker", "event_role": role_f,
                "trade_side": trade_side,
            }
        )

    fill_time = itemgetter("ts_ms")
    linked_tolerance_ms = 3000
    for s_list in fills_by_sym.values():
        s_list.sort(key=lambda x: (x["ts_ms"], dec(x["id"]), x["id"]))

    claimed_fill_ids: set[str] = set()
    drafts: list[dict[str, Any]] = []
    total_bgb_saved = Decimal("0")
    total_bgb_qty = Decimal("0")

    sorted_pos = sorted(
        bitget_positions_history,
        key=lambda p: norm_ms(
            p.get("updatedTime") or p.get("uTime") or p.get("utime") or p.get("createdTime") or p.get("cTime") or p.get("ctime")
        ),
    )
    for idx_p, pos in enumerate(sorted_pos):
        raw_sym = str(pos.get("symbol") or "").strip().upper()
        contract = normalize_contract_symbol(raw_sym)
        hold_side = str(pos.get("posSide") or pos.get("holdSide") or "long").lower()
        side_str = "SHORT" if "short" in hold_side else "LONG"
        t_open_ms = norm_ms(pos.get("createdTime") or pos.get("cTime") or pos.get("ctime"))
        t_close_ms = norm_ms(pos.get("updatedTime") or pos.get("uTime") or pos.get("utime") or t_open_ms)
        t_open = norm_sec(t_open_ms)
        t_close = norm_sec(t_close_ms)

        qty_closed = abs(dec(pos.get("closeTotalPos") or pos.get("openTotalPos") or pos.get("size")))
        open_px = dec(pos.get("openPriceAvg") or pos.get("openAvgPrice"))
        close_px = dec(pos.get("closePriceAvg") or pos.get("closeAvgPrice"))
        pnl_gross = dec(pos.get("cumRealisedPnl") or pos.get("pnl"))
        net_profit = dec(pos.get("netProfit"))
        open_fee = abs(dec(pos.get("openFeeTotal") or pos.get("openFee")))
        close_fee = abs(dec(pos.get("closeFeeTotal") or pos.get("closeFee")))
        fund_pnl = dec(pos.get("totalFunding"))
        pid_str = str(pos.get("positionId") or f"{int(t_close)}_{idx_p}")

        en_fills: list[dict[str, Any]] = []
        ex_fills: list[dict[str, Any]] = []
        # Bound the scan only. The original per-fill identity and time checks
        # below still decide whether the linked-order tolerance applies.
        candidates = fills_by_sym.get(raw_sym, [])
        left = bisect_left(candidates, t_open_ms - linked_tolerance_ms, key=fill_time)
        right = bisect_right(candidates, t_close_ms + linked_tolerance_ms, key=fill_time)
        for f_cand in candidates[left:right]:
            if pos.get("positionId") and f_cand["position_id"] and f_cand["position_id"] != str(pos["positionId"]):
                continue
            if f_cand["id"] and f_cand["id"] in claimed_fill_ids:
                continue
            if f_cand["pos_side"] and f_cand["pos_side"] not in ("net", "both") and f_cand["pos_side"] != hold_side:
                continue
            matched_pid = bool(pos.get("positionId") and f_cand["position_id"])
            # The explicit position link also supports a slight history/reporting timestamp skew.
            tolerance_ms = linked_tolerance_ms if matched_pid else 0
            if not (t_open_ms - tolerance_ms <= f_cand["ts_ms"] <= t_close_ms + tolerance_ms):
                continue
            trade_side = f_cand["trade_side"]
            if "open" in trade_side or "close" in trade_side:
                is_exit = "close" in trade_side
                if f_cand["side"] in {"buy", "sell"}:
                    buy_expected = (side_str == "LONG") != is_exit
                    if (f_cand["side"] == "buy") != buy_expected:
                        continue
            elif f_cand["side"] in {"buy", "sell"}:
                is_exit = (f_cand["side"] == "sell") == (side_str == "LONG")
            else:
                continue
            if f_cand["id"]:
                claimed_fill_ids.add(f_cand["id"])
            if is_exit:
                ex_fills.append(f_cand)
            else:
                en_fills.append(f_cand)

        en_fee_tot = sum((x["fee_usd"] for x in en_fills), Decimal("0")) if en_fills else open_fee
        en_bgb_sav_tot = sum((x["bgb_saved"] for x in en_fills), Decimal("0"))
        en_bgb_q_tot = sum((x["bgb_qty"] for x in en_fills), Decimal("0"))
        ex_bgb_sav_tot = sum((x["bgb_saved"] for x in ex_fills), Decimal("0"))
        ex_bgb_q_tot = sum((x["bgb_qty"] for x in ex_fills), Decimal("0"))
        total_bgb_saved += en_bgb_sav_tot + ex_bgb_sav_tot
        total_bgb_qty += en_bgb_q_tot + ex_bgb_q_tot

        close_groups: list[tuple[str, list[dict[str, Any]]]] = []
        if ex_fills:
            grp_map: dict[str, list[dict[str, Any]]] = {}
            grp_order: list[str] = []
            for xf in ex_fills:
                gk = xf["order_id"] or f"ts_{xf['ts_ms']}"
                if gk not in grp_map:
                    grp_map[gk] = []
                    grp_order.append(gk)
                grp_map[gk].append(xf)
            close_groups = [(gk, grp_map[gk]) for gk in grp_order]

        pos_book_target = (
            net_profit
            if reported_amount(pos.get("netProfit")) is not None
            else (
                pnl_gross
                + fund_pnl
                - (en_fee_tot + (sum((x["fee_usd"] for x in ex_fills), Decimal("0")) if ex_fills else close_fee))
            )
        )

        ex_fee_1 = sum((x["fee_usd"] for x in ex_fills), Decimal("0")) if ex_fills else close_fee
        is_partial_bg = len(close_groups) > 1
        legacy_rks = [f"bg_fut_{contract}_{pid_str}_{gk}" for gk, _ in close_groups] if is_partial_bg else []
        drafts.append(
            {
                "record_key": f"bg_fut_{contract}_{pid_str}",
                "legacy_keys": legacy_rks,
                "contract": contract,
                "side_str": side_str,
                "qty_closed": qty_closed,
                "t_open_ms": t_open_ms,
                "t_close_ms": t_close_ms,
                "t_open": t_open,
                "t_close": t_close,
                "is_partial_close": is_partial_bg,
                "close_groups": close_groups if is_partial_bg else [],
                "en_fills": en_fills,
                "ex_fills": ex_fills,
                "en_px": open_px,
                "ex_px": close_px,
                "en_not": qty_closed * open_px,
                "ex_not": qty_closed * close_px,
                "en_fee": en_fee_tot,
                "ex_fee": ex_fee_1,
                "en_bgb_q": en_bgb_q_tot,
                "ex_bgb_q": ex_bgb_q_tot,
                "en_bgb_sav": en_bgb_sav_tot,
                "ex_bgb_sav": ex_bgb_sav_tot,
                "en_share": Decimal("1"),
                "pnl_gross": pnl_gross,
                "reported_gross": next((pos[k] for k in ("cumRealisedPnl", "pnl") if reported_amount(pos.get(k)) is not None), None),
                "fund_pnl": fund_pnl,
                "book_pnl": pos_book_target,
                "leverage": dec(pos.get("leverage") or pos.get("lever")),
            }
        )

    drafts.sort(key=lambda d: (d["t_close_ms"], d["t_open_ms"], d["record_key"]))

    slot_lookup, bg_live_rebate_rate, allocated_cash = allocate_rebates(
        drafts, rebate_events, total_rebate_pool_usd=total_rebate_pool_usd,
        latest_rebate_sec=latest_rebate_sec, now_f=now_f, has_native_transfers=_has_native_transfers(bitget_bills),
    )
    records: list[dict[str, Any]] = []

    for d_idx, dr in enumerate(drafts):
        en_sl = slot_lookup[(d_idx, "en")]
        ex_sl = slot_lookup[(d_idx, "ex")]
        is_fresh = bg_live_rebate_rate > 0 and ((now_f - dr["t_close"]) <= BG_PENDING_REBATE_WINDOW_SEC)

        en_leg, en_sr, en_pr = _finalize_bg_leg(
            dr["en_fills"],
            order_by_id=order_by_id, is_fresh=is_fresh,
            bg_live_rebate_rate=bg_live_rebate_rate, latest_rebate_sec=latest_rebate_sec,
            is_exit=False,
            qty_leg=dr["qty_closed"],
            px_leg=dr["en_px"],
            not_leg=dr["en_not"],
            fee_leg=dr["en_fee"],
            ts_leg=dr["t_open"],
            bgb_q_leg=dr["en_bgb_q"],
            bgb_sav_leg=dr["en_bgb_sav"],
            share_leg=dr["en_share"],
            sl_info=en_sl,
        )
        ex_leg, ex_sr, ex_pr = _finalize_bg_leg(
            dr["ex_fills"],
            order_by_id=order_by_id, is_fresh=is_fresh,
            bg_live_rebate_rate=bg_live_rebate_rate, latest_rebate_sec=latest_rebate_sec,
            is_exit=True,
            qty_leg=dr["qty_closed"],
            px_leg=dr["ex_px"],
            not_leg=dr["ex_not"],
            fee_leg=dr["ex_fee"],
            ts_leg=dr["t_close"],
            bgb_q_leg=dr["ex_bgb_q"],
            bgb_sav_leg=dr["ex_bgb_sav"],
            share_leg=Decimal("1"),
            sl_info=ex_sl,
        )
        fill_inputs = [
            {"time_ms": x["ts_ms"], "qty": x["qty"], "price": x["px"], "is_entry": is_entry,
             "order_id": x["order_id"], "role": x["event_role"],
             "fill_id": x["id"], "fee_usd": x["fee_usd"] if x["fee_known"] else None,
             "gross_pnl_usd": None if is_entry else x["exec_pnl"]}
            for is_entry, items in ((True, dr["en_fills"]), (False, dr["ex_fills"])) for x in items
        ]
        fill_inputs.sort(key=lambda f: (f["time_ms"], dec(f["fill_id"]), f["fill_id"]))
        events, order_pnl = position_fill_accounting(
            fill_inputs, side=dr["side_str"], closed_qty=dr["qty_closed"], gross_pnl=dr["reported_gross"],
        )
        bg_exit_batches: list[dict[str, Any]] = []
        raw_c_groups = sorted(
            dr.get("close_groups") or (),
            key=lambda pair: max(x["ts_ms"] for x in pair[1]),
        )
        if len(raw_c_groups) > 1 and all(x["order_id"] for x in dr["ex_fills"]):
            ex_sr_rate = (ex_sr / dr["ex_fee"]) if dr["ex_fee"] > 0 else Decimal("0")
            for b_i, (order_id, b_flist) in enumerate(raw_c_groups):
                b_q = sum((x["qty"] for x in b_flist), Decimal("0"))
                b_not = sum((x["notional"] for x in b_flist), Decimal("0"))
                b_px = (b_not / b_q) if b_q > 0 else dr["ex_px"]
                b_fee = sum((x["fee_usd"] for x in b_flist), Decimal("0"))
                b_bgb_q = sum((x["bgb_qty"] for x in b_flist), Decimal("0"))
                b_bgb_sav = sum((x["bgb_saved"] for x in b_flist), Decimal("0"))
                b_ts = norm_sec(max(x["ts_ms"] for x in b_flist))
                b_sl = {"reb": b_fee * ex_sr_rate, "reb_ts": ex_sl.get("reb_ts") or 0}
                b_leg_dict, _, _ = _finalize_bg_leg(
                    b_flist,
                    order_by_id=order_by_id, is_fresh=is_fresh,
                    bg_live_rebate_rate=bg_live_rebate_rate, latest_rebate_sec=latest_rebate_sec,
                    is_exit=True,
                    qty_leg=b_q,
                    px_leg=b_px,
                    not_leg=b_not,
                    fee_leg=b_fee,
                    ts_leg=b_ts,
                    bgb_q_leg=b_bgb_q,
                    bgb_sav_leg=b_bgb_sav,
                    share_leg=Decimal("1"),
                    sl_info=b_sl,
                )
                b_gpnl = order_pnl.get(order_id)
                bg_exit_batches.append(
                    {
                        **b_leg_dict,
                        "order_id": b_flist[0]["order_id"],
                        "batch_index": b_i + 1,
                        "qty": f2(b_q, 6),
                        "gross_pnl_usd": f2(b_gpnl, 4) if b_gpnl is not None else None,
                        "time_ms": max(x["ts_ms"] for x in b_flist),
                    }
                )
        tot_fee = dr["en_fee"] + dr["ex_fee"]
        s_reb = en_sr + ex_sr
        p_reb = en_pr + ex_pr
        eff_reb = s_reb + p_reb
        book_pnl = dr["book_pnl"]
        real_net = book_pnl + s_reb
        exp_net = book_pnl + eff_reb
        hold_s = max(0, int(dr["t_close"] - dr["t_open"]))
        record_key = dr["record_key"]
        j_entry = merge_legacy_journal_entries(journals, record_key, dr.get("legacy_keys") or ())
        tot_bgb_q_rec = dr["en_bgb_q"] + dr["ex_bgb_q"]
        tot_bgb_sav_rec = dr["en_bgb_sav"] + dr["ex_bgb_sav"]

        bg_native_lev = dr.get("leverage")
        bg_obs_lev = (
            match_observed_leverage(
                obs_lev_idx,
                symbol=dr["contract"],
                side=dr["side_str"],
                open_ms=dr["t_open_ms"],
                close_ms=dr["t_close_ms"],
            )
            if not (bg_native_lev and dec(bg_native_lev) > 0)
            else None
        )
        bg_roi_fields = trade_roi_fields(
            book_pnl=book_pnl,
            entry_notional=dr["en_not"],
            leverage=bg_native_lev if (bg_native_lev and dec(bg_native_lev) > 0) else bg_obs_lev,
            net_pnl=exp_net,
            basis_override="observed_live_leverage" if bg_obs_lev is not None else None,
        )

        records.append(
            {
                "record_key": record_key,
                "exchange": "BITGET",
                "exchange_zh": "Bitget",
                "contract": dr["contract"],
                "side": dr["side_str"],
                **bg_roi_fields,
                "qty_base": f2(dr["qty_closed"], 6),
                "open_time_sec": int(dr["t_open"]),
                "close_time_sec": int(dr["t_close"]),
                "open_time_ms": dr["t_open_ms"],
                "close_time_ms": dr["t_close_ms"],
                "open_datetime_bj": fmt_bj(dr["t_open"], "%Y-%m-%d %H:%M:%S"),
                "close_datetime_bj": fmt_bj(dr["t_close"], "%Y-%m-%d %H:%M:%S"),
                "close_date_bj": fmt_bj(dr["t_close"], "%Y-%m-%d"),
                "is_partial_close": bool(dr["is_partial_close"]),
                "holding_seconds": hold_s,
                "holding_zh": format_duration_zh(hold_s),
                "entry_leg": en_leg,
                "exit_leg": ex_leg,
                "exit_batches": bg_exit_batches,
                "position_events": events,
                "rebates_by_day": dated_cash([(norm_ms(en_sl["reb_ts"]), en_sr), (norm_ms(ex_sl["reb_ts"]), ex_sr)]),
                "gross_pnl_usd": f2(dr["pnl_gross"], 4),
                "funding_pnl_usd": f2(dr["fund_pnl"], 4),
                "total_fee_usd": float(tot_fee),
                "fee_asset": "BGB" if tot_bgb_q_rec > 0 else "USDT",
                "bnb_fee_qty": float(tot_bgb_q_rec),
                "bnb_discount_saved_usd": float(tot_bgb_sav_rec),
                **({"rebate_basis": "account_allocation"} if s_reb > 0 else ({"rebate_basis": "estimate"} if p_reb > 0 else {})),
                "settled_rebate_usd": float(s_reb),
                "pending_rebate_usd": float(p_reb),
                "net_fee_usd": float(tot_fee - eff_reb),
                "effective_rebate_pct": f2((eff_reb / tot_fee * Decimal("100")), 2) if tot_fee > 0 else 0.0,
                "rebate_state": "PENDING" if (p_reb > 0 and s_reb == 0) else ("PARTIAL_PENDING" if p_reb > 0 else ("SETTLED" if s_reb > 0 else "NONE")),
                "gate_book_pnl_usd": f2(book_pnl, 4),
                "realized_net_pnl_usd": f2(real_net, 4),
                "expected_net_pnl_usd": f2(exp_net, 4),
                "_raw_book_pnl": book_pnl,
                "tags": list(j_entry.get("tags") or []),
                "note": str(j_entry.get("note") or ""),
            }
        )

    for pos in open_positions:
        raw_symbol = str(pos.get("symbol") or "").upper()
        side = str(pos.get("holdSide") or pos.get("posSide") or "").upper()
        if side not in {"LONG", "SHORT"} or not raw_symbol.endswith(("USDT", "USDC")):
            continue
        pid = str(pos.get("positionId") or "")
        fills = []
        for item in fills_by_sym.get(raw_symbol, ()):
            if (item["id"] in claimed_fill_ids or (pid and item["position_id"] and pid != item["position_id"])
                    or item["pos_side"] not in ("", "both", "net", side.lower())):
                continue
            kind = item["trade_side"]
            entry = "open" in kind if "open" in kind or "close" in kind else None
            if item["side"] in ("buy", "sell"):
                from_side = (item["side"] == "buy") == (side == "LONG")
                if entry is not None and entry != from_side:
                    continue
                entry = from_side
            if entry is None:
                continue
            fills.append({"time_ms": item["ts_ms"], "is_entry": entry, "qty": item["qty"],
                          "price": item["px"], "fee_usd": item["fee_usd"] if item["fee_known"] else None,
                          "gross_pnl_usd": item["exec_pnl"], "role": item["role"],
                          "order_id": item["order_id"]})
        record = open_reduction_record(venue="bitget", symbol=normalize_contract_symbol(raw_symbol),
                                       side=side, fills=fills, remaining_qty=abs(dec(pos.get("total") or pos.get("size") or pos.get("pos"))),
                                       avg_entry_price=pos.get("openPriceAvg") or pos.get("avgPrice"),
                                       journals=journals, history=records)
        if record:
            records.append(record)
    carry_open_reduction_notes(records, "bitget", journals)

    bg_meta = {
        "live_rebate_rate": bg_live_rebate_rate,
        "allocated_rebate_usd": allocated_cash,
        "total_rebate_pool_usd": total_rebate_pool_usd,
        "rebate_events": rebate_events,
        "bgb_discount_saved_usd": total_bgb_saved,
        "has_ext_flow": has_ext_flow,
        "ext_net_principal_usd": net_principal,
        "unpriced_assets": sorted(unpriced_assets),
    }
    return records, bg_meta
