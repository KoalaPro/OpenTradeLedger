"""Show original Binance cash records around rebate activity without booking them twice."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal

from opentradeledger.core.position_batch_pnl import reported_amount
from opentradeledger.core.venue_primitives import norm_ms

DAY_MS = 86_400_000
HOUR_MS = 3_600_000


def _funding_rows(cashflows, income):
    rows = {}
    for entry in cashflows:
        kind = str(entry.get("cf_type") or "").upper()
        if kind not in {"C2C_BUY", "C2C_SELL", "DEPOSIT", "WITHDRAW"}:
            continue
        raw = entry.get("raw")
        raw = raw if isinstance(raw, Mapping) else {}
        if kind.startswith("C2C") and raw.get("orderStatus") is not None and str(raw["orderStatus"]) not in {"4", "COMPLETED"}:
            continue
        if kind in {"DEPOSIT", "WITHDRAW"} and raw.get("status") is not None:
            completed = {"1", "6"} if kind == "DEPOSIT" else {"6"}
            if str(raw["status"]) not in completed:
                continue
        amount = reported_amount(entry.get("amount"))
        ts = norm_ms(entry.get("time_ms"))
        asset = str(entry.get("asset") or "").upper()
        if amount is None or amount <= 0 or not asset or ts <= 0:
            continue
        source_id = str(raw.get("orderNumber") or raw.get("id") or raw.get("txId") or "")
        amount = -amount if kind in {"C2C_SELL", "WITHDRAW"} else amount
        key = (kind, source_id or entry.get("cf_key") or (ts, asset, amount))
        rows[key] = dict(source_type=kind, source_id=source_id, amount=format(amount, "f"), currency=asset, time_ms=ts)
    for entry in income:
        if entry.get("incomeType") != "TRANSFER":
            continue
        amount = reported_amount(entry.get("income"))
        ts = norm_ms(entry.get("time"))
        asset = str(entry.get("asset") or "").upper()
        if not amount or ts <= 0 or not asset:
            continue
        source_id = str(entry.get("tranId") or "")
        key = ("TRANSFER", source_id or (ts, asset, amount), asset)
        rows[key] = dict(source_type="TRANSFER", source_id=source_id, amount=format(amount, "f"), currency=asset, time_ms=ts)
    return sorted(rows.values(), key=lambda r: (r["time_ms"], r["source_id"]))


def copy_account_activity(cashflows, income, unassigned, excluded_fills):
    receipts = sorted(unassigned, key=lambda r: (r["time_ms"], r["source_id"]), reverse=True)
    totals = defaultdict(Decimal)
    for row in receipts:
        totals[row["currency"]] += Decimal(row["amount"])

    # Restart the legacy time window after an inactive day. Include actual cash
    # events through the first subsequent outgoing spot flow or futures credit.
    windows = []
    for row in reversed(receipts):
        ts = row["time_ms"]
        if windows and ts - windows[-1][1] <= DAY_MS:
            windows[-1][1] = ts
        else:
            windows.append([ts, ts])
    funding = []
    if windows:
        candidates = _funding_rows(cashflows, income)
        timestamps = [row["time_ms"] for row in candidates]
        chosen = set()
        estimate_periods = []
        for first, last in windows:
            opening = None
            for i in range(bisect_left(timestamps, first - DAY_MS), len(candidates)):
                row = candidates[i]
                ts = row["time_ms"]
                if ts > last + DAY_MS:
                    break
                closing = ts >= last and row["currency"] == "USDT" and (
                    row["source_type"] in {"C2C_SELL", "WITHDRAW"}
                    or (row["source_type"] == "TRANSFER" and Decimal(row["amount"]) > 0)
                )
                if (opening is None and ts <= first and row["currency"] == "USDT"
                        and row["source_type"] in {"C2C_BUY", "DEPOSIT"} and row["source_id"]):
                    opening = ts
                if ts <= last + HOUR_MS or closing:
                    chosen.add(i)
                if closing:
                    if opening is not None and row["source_id"]:
                        estimate_periods.append((max(opening, first), last))
                    break
        receipts = [
            {**r, "copy_estimate_basis": "binance_funding_period"}
            if r["source_id"] and r["trade_id"] and r["symbol"] and (r["symbol"], r["trade_id"]) not in excluded_fills
            and any(lo <= r["time_ms"] <= hi for lo, hi in estimate_periods) else r
            for r in receipts
        ]
        funding = [candidates[i] for i in sorted(chosen, reverse=True)]
    return {"funding": funding, "receipts": receipts,
            "receipt_totals": {asset: format(value, "f") for asset, value in sorted(totals.items())}}
