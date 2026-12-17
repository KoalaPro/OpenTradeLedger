from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
)
from opentradeledger.adapters.binance.fees import _bnb_usd_at
from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    norm_sec,
    normalize_contract_symbol,
)


def _build_binance_copy_trading(
    *,
    bn_wallet_rows: Sequence[Mapping[str, Any]],
    binance_cashflows: Sequence[Mapping[str, Any]],
    binance_income: Sequence[Mapping[str, Any]],
    bn_spot_usdt_usd: Decimal,
) -> dict[str, Any]:
    empty_res: dict[str, Any] = {
        "has_copy_trading": False,
        "status": "NONE",
        "status_zh": "未开启",
        "period_zh": "",
        "settle_date_bj": "",
        "total_invested_usd": 0.0,
        "redeemed_usd": 0.0,
        "current_equity_usd": 0.0,
        "book_pnl_usd": 0.0,
        "rebate_count": 0,
        "rebate_total_usd": 0.0,
        "combined_pnl_usd": 0.0,
        "transfers": [],
        "rebates": [],
        "_raw_book_pnl": Decimal("0"),
        "_raw_rebate_total": Decimal("0"),
        "_raw_combined_pnl": Decimal("0"),
        "_daily_rebates": {},
    }

    copy_w = next(
        (w for w in bn_wallet_rows if str(w.get("walletName") or "").strip().lower() == "copy trading"),
        None,
    )
    balance = reported_amount(copy_w.get("balance")) if copy_w else None
    live_copy_equity = balance if balance is not None else Decimal("0")
    activated = bool(copy_w and str(copy_w.get("activate")).lower() in {"true", "1"})
    empty_res["wallet_enabled"] = activated or live_copy_equity > 0
    empty_res["reported_equity_usd"] = float(balance) if balance is not None else None
    if not empty_res["wallet_enabled"]:
        return empty_res

    sf_events: list[tuple[float, str, Decimal, str]] = []
    for cf in binance_cashflows:
        tp = str(cf.get("cf_type") or "").upper()
        if tp == "INTERNAL_TRANSFER":
            continue
        ts_c = norm_sec(cf.get("time_ms"))
        asset_c = str(cf.get("asset") or "").upper()
        amt_c = dec(cf.get("amount"))
        fee_c = dec(cf.get("fee"))
        if tp in ("C2C_BUY", "DEPOSIT") and asset_c == "USDT" and amt_c > 0:
            sf_events.append((ts_c, tp, amt_c, str(cf.get("cf_key") or "")))
        elif tp in ("WITHDRAW", "C2C_SELL") and asset_c == "USDT" and amt_c > 0:
            sf_events.append((ts_c, tp, -(amt_c + fee_c), str(cf.get("cf_key") or "")))
        elif tp == "CONVERT":
            fa_c = str(cf.get("from_asset") or "").upper()
            famt_c = dec(cf.get("from_amount"))
            if fa_c == "USDT" and famt_c > 0:
                sf_events.append((ts_c, "CONVERT_OUT", -famt_c, str(cf.get("cf_key") or "")))
            if asset_c == "USDT" and amt_c > 0:
                sf_events.append((ts_c, "CONVERT_IN", amt_c, str(cf.get("cf_key") or "")))
        elif tp == "PAY" and asset_c == "USDT" and amt_c != 0:
            sf_events.append((ts_c, "PAY", amt_c, str(cf.get("cf_key") or "")))

    for inc in binance_income:
        if str(inc.get("incomeType") or "").upper() == "TRANSFER" and str(inc.get("asset") or "").upper() == "USDT":
            ts_i = norm_sec(inc.get("time"))
            val_i = dec(inc.get("income"))
            if val_i != 0 and ts_i > 0:
                sf_events.append(
                    (ts_i, "MAIN_UMFUTURE" if val_i > 0 else "UMFUTURE_MAIN", -val_i, str(inc.get("tranId") or ""))
                )
    # An undifferentiated futures income receipt cannot establish a copy-wallet subscription or redemption.
    invested = Decimal("0")
    if live_copy_equity > Decimal("0.01"):
        net_spot_flow = sum((ev[2] for ev in sf_events if ev[0] > 0), Decimal("0"))
        estimated_investment = net_spot_flow - bn_spot_usdt_usd
        if estimated_investment >= Decimal("1"):
            invested = estimated_investment
    if live_copy_equity <= 0 and invested <= 0:
        return empty_res
    book_pnl = live_copy_equity - invested if invested else Decimal("0")
    active = live_copy_equity > Decimal("0.01")
    return {
        **empty_res,
        "has_copy_trading": True,
        "status": "ACTIVE" if active else "SETTLED",
        "status_zh": "跟单在途" if active else "已结清",
        "total_invested_usd": f2(invested, 2),
        "current_equity_usd": f2(live_copy_equity, 2),
        "book_pnl_usd": f2(book_pnl, 2),
        "combined_pnl_usd": f2(book_pnl, 2),
        "_raw_book_pnl": book_pnl,
        "_raw_combined_pnl": book_pnl,
    }


def _build_copy_statement(
    *,
    bn_wallet_rows: Sequence[Mapping[str, Any]],
    binance_cashflows: Sequence[Mapping[str, Any]],
    binance_income: Sequence[Mapping[str, Any]],
    binance_fills: Sequence[Mapping[str, Any]],
    px_by_day: Mapping[str, Decimal],
    dated_bnb: Sequence[tuple[str, Decimal]],
    bn_spot_usdt_usd: Decimal,
    meta: AdapterMeta,
) -> VenueCopyBundle:
    """Reconstruct the copy pool using the account-local rebate and funding window."""
    copy_w = next(
        (w for w in bn_wallet_rows if str(w.get("walletName") or "").strip().lower() == "copy trading"),
        None,
    )
    copy_wallet_active = bool(copy_w and (copy_w.get("activate") or dec(copy_w.get("balance")) > 0))
    live_copy_equity = dec(copy_w.get("balance")) if copy_w else Decimal("0")
    if not copy_wallet_active and live_copy_equity <= 0:
        return VenueCopyBundle()

    funding_to_main_rows: list[tuple[float, Decimal, str]] = []
    for cf in binance_cashflows:
        if str(cf.get("cf_type") or "").upper() != "INTERNAL_TRANSFER":
            continue
        if str(cf.get("asset") or "").upper() != "USDT":
            continue
        if str(cf.get("tran_dir") or "").upper() == "FUNDING_MAIN":
            ts_tr = norm_sec(cf.get("time_ms"))
            amt_tr = abs(dec(cf.get("amount")))
            if amt_tr > 0 and ts_tr > 0:
                funding_to_main_rows.append((ts_tr, amt_tr, str(cf.get("tran_id") or cf.get("cf_key") or "")))
    funding_to_main_rows.sort(key=lambda x: x[0])

    sf_events: list[tuple[float, str, Decimal, str]] = []
    for cf in binance_cashflows:
        tp = str(cf.get("cf_type") or "").upper()
        if tp == "INTERNAL_TRANSFER":
            continue
        ts_c = norm_sec(cf.get("time_ms"))
        asset_c = str(cf.get("asset") or "").upper()
        amt_c = dec(cf.get("amount"))
        fee_c = dec(cf.get("fee"))
        if tp in ("C2C_BUY", "DEPOSIT") and asset_c == "USDT" and amt_c > 0:
            sf_events.append((ts_c, tp, amt_c, str(cf.get("cf_key") or "")))
        elif tp in ("WITHDRAW", "C2C_SELL") and asset_c == "USDT" and amt_c > 0:
            sf_events.append((ts_c, tp, -(amt_c + fee_c), str(cf.get("cf_key") or "")))
        elif tp == "CONVERT":
            fa_c = str(cf.get("from_asset") or "").upper()
            famt_c = dec(cf.get("from_amount"))
            if fa_c == "USDT" and famt_c > 0:
                sf_events.append((ts_c, "CONVERT_OUT", -famt_c, str(cf.get("cf_key") or "")))
            if asset_c == "USDT" and amt_c > 0:
                sf_events.append((ts_c, "CONVERT_IN", amt_c, str(cf.get("cf_key") or "")))
        elif tp == "PAY" and asset_c == "USDT" and amt_c != 0:
            sf_events.append((ts_c, "PAY", amt_c, str(cf.get("cf_key") or "")))

    for inc in binance_income:
        if str(inc.get("incomeType") or "").upper() == "TRANSFER" and str(inc.get("asset") or "").upper() == "USDT":
            ts_i = norm_sec(inc.get("time"))
            val_i = dec(inc.get("income"))
            if val_i != 0 and ts_i > 0:
                sf_events.append(
                    (ts_i, "MAIN_UMFUTURE" if val_i > 0 else "UMFUTURE_MAIN", -val_i, str(inc.get("tranId") or ""))
                )
    sf_events.sort(key=lambda x: x[0])

    rebates_by_trade = defaultdict(Decimal)
    receipts = []
    for row in binance_income:
        # Family matching preserves the signed trade ID here when another wallet has a matching execution.
        # Such a receipt cannot establish a copy period or contribute to copy PnL.
        if row.get("_original_trade_id"):
            continue
        amount = dec(row.get("income"))
        if str(row.get("incomeType") or "").upper() != "COMMISSION_REBATE" or amount <= 0:
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        trade_id = str(row.get("tradeId") or row.get("info") or "").strip()
        stamp = norm_sec(row.get("time"))
        if str(row.get("asset") or "USDT").strip().upper() == "BNB":
            amount *= _bnb_usd_at(stamp, px_by_day, dated_bnb)
        key = (symbol, trade_id)
        rebates_by_trade[key] += amount
        receipts.append((key, int(stamp), amount))

    claimed = set()
    matched_fee = matched_rebate = Decimal("0")
    for fill in binance_fills:
        key = (str(fill.get("symbol") or "").strip().upper(), str(fill.get("id") or "").strip())
        if not all(key) or key not in rebates_by_trade:
            continue
        if abs(dec(fill.get("qty"))) > 0:
            claimed.add(key)
        asset = str(fill.get("commissionAsset") or "USDT").strip().upper()
        if asset not in {"USD", "USDT", "USDC", "BNB"}:
            continue
        fee = abs(dec(fill.get("commission")))
        if asset == "BNB":
            fee *= _bnb_usd_at(norm_sec(fill.get("time")), px_by_day, dated_bnb)
        if fee > 0:
            matched_fee += fee
            matched_rebate += rebates_by_trade[key]
    bn_live_rebate_rate = min(Decimal("0.95"), matched_rebate / matched_fee) if matched_fee else Decimal("0")
    unmatched = [(key, stamp, amount) for key, stamp, amount in receipts if key not in claimed]

    rebate_rows: list[dict[str, Any]] = []
    reb_total_dec = Decimal("0")
    for (symbol, _), t_s, r_usd in sorted(unmatched, key=lambda item: item[1], reverse=True):
        est_f = r_usd / bn_live_rebate_rate if bn_live_rebate_rate else Decimal("0")
        c_norm = normalize_contract_symbol(symbol) if symbol else "USDT"
        reb_total_dec += r_usd
        rebate_rows.append(
            {
                "venue_id": "binance",
                "venue_name": meta.display_name,
                "venue_name_zh": meta.display_name_zh,
                "time_sec": t_s,
                "time_str": fmt_bj(t_s, "%Y-%m-%d %H:%M:%S") if t_s > 0 else "—",
                "destination": f"Binance UM Futures USDT · {c_norm}",
                "destination_zh": f"币安合约 USDT · {c_norm}",
                "est_gross_fee_usd": f2(est_f, 3),
                "rebate_usd": f2(r_usd, 4),
            }
        )

    transfers: list[dict[str, Any]] = []
    invested_dec = Decimal("0")
    redeemed_dec = Decimal("0")
    used_fm_idx: set[int] = set()
    settle_sec = 0.0

    if unmatched:
        first_reb_s = float(min(stamp for _, stamp, _ in unmatched))
        last_reb_s = float(max(stamp for _, stamp, _ in unmatched))

        redeem_ev: tuple[float, str, Decimal, str] | None = None
        for ev in sf_events:
            if ev[0] >= last_reb_s and ev[2] <= -Decimal("1") and ev[1] in ("MAIN_UMFUTURE", "WITHDRAW", "C2C_SELL"):
                redeem_ev = ev
                break
        win_end_s = redeem_ev[0] if redeem_ev is not None else (last_reb_s + 86400.0)

        win_evs = [ev for ev in sf_events if (first_reb_s - 86400.0) <= ev[0] <= win_end_s]
        for idx_w, (ts_w, tp_w, delta_w, _) in enumerate(win_evs):
            if delta_w < Decimal("1") or ts_w > (last_reb_s + 3600.0):
                continue
            if tp_w not in ("C2C_BUY", "DEPOSIT", "UMFUTURE_MAIN"):
                continue
            matched_pass_through = any(
                ts_o >= ts_w
                and ts_o < first_reb_s
                and delta_o < 0
                and abs(abs(delta_o) - delta_w) <= Decimal("0.5")
                for ts_o, _, delta_o, _ in win_evs[idx_w + 1 :]
            )
            if matched_pass_through:
                continue

            eff_ts = ts_w
            for fm_i, (fm_ts, fm_amt, _) in enumerate(funding_to_main_rows):
                if fm_i in used_fm_idx:
                    continue
                if (ts_w - 120.0) <= fm_ts <= (ts_w + 7200.0) and abs(fm_amt - delta_w) <= Decimal("0.01"):
                    used_fm_idx.add(fm_i)
                    eff_ts = fm_ts
                    break

            is_first = invested_dec == 0
            invested_dec += delta_w
            transfers.append(
                {
                    "venue_id": "binance",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(eff_ts),
                    "time_str": fmt_bj(eff_ts, "%Y-%m-%d %H:%M"),
                    "direction": "Transfer to Copy Pool (Spot -> Copy)" if is_first else "Top-up Copy Pool (Spot -> Copy)",
                    "direction_zh": "划入跟单本金 (现货→跟单)" if is_first else "追加跟单本金 (现货→跟单)",
                    "amount_usd": f2(delta_w, 2),
                }
            )

        if redeem_ev is not None and live_copy_equity <= Decimal("0.01"):
            r_ts, r_tp, r_delta, _ = redeem_ev
            redeemed_dec = abs(r_delta)
            settle_sec = r_ts
            transfers.append(
                {
                    "venue_id": "binance",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(r_ts),
                    "time_str": fmt_bj(r_ts, "%Y-%m-%d %H:%M"),
                    "direction": "Copy Pool Redemption (Copy -> Futures)" if r_tp == "MAIN_UMFUTURE" else "Copy Pool Redemption (Copy -> Spot)",
                    "direction_zh": "结清赎回转出 (跟单→合约)" if r_tp == "MAIN_UMFUTURE" else "结清赎回转出 (跟单→现货)",
                    "amount_usd": f2(redeemed_dec, 2),
                }
            )

    if live_copy_equity > Decimal("0.01"):
        after_s = settle_sec if settle_sec > 0 else 0.0
        post_net = sum((ev[2] for ev in sf_events if ev[0] > after_s), Decimal("0"))
        active_invested = max(Decimal("0"), post_net - bn_spot_usdt_usd)
        if active_invested >= Decimal("1"):
            invested_dec += active_invested

    if invested_dec <= 0 and reb_total_dec <= 0 and live_copy_equity <= 0:
        return VenueCopyBundle()

    transfers.sort(key=lambda x: x["time_sec"], reverse=True)
    book_pnl_dec = (redeemed_dec + live_copy_equity - invested_dec) if invested_dec > 0 else Decimal("0")
    comb_pnl_dec = book_pnl_dec + reb_total_dec
    is_active = live_copy_equity > Decimal("0.01")
    invested = f2(invested_dec, 2)
    equity = f2(live_copy_equity, 2)
    book = f2(book_pnl_dec, 2)
    rebate = f2(reb_total_dec, 2)
    combined = f2(comb_pnl_dec, 2)
    return VenueCopyBundle(
        has_copy_trading=True, invested_usd=invested, active_equity_usd=equity, book_pnl_usd=book,
        rebate_usd=rebate, combined_pnl_usd=combined, transfers=transfers, rebates=rebate_rows,
        platform={
            "venue_id": "binance", "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token, "status": "ACTIVE" if is_active else "SETTLED",
            "invested_usd": invested, "equity_usd": equity, "book_pnl_usd": book, "rebate_usd": rebate,
            "combined_pnl_usd": combined, "rebate_count": len(rebate_rows),
        },
    )
