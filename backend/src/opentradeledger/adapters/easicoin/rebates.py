"""Owner-confirmed source of an archived EasiCoin funding-to-contract transfer."""

from collections import Counter, defaultdict
from decimal import Decimal, ROUND_DOWN
from hashlib import sha256

from opentradeledger.adapters.easicoin.identity import account_uid
from opentradeledger.core.venue_primitives import dec, norm_ms


def rebate_transfers(scope, transfers):
    uid = account_uid(scope.get_kv("account_uid"))
    if not uid:
        return []
    saved = scope.get_kv("confirmed_rebate_transfers") or {}
    rows = []
    for tr in transfers:
        status = str(tr.get("transfer_status") or tr.get("status") or "").lower()
        if (status not in {"1", "success", "completed", "ok"} or tr.get("coin") != "USDT"
                or tr.get("from_wallet") != "FUNDING" or tr.get("to_wallet") not in {"TRADING", "CONTRACT", "FUTURES"}):
            continue
        when, amount = norm_ms(tr.get("time")), dec(tr.get("amount"))
        if when <= 0 or not amount.is_finite() or amount <= 0:
            continue
        ident = f"{scope.venue_id}|{uid}|{when}|{amount.normalize()}|{tr['to_wallet']}"
        key = sha256(ident.encode()).hexdigest()
        rows.append(dict(key=key, time_ms=when, amount=format(amount, "f"), confirmed=saved.get(key) is True))
    counts = Counter(row["key"] for row in rows)
    return sorted((row for row in rows if counts[row["key"]] == 1), key=lambda row: (row["time_ms"], row["key"]))


def allocate_confirmed(records, transfers):
    """Spread each receipt over eligible closed trades, capped at their still-uncovered fees."""
    allocated = defaultdict(list)
    remaining = {(r["record_key"], leg): dec(r[leg]["gross_fee_usd"]) for r in records for leg in ("entry_leg", "exit_leg")}
    for receipt in transfers:
        if not receipt["confirmed"]:
            continue
        eligible = [(r["record_key"], leg) for r in records if 0 < r["close_time_ms"] <= receipt["time_ms"]
                    for leg in ("entry_leg", "exit_leg") if remaining[r["record_key"], leg] > 0]
        total = sum((remaining[key] for key in eligible), Decimal(0))
        cash = dec(receipt["amount"])
        if not 0 < cash <= total:
            continue
        # Cumulative allocation conserves the original receipt even across tiny legs.
        quantum = min(Decimal("0.00000001"), Decimal(1).scaleb(cash.as_tuple().exponent))
        cumulative = paid = Decimal(0)
        for key in eligible:
            cumulative += remaining[key]
            target = cash if cumulative == total else (cash*cumulative/total).quantize(quantum, rounding=ROUND_DOWN)
            share = min(remaining[key], target - paid)
            if share:
                allocated[key].append((receipt["time_ms"], share))
                remaining[key] -= share
                paid += share
        # Rounding under each individual fee cap can leave a fraction of one unit.
        for key in eligible:
            if paid == cash:
                break
            extra = min(cash - paid, remaining[key])
            if extra:
                allocated[key].append((receipt["time_ms"], extra))
                remaining[key] -= extra
                paid += extra
    return dict(allocated)

