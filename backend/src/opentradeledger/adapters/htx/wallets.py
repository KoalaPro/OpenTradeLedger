"""HTX deposit-earning is a distinct account, not another view of spot."""
from collections import defaultdict

from opentradeledger.adapters.balance_validation import finite_amount
from opentradeledger.adapters.htx.records import HtxApiError
from opentradeledger.core.venue_primitives import coin_usd


def account_rows(payload, aid, account):
    if (not isinstance(payload, dict) or not isinstance(payload.get("list"), list)
            or str(payload.get("id", aid)) != str(aid)
            or str(payload.get("type", account)).strip().lower() != account):
        raise HtxApiError("Malformed HTX spot accounts/balance payload")
    rows = {}
    for item in payload["list"]:
        if (not isinstance(item, dict) or not isinstance(item.get("currency"), str)
                or not item["currency"].strip() or not finite_amount(item.get("balance"))):
            raise HtxApiError("Malformed HTX spot accounts/balance payload")
        kind = str(item.get("type") or "").strip().lower()
        if kind not in {"", "trade", "frozen"} and not (account == "deposit-earning" and kind in {"bank", "lock"}):
            continue
        if float(item["balance"]) <= 0:
            continue
        key = (item["currency"].strip().upper(), kind)
        if key in rows and float(rows[key]["balance"]) != float(item["balance"]):
            raise HtxApiError("Conflicting HTX wallet balances")
        rows[key] = {**item, "_account_type": account.upper()}
    # Savings/lock breakdown takes precedence over a generic balance for the same currency.
    detailed = {coin for coin, kind in rows if kind in {"bank", "lock"}}
    return [row for (coin, kind), row in rows.items() if coin not in detailed or kind in {"bank", "lock"}]


def wallet_rows(snap, prices):
    totals = defaultdict(float)
    for row in snap.get("spot_balances") or []:
        if not isinstance(row, dict):
            continue
        account = str(row.get("_account_type") or "SPOT").strip().upper()
        kind = str(row.get("type") or "").strip().lower()
        symbol = str(row.get("currency") or "").strip().upper()
        if not symbol or symbol in {"HBPOINT", "POINT"} or account == "POINT":
            continue
        if kind not in {"", "trade", "frozen"} and not (account == "DEPOSIT-EARNING" and kind in {"bank", "lock"}):
            continue
        qty = float(row.get("balance") or 0)
        if qty > 0:
            totals[symbol, "EARN" if account == "DEPOSIT-EARNING" else account] += qty
    for (symbol, account), qty in totals.items():
        yield symbol, qty, coin_usd(prices, symbol, qty), account
