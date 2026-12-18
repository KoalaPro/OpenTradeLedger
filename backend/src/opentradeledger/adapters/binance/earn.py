"""Binance Flexible Earn positions and legacy LD receipts describe the same wallet."""
from collections import defaultdict
from decimal import Decimal

from opentradeledger.adapters.earn import earn_totals
from opentradeledger.core.venue_primitives import dec


async def flexible_positions(client, warnings):
    rows = []
    page = 1
    while True:
        data = await client._safe_get(
            "/sapi/v1/simple-earn/flexible/position", [("current", page), ("size", 100)],
            field_name="earn_positions", warnings=warnings,
        )
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            return {}
        batch = data["rows"]
        if page > 1 and (not batch or rows[-len(batch):] == batch):
            warnings.append("earn_positions: incomplete page")
            return {}
        rows.extend(batch)
        if len(rows) >= dec(data.get("total")):
            return earn_totals(rows, "asset", "totalAmount", identity="productId")
        page += 1


def wallet_units(live):
    earned = defaultdict(Decimal)
    for row in live.get("spot_balances") or []:
        asset = str(row.get("asset") or "").strip().upper()
        qty = dec(row.get("free")) + dec(row.get("locked"))
        if not asset or qty <= 0:
            continue
        if asset.startswith("LD") and len(asset) > 4:
            earned[asset[2:]] += qty
        else:
            yield asset, qty, "SPOT"
    for asset, qty in (live.get("earn_balances") or {}).items():
        earned[asset] = dec(qty)
    for asset, qty in earned.items():
        if qty > 0:
            yield asset, qty, "EARN"


def spot_units(live):
    totals = defaultdict(Decimal)
    for asset, qty, _ in wallet_units(live):
        totals[asset] += qty
    return totals
