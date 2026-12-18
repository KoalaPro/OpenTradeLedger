"""HyperCore staking, vault equity and token-indexed lending balances."""
from decimal import Decimal

from opentradeledger.adapters.balance_validation import finite_amount
from opentradeledger.adapters.hyperliquid.records import resolve_hyperliquid_spot_price
from opentradeledger.core.venue_primitives import STABLECOINS, dec

HYPE = 150  # HyperCore native spot token, never resolve by a perpetual ticker.


def amount(value):
    if not finite_amount(value) or float(value) < 0:
        raise ValueError("Invalid HyperCore balance")
    return Decimal(str(value))


def staking_units(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid staking summary")
    # Pending withdrawals are in the seven-day queue, outside both liquid balances.
    return str(sum(amount(data.get(key)) for key in ("delegated", "undelegated", "totalPendingWithdrawal")))


def lending_state(data):
    if not isinstance(data, dict) or not isinstance(data.get("tokenToState"), list):
        raise ValueError("Invalid lending state")
    result = {}
    for pair in data["tokenToState"]:
        if (not isinstance(pair, list) or len(pair) != 2 or not str(pair[0]).isdigit()
                or not isinstance(pair[1], dict)):
            raise ValueError("Invalid lending token")
        token, state = str(int(pair[0])), pair[1]
        if not all(isinstance(state.get(key), dict) for key in ("supply", "borrow")):
            raise ValueError("Incomplete lending state")
        # value already includes interest. basis is not additional principal.
        item = {"supplied": float(amount(state["supply"].get("value"))),
                "borrowed": float(amount(state["borrow"].get("value")))}
        if token in result and result[token] != item:
            raise ValueError("Conflicting lending balances")
        result[token] = item
    return {token: item for token, item in result.items() if any(item.values())}


def vault_value(snap):
    seen = set()
    value = Decimal(0)
    for row in snap.get("vault_equities") or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("vaultAddress") or "").lower()
        if key and key in seen:
            continue
        seen.add(key)
        value += dec(row.get("equity"))
    return max(0.0, float(value))


def wallet_positions(snap):
    """Yield signed balances once. Lending fields explain the spot total, never add to it."""
    spot = snap.get("spot") if isinstance(snap.get("spot"), dict) else {}
    lending = snap.get("lending") or {}
    seen = set()
    unindexed = set()
    for bal in spot.get("balances") or []:
        if not isinstance(bal, dict):
            continue
        coin = str(bal.get("coin") or "").strip().upper()
        token = str(bal.get("token"))
        if not coin or token in seen:
            continue
        if token.isdigit():
            seen.add(token)
        else:
            unindexed.add(coin)
        detail = dict(lending.get(token, {}))
        for key in ("supplied", "borrowed"):
            if finite_amount(bal.get(key)):
                detail[key] = float(bal[key])
        qty = float(bal.get("total") or 0)
        if not qty and not any(detail.values()):
            continue
        px = 1.0 if coin in STABLECOINS else resolve_hyperliquid_spot_price(bal, snap)
        yield bal, "SPOT", qty, px, detail
    # A separate reserve with no spot row can be valued only with a known token identity.
    names = {"0": "USDC", str(HYPE): "HYPE", **(snap.get("lending_tokens") or {})}
    for token, detail in lending.items():
        coin = names.get(token)
        if token in seen or not coin or coin in unindexed:
            continue
        bal = {"coin": coin, "token": int(token)}
        qty = detail["supplied"] - detail["borrowed"]
        yield bal, "LENDING", qty, resolve_hyperliquid_spot_price(bal, snap), detail
    units = float(snap.get("staking_hype") or 0)
    if units > 0:
        bal = {"coin": "HYPE", "token": HYPE}
        price = resolve_hyperliquid_spot_price(bal, snap)
        if not price:
            price = float((snap.get("spot_tickers") or {}).get("HYPE") or 0)
        yield bal, "STAKING", units, price, {}
