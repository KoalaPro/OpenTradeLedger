from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    VenueCopyBundle,
)
from opentradeledger.adapters.transfer_valuation import transfer_usd
from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import (
    dec,
    f2,
    fmt_bj,
    norm_ms,
    norm_sec,
)


def _copy_funding_activity(bills, meta, prices) -> VenueCopyBundle:
    # The funding record identifies the product. A generic transfer, including an
    # equal amount on the next day, does not establish redemption or settlement.
    transfers = []
    seen = set()
    for row in bills:
        if row.get("_source") != "v3_funding_fin" or str(row.get("groupType")).lower() != "trace":
            continue
        amount = reported_amount(row.get("amount"))
        coin = str(row.get("coin") or "").strip().upper()
        ts = norm_sec(row.get("ts") or row.get("cTime"))
        if amount is None or not amount or not coin or ts <= 0:
            continue
        record_id = row.get("id") or row.get("recordId")
        if record_id and record_id in seen:
            continue
        seen.add(record_id)
        value = transfer_usd(coin, abs(amount), ts, prices)
        transfers.append({
            "venue_id": "bitget", "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
            "time_sec": ts, "time_str": fmt_bj(ts, "%Y-%m-%d %H:%M:%S"),
            "direction": "Funding wallet credit" if amount > 0 else "Funding wallet debit",
            "direction_zh": "跟单 · 资金账户收入" if amount > 0 else "跟单 · 资金账户支出",
            "amount_usd": float(value) if value is not None else None,
            "native_amount": format(amount.normalize(), "f"), "currency": coin,
            "source_type": str(row.get("type") or row["groupType"]), "source_id": str(record_id or ""),
            "time_ms": norm_ms(row.get("ts") or row.get("cTime")),
        })
    if not transfers:
        return VenueCopyBundle()
    return VenueCopyBundle(has_copy_trading=True, transfers=transfers, platform={
        "venue_id": "bitget", "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
        "color_token": meta.color_token, "status": "FLOWS_ONLY", "invested_usd": None,
        "equity_usd": None, "book_pnl_usd": None, "combined_pnl_usd": None,
        "rebate_usd": None, "rebate_count": 0,
    })


def _build_copy_statement(bills: Sequence[Mapping[str, Any]], meta: AdapterMeta) -> VenueCopyBundle:
    """Reconstruct funded strategy and copy sessions from the funding-account journal."""
    seen = set()
    invested = active = Decimal("0")
    funding = (row for row in bills if row.get("_source") == "v3_funding_fin")
    for row in sorted(funding, key=lambda r: norm_ms(r.get("ts") or r.get("cTime"))):
        row_id = str(row.get("id") or row.get("recordId") or "").strip()
        if row_id and row_id in seen:
            continue
        if row_id:
            seen.add(row_id)
        amount = dec(row.get("amount"))
        if str(row.get("groupType") or "").strip().lower() in {"strategy", "trace"} and amount < 0:
            invested -= amount
            active -= amount
        elif str(row.get("type") or "").strip().lower() == "transfer_in" and amount > 5:
            active = Decimal("0")
    if not invested:
        return VenueCopyBundle()
    equity = f2(active, 2) if active > Decimal("0.01") else 0.0
    return VenueCopyBundle(
        has_copy_trading=True, invested_usd=f2(invested, 2), active_equity_usd=equity,
        platform={
            "venue_id": "bitget", "venue_name": meta.display_name, "venue_name_zh": meta.display_name_zh,
            "color_token": meta.color_token, "status": "ACTIVE" if active > Decimal("0.01") else "SETTLED",
            "invested_usd": f2(invested, 2), "equity_usd": equity, "book_pnl_usd": 0.0,
            "rebate_usd": 0.0, "combined_pnl_usd": 0.0, "rebate_count": 0,
        },
    )
