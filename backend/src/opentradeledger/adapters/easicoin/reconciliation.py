from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.easicoin.rebates import allocate_confirmed
from opentradeledger.core.position_lifecycle import dated_cash
from opentradeledger.core.venue_primitives import (
    USD_CASH_ASSETS,
    dec,
    f2,
    norm_sec,
)

EC_PENDING_REBATE_WINDOW_SEC = 129_600


def _reconcile_easicoin_rebates_and_principal(
    *,
    ec_closed_records: list[dict[str, Any]],
    easicoin_transfers: Sequence[Mapping[str, Any]],
    ec_funding_usdt_usd: Decimal,
    ec_spot_usdt_usd: Decimal,
    ec_futures_equity_usd: Decimal,
    ec_unrealized_usd: Decimal,
    now_f: float,
    confirmed_transfers: Sequence[Mapping[str, Any]] = (),
    funding_usdt_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[Decimal, Decimal, str]:
    leg_fee_events: list[tuple[float, Decimal]] = []
    total_ec_fees = Decimal("0")
    ec_closed_book_sum = Decimal("0")
    for rec in ec_closed_records:
        ef = dec(rec.get("_raw_entry_fee"))
        xf = dec(rec.get("_raw_exit_fee"))
        ec_closed_book_sum += dec(rec.get("_raw_closed_pnl"))
        total_ec_fees += ef + xf
        if ef > 0:
            leg_fee_events.append((float(rec["open_time_sec"]), ef))
        if xf > 0:
            leg_fee_events.append((float(rec["close_time_sec"]), xf))
    leg_fee_events.sort(key=lambda pair: pair[0])

    claimed_rebate_transfers_usd = Decimal("0")
    latest_rebate_tx_sec = 0.0
    fees_at_latest_rebate_tx = Decimal("0")
    running_observed_rate = Decimal("0")
    trading_wallets = {"TRADING", "SPOT", "CONTRACT", "FUTURES"}
    internal_net = Decimal("0")
    external_net = Decimal("0")
    internal_seen = external_seen = False

    for etx in sorted(easicoin_transfers, key=lambda row: norm_sec(row.get("time"))):
        coin_tx = str(etx.get("coin") or "").strip().upper()
        # This transfer endpoint carries a coin quantity, without a historical USD quote.
        if coin_tx not in USD_CASH_ASSETS:
            continue
        amt_tx = abs(dec(etx.get("amount")))
        if amt_tx <= 0:
            continue
        fw = str(etx.get("from_wallet") or "").strip().upper()
        tw = str(etx.get("to_wallet") or "").strip().upper()
        tx_type = str(etx.get("type") or etx.get("transfer_type") or "").strip().lower()
        if fw == "FUNDING" and tw in trading_wallets:
            internal_seen = True
            ts_tx = norm_sec(etx.get("time"))
            if coin_tx == "USDT":
                cum_fees_at_tx = sum(
                    (fee_v for f_ts, fee_v in leg_fee_events if (ts_tx <= 0 or f_ts <= ts_tx + 60.0)),
                    Decimal("0"),
                )
                max_plausible_rebate = cum_fees_at_tx * Decimal("0.98")
                unclaimed_cap = max(Decimal("0"), max_plausible_rebate - claimed_rebate_transfers_usd)
                if running_observed_rate > 0:
                    expected_unclaimed = max(
                        Decimal("0"),
                        cum_fees_at_tx * running_observed_rate - claimed_rebate_transfers_usd,
                    )
                    pure_rebate_cap = min(unclaimed_cap, expected_unclaimed * Decimal("1.15"))
                else:
                    pure_rebate_cap = unclaimed_cap
                if cum_fees_at_tx > 0 and amt_tx <= (pure_rebate_cap + Decimal("0.05")):
                    claimed_rebate_transfers_usd += amt_tx
                    if ts_tx >= latest_rebate_tx_sec:
                        latest_rebate_tx_sec = ts_tx
                        fees_at_latest_rebate_tx = cum_fees_at_tx
                    running_observed_rate = min(Decimal("0.95"), claimed_rebate_transfers_usd / cum_fees_at_tx)
                else:
                    est_earned = cum_fees_at_tx * running_observed_rate if running_observed_rate > 0 else Decimal("0")
                    reb_part = max(Decimal("0"), min(amt_tx, est_earned - claimed_rebate_transfers_usd))
                    prin_part = amt_tx - reb_part
                    if reb_part > 0:
                        claimed_rebate_transfers_usd += reb_part
                        if ts_tx >= latest_rebate_tx_sec:
                            latest_rebate_tx_sec = ts_tx
                            fees_at_latest_rebate_tx = cum_fees_at_tx
                    internal_net += prin_part
            else:
                internal_net += amt_tx
        elif tw == "FUNDING" and fw in trading_wallets:
            internal_seen = True
            internal_net -= amt_tx
        elif not fw and tx_type == "deposit":
            external_seen = True
            external_net += amt_tx
        elif not tw and tx_type in ("withdraw", "withdrawal"):
            external_seen = True
            external_net -= amt_tx
        elif not fw and tx_type == "in":
            internal_seen = True
            internal_net += amt_tx
        elif not tw and tx_type == "out":
            internal_seen = True
            internal_net -= amt_tx

    if running_observed_rate > 0:
        est_total_reb = total_ec_fees * running_observed_rate
        untransferred_rebate = min(
            ec_funding_usdt_usd,
            max(Decimal("0"), est_total_reb - claimed_rebate_transfers_usd + Decimal("0.0005")),
        )
    elif total_ec_fees > 0 and Decimal("0") < ec_funding_usdt_usd <= (total_ec_fees * Decimal("0.98")):
        untransferred_rebate = ec_funding_usdt_usd
    else:
        untransferred_rebate = Decimal("0")

    estimated_rebate_pool = claimed_rebate_transfers_usd + untransferred_rebate
    if external_seen:
        ec_principal_usd = external_net
        principal_basis = "observed_transfers"
    else:
        # Internal funding-wallet movements help estimate contributions and rebates.
        # With no usable movements, infer contributed stablecoins from balances and trades.
        principal_basis = "internal_transfer_estimate" if internal_seen else "equity_estimate"
        trading_principal = internal_net if internal_seen else (
            ec_futures_equity_usd - ec_unrealized_usd - ec_closed_book_sum + ec_spot_usdt_usd
        )
        ec_principal_usd = max(Decimal("0"), trading_principal + ec_funding_usdt_usd - untransferred_rebate)

    fresh_post_tx_fees = Decimal("0")
    settled_window_fees = Decimal("0")
    for rec in ec_closed_records:
        rec_fee = dec(rec.get("_raw_entry_fee")) + dec(rec.get("_raw_exit_fee"))
        t_c = float(rec["close_time_sec"])
        is_post_tx = latest_rebate_tx_sec > 0 and t_c > (latest_rebate_tx_sec + 60.0)
        if is_post_tx and (now_f - t_c) <= EC_PENDING_REBATE_WINDOW_SEC:
            fresh_post_tx_fees += rec_fee
        else:
            settled_window_fees += rec_fee

    observed_fee_denom = (
        fees_at_latest_rebate_tx
        if (fees_at_latest_rebate_tx > 0 and ec_funding_usdt_usd <= Decimal("0.05"))
        else total_ec_fees
    )
    if (
        running_observed_rate > 0
        and fresh_post_tx_fees > 0
        and estimated_rebate_pool < (total_ec_fees * running_observed_rate * Decimal("0.92"))
    ):
        # Freshly closed trades within the 36h rebate settlement window should not
        # dilute the historically observed rebate rate simply because the funding
        # wallet holds a small residual balance (e.g., from an open position's entry fee).
        if settled_window_fees <= fees_at_latest_rebate_tx:
            ec_live_rebate_rate = running_observed_rate
        else:
            ec_live_rebate_rate = min(
                running_observed_rate,
                estimated_rebate_pool / settled_window_fees,
            )
    elif observed_fee_denom > 0 and estimated_rebate_pool > 0:
        ec_live_rebate_rate = min(Decimal("0.95"), estimated_rebate_pool / observed_fee_denom)
    else:
        ec_live_rebate_rate = Decimal("0")

    has_rebate_channel = ec_live_rebate_rate > 0
    has_confirmed_channel = any(bool(t.get("confirmed")) for t in confirmed_transfers)
    confirmed_legs = allocate_confirmed(ec_closed_records, confirmed_transfers)
    remaining_pool = estimated_rebate_pool
    funding_jump_ms = [
        int(ev.get("ms") or 0)
        for ev in (funding_usdt_events or ())
        if isinstance(ev, Mapping) and dec(ev.get("delta")) > Decimal("0.0005") and int(ev.get("ms") or 0) > 0
    ]
    funding_jump_ms.sort()

    for rec in ec_closed_records:
        raw_closed_pnl = dec(rec.pop("_raw_closed_pnl", rec["gate_book_pnl_usd"]))
        raw_total_fee = dec(rec.pop("_raw_total_fee", rec["total_fee_usd"]))
        raw_entry_fee = dec(rec.pop("_raw_entry_fee", rec["entry_leg"]["gross_fee_usd"]))
        raw_exit_fee = dec(rec.pop("_raw_exit_fee", rec["exit_leg"]["gross_fee_usd"]))
        raw_entry_mf = dec(rec.pop("_raw_entry_maker_fee", rec["entry_leg"]["maker_fee_usd"]))
        raw_exit_mf = dec(rec.pop("_raw_exit_maker_fee", rec["exit_leg"]["maker_fee_usd"]))
        t_close = float(rec["close_time_sec"])
        t_close_ms = int(rec.get("close_time_ms") or int(t_close * 1000))
        is_fresh = has_rebate_channel and ((now_f - t_close) <= EC_PENDING_REBATE_WINDOW_SEC)

        leg_specs = (
            ("entry_leg", raw_entry_fee, raw_entry_mf),
            ("exit_leg", raw_exit_fee, raw_exit_mf),
        )
        leg_prep: list[tuple[str, Decimal, Decimal, Decimal, Decimal, Sequence[tuple[int, Decimal]]]] = []
        rec_target_total = Decimal("0")
        rec_pool_total = Decimal("0")
        rec_has_confirmed = False
        for leg_name, leg_fee, leg_mf in leg_specs:
            if leg_fee <= 0:
                leg_prep.append((leg_name, leg_fee, leg_mf, Decimal("0"), Decimal("0"), ()))
                continue
            shares = confirmed_legs.get((rec["record_key"], leg_name), ())
            target_reb = leg_fee * ec_live_rebate_rate
            if shares:
                rec_has_confirmed = True
                conf_sum = sum((v for _, v in shares), Decimal("0"))
                pool_share = min(conf_sum, remaining_pool)
                remaining_pool = max(Decimal("0"), remaining_pool - pool_share)
                leg_prep.append((leg_name, leg_fee, leg_mf, target_reb, conf_sum, shares))
            else:
                pool_share = min(target_reb, remaining_pool)
                remaining_pool = max(Decimal("0"), remaining_pool - pool_share)
                rec_target_total += target_reb
                rec_pool_total += pool_share
                leg_prep.append((leg_name, leg_fee, leg_mf, target_reb, pool_share, ()))

        # Auto-recognize rebate arrival for accounts with a confirmed rebate channel when
        # real cash in Funding Wallet or rebate-sized FUNDING->TRADING transfers already
        # covers >=90% of this trade's expected rebate.
        auto_settled_by_pool = (
            has_confirmed_channel
            and (not rec_has_confirmed)
            and rec_target_total > 0
            and rec_pool_total >= (rec_target_total * Decimal("0.90"))
        )
        auto_settle_ms = next((ms for ms in funding_jump_ms if ms >= t_close_ms), t_close_ms)

        rec_pending = rec_settled = Decimal("0")
        dates: list[tuple[int, Decimal]] = []
        for leg_name, leg_fee, leg_mf, target_reb, pool_share, shares in leg_prep:
            leg_obj = rec[leg_name]
            if leg_fee <= 0:
                leg_obj["rebate_status"] = "NONE"
                continue
            gap = target_reb - pool_share
            eff_leg_reb = pool_share + (gap if is_fresh and gap > Decimal("0.0005") else Decimal("0"))
            if shares:
                settled = sum((v for _, v in shares), Decimal("0"))
                pending = Decimal("0")
                dates.extend(shares)
            elif auto_settled_by_pool:
                settled = pool_share
                pending = Decimal("0")
                if settled > 0 and auto_settle_ms > 0:
                    dates.append((auto_settle_ms, settled))
            else:
                settled = Decimal("0")
                pending = eff_leg_reb
            eff_leg_reb = settled + pending
            mf_share = (leg_mf / leg_fee) if leg_fee > 0 else Decimal("0")
            l_m_reb = eff_leg_reb * mf_share
            l_t_reb = eff_leg_reb - l_m_reb
            leg_obj["settled_rebate_usd"] = float(settled)
            leg_obj["pending_rebate_usd"] = float(pending)
            leg_obj["maker_rebate_usd"] = float(l_m_reb)
            leg_obj["taker_rebate_usd"] = float(l_t_reb)
            leg_obj["net_fee_usd"] = float(leg_fee - eff_leg_reb)
            leg_obj["rebate_pct"] = f2((eff_leg_reb / leg_fee * Decimal("100")), 2) if leg_fee > 0 else 0.0
            leg_obj["rebate_status"] = "SETTLED" if settled else "PENDING" if pending else "NONE"
            leg_obj["rebate_settled_bj"] = ""

            rec_pending += pending
            rec_settled += settled

        ex_leg_obj = rec["exit_leg"]
        ex_g_dec = dec(ex_leg_obj.get("gross_fee_usd"))
        ex_p_dec = dec(ex_leg_obj.get("pending_rebate_usd"))
        if ex_g_dec > 0 and rec.get("exit_batches"):
            s_ratio_ec = dec(ex_leg_obj["settled_rebate_usd"]) / ex_g_dec
            s_remaining = dec(ex_leg_obj["settled_rebate_usd"])
            p_ratio_ec = ex_p_dec / ex_g_dec
            for b_obj in rec["exit_batches"]:
                bf_dec = dec(b_obj.get("gross_fee_usd"))
                bp_dec = bf_dec * p_ratio_ec
                bs_dec = s_remaining if b_obj is rec["exit_batches"][-1] else min(s_remaining, bf_dec * s_ratio_ec)
                s_remaining -= bs_dec
                b_obj["settled_rebate_usd"] = float(bs_dec)
                b_obj["pending_rebate_usd"] = float(bp_dec)
                b_obj["net_fee_usd"] = float(bf_dec - bp_dec - bs_dec)

        if rec_settled:
            rec["rebate_basis"] = "account_allocation"
            rec["rebates_by_day"] = dated_cash(dates)
        elif rec_pending:
            rec["rebate_basis"] = "estimate"
        rec["settled_rebate_usd"] = float(rec_settled)
        rec["pending_rebate_usd"] = float(rec_pending)
        rec["net_fee_usd"] = float(raw_total_fee - rec_pending - rec_settled)
        rec["effective_rebate_pct"] = f2(((rec_pending + rec_settled) / raw_total_fee * Decimal("100")), 2) if raw_total_fee > 0 else 0.0
        rec["rebate_state"] = "PENDING" if rec_pending else "SETTLED" if rec_settled else "NONE"
        rec["realized_net_pnl_usd"] = float(raw_closed_pnl + rec_settled)
        rec["expected_net_pnl_usd"] = float(raw_closed_pnl + rec_settled + rec_pending)

    return ec_principal_usd, ec_live_rebate_rate, principal_basis
