from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
)
from opentradeledger.adapters.gate.fees import pair_futures_trades_with_rebates
from opentradeledger.adapters.gate.subaccounts import _uid as gate_uid
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    norm_ms,
    norm_sec,
)

if TYPE_CHECKING:
    from opentradeledger.core.store import VenueDataScope


_COPY_LABELS = {
    "fct_out": ("Transfer to Copy Pool", "划入跟单本金"),
    "fct_in": ("Copy Pool Redemption", "跟单本金转回"),
    "fct_refund": ("Copy Pool Refund", "跟单资金退回"),
    "fct_fee": ("Leader Profit Share", "支付带单员分润"),
    "fct_fee_refund": ("Profit Share Refund", "带单分润退回"),
}


@dataclass(frozen=True)
class GateCopyPool:
    copy_transfers: list[dict[str, Any]]
    copy_deposit_days: set[str]
    gross_copy_principal: Decimal
    copy_book_pnl: Decimal
    has_gate_copy: bool
    has_copy_valuation: bool
    gate_copy_platform: dict[str, Any] | None


def value_copy_pool(
    meta: AdapterMeta, spot_account_book: Sequence[Mapping[str, Any]],
    quant_equity_usd: Decimal, reported_quant_equity: Any,
) -> GateCopyPool:
    # Gate Copy Trading
    copy_transfers: list[dict[str, Any]] = []
    copy_deposit_days: set[str] = set()
    gross_redemptions = Decimal("0")
    gross_copy_principal = Decimal("0")
    net_copy_principal = Decimal("0")
    for sb_row in spot_account_book:
        tp = str(sb_row.get("type") or "")
        if tp in _COPY_LABELS and str(sb_row.get("currency") or "").upper() == "USDT":
            chg = dec(sb_row.get("change"))
            if chg == 0:
                continue
            ts_s = norm_sec(sb_row.get("time"))
            if tp in ("fct_out", "fct_in", "fct_refund"):
                net_copy_principal += -chg
            if tp in ("fct_in", "fct_refund") and chg > 0:
                gross_redemptions += chg
            if tp == "fct_out" and chg < 0:
                gross_copy_principal -= chg
                copy_deposit_days.add(fmt_bj(ts_s, "%Y-%m-%d"))
            dir_en, dir_zh = _COPY_LABELS[tp]
            copy_transfers.append(
                {
                    "venue_id": "gate",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(ts_s),
                    "time_str": fmt_bj(ts_s, "%Y-%m-%d %H:%M"),
                    "direction": dir_en,
                    "direction_zh": dir_zh,
                    "amount_usd": f2(abs(chg), 2),
                    "native_amount": format(chg, "f"), "currency": "USDT",
                    "source_id": str(sb_row.get("id") or ""), "source_type": tp,
                    "time_ms": norm_ms(sb_row.get("time")),
                }
            )
    copy_transfers.sort(key=lambda x: x["time_sec"], reverse=True)

    # Copy-pool transfers establish principal. Neither these nor a generic
    # FUTURES partner commission identify a copy-trading execution.
    copy_book_pnl = (quant_equity_usd - net_copy_principal) if gross_copy_principal > 0 else Decimal("0")
    has_gate_copy = bool(copy_transfers or quant_equity_usd > 0)
    has_copy_valuation = gross_copy_principal > 0 and reported_quant_equity is not None
    gate_copy_platform = (
        {
            "venue_id": "gate",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "status": ("FLOWS_ONLY" if reported_quant_equity is None else
                       "ACTIVE" if quant_equity_usd > Decimal("0.01") else "SETTLED"),
            "invested_usd": f2(gross_copy_principal, 2) if gross_copy_principal > 0 else None,
            "redeemed_usd": f2(gross_redemptions, 2) if gross_redemptions else None,
            "equity_usd": f2(quant_equity_usd, 2) if reported_quant_equity is not None else None,
            "book_pnl_usd": f2(copy_book_pnl, 2) if has_copy_valuation else None,
            "rebate_usd": None,
            "combined_pnl_usd": None,
            "rebate_count": 0,
        }
        if has_gate_copy
        else None
    )

    return GateCopyPool(
        copy_transfers, copy_deposit_days, gross_copy_principal, copy_book_pnl,
        has_gate_copy, has_copy_valuation, gate_copy_platform,
    )


def _build_copy_statement(
    scope: VenueDataScope,
    live_bundle: Mapping[str, Any],
    futures_trades: Sequence[Mapping[str, Any]],
    partner_rebates: Sequence[Mapping[str, Any]],
    spot_account_book: Sequence[Mapping[str, Any]],
    quant_equity_usd: Decimal,
    meta: AdapterMeta,
) -> VenueCopyBundle:
    """Calculate the copy pool from its net funding and unmatched partner commissions."""
    copy_transfers: list[dict[str, Any]] = []
    net_copy_principal = Decimal("0")
    earliest_copy_sec: float | None = None
    for sb_row in spot_account_book:
        tp = str(sb_row.get("type") or "")
        if tp in _COPY_LABELS and str(sb_row.get("currency") or "").upper() == "USDT":
            chg = dec(sb_row.get("change"))
            if chg == 0:
                continue
            ts_s = norm_sec(sb_row.get("time"))
            if tp in ("fct_out", "fct_in", "fct_refund"):
                net_copy_principal += -chg
            if earliest_copy_sec is None or ts_s < earliest_copy_sec:
                earliest_copy_sec = ts_s
            dir_en, dir_zh = _COPY_LABELS[tp]
            copy_transfers.append(
                {
                    "venue_id": "gate",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": int(ts_s),
                    "time_str": fmt_bj(ts_s, "%Y-%m-%d %H:%M"),
                    "direction": dir_en,
                    "direction_zh": dir_zh,
                    "amount_usd": f2(abs(chg), 2),
                }
            )
    copy_transfers.sort(key=lambda x: x["time_sec"], reverse=True)

    if earliest_copy_sec is None and quant_equity_usd <= 0:
        return VenueCopyBundle()

    account_uid = gate_uid(scope.get_kv("account_uid"))
    for field, key in (("account_detail", "user_id"), ("unified", "user_id"), ("futures_account", "user")):
        if account_uid:
            break
        account = live_bundle.get(field)
        if isinstance(account, Mapping):
            account_uid = gate_uid(account.get(key))
    _, unmatched_fut_rebates, _, taker_reb_rate = pair_futures_trades_with_rebates(
        futures_trades, partner_rebates, account_uid=account_uid,
    )

    copy_rebates: list[dict[str, Any]] = []
    for ur in sorted(unmatched_fut_rebates, key=lambda x: int(norm_sec(x.get("commission_time"))), reverse=True):
        ct = int(norm_sec(ur.get("commission_time")))
        amt = dec(ur.get("commission_amount"))
        if earliest_copy_sec is not None and ct >= (earliest_copy_sec - 300):
            copy_rebates.append(
                {
                    "venue_id": "gate",
                    "venue_name": meta.display_name,
                    "venue_name_zh": meta.display_name_zh,
                    "time_sec": ct,
                    "time_str": fmt_bj(ct, "%m-%d %H:%M:%S"),
                    "destination": "Unified Account USDT (pu_rebate)",
                    "destination_zh": "统一账户 USDT (pu_rebate)",
                    "est_gross_fee_usd": f2(amt / taker_reb_rate, 3) if taker_reb_rate > 0 else 0.0,
                    "rebate_usd": f2(amt, 4),
                }
            )

    copy_reb_total = sum((dec(x["rebate_usd"]) for x in copy_rebates), Decimal("0"))
    copy_book_pnl = (quant_equity_usd - net_copy_principal) if net_copy_principal > 0 else Decimal("0")
    copy_combined_pnl = copy_book_pnl + copy_reb_total
    has_gate_copy = bool(net_copy_principal > 0 or copy_rebates or quant_equity_usd > 0)
    gate_copy_platform = (
        {
            "venue_id": "gate",
            "venue_name": meta.display_name,
            "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token,
            "status": "ACTIVE" if quant_equity_usd > Decimal("0.01") else "SETTLED",
            "invested_usd": f2(net_copy_principal, 2),
            "equity_usd": f2(quant_equity_usd, 2),
            "book_pnl_usd": f2(copy_book_pnl, 2),
            "rebate_usd": f2(copy_reb_total, 2),
            "combined_pnl_usd": f2(copy_combined_pnl, 2),
            "rebate_count": len(copy_rebates),
        }
        if has_gate_copy
        else None
    )
    return VenueCopyBundle(
        has_copy_trading=has_gate_copy,
        invested_usd=f2(net_copy_principal, 2) if has_gate_copy else 0.0,
        active_equity_usd=f2(quant_equity_usd, 2) if has_gate_copy else 0.0,
        book_pnl_usd=f2(copy_book_pnl, 2) if has_gate_copy else 0.0,
        rebate_usd=f2(copy_reb_total, 2) if has_gate_copy else 0.0,
        combined_pnl_usd=f2(copy_combined_pnl, 2) if has_gate_copy else 0.0,
        platform=gate_copy_platform,
        transfers=copy_transfers if has_gate_copy else [],
        rebates=copy_rebates if has_gate_copy else [],
    )
