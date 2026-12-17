from __future__ import annotations

from typing import Any

from opentradeledger.adapters.balance_validation import is_finite_number
from opentradeledger.adapters.stock_channels import classify_spot_stock_token


def standalone_perp_equity(snapshot: dict[str, Any]) -> float:
    """Unified and portfolio-margin balances are carried in spotClearinghouseState."""
    if snapshot.get("abstraction_mode") in {"unifiedAccount", "portfolioMargin"}:
        return 0.0
    clearinghouse = snapshot.get("clearinghouse") or {}
    return float((clearinghouse.get("marginSummary") or {}).get("accountValue") or 0)


def funding_record_key(row: dict[str, Any]) -> tuple[int, str, str]:
    # Funding on different markets and hours can share the all-zero transaction hash.
    delta = row.get("delta") if isinstance(row.get("delta"), dict) else row
    timestamp = int(row.get("time") or delta.get("time") or 0)
    coin = str(delta.get("coin") or row.get("coin") or "").upper()
    return timestamp, coin, str(row.get("hash") or "")


_HL_QUOTE_STABLES = {"USDC", "USDT", "USDH", "USD"}


def cached_hyperliquid_stock_pairs(snapshot):
    rows = snapshot.get("stock_pairs")
    if not isinstance(rows, dict):
        # Older snapshots have one priced order book per token index.
        rows, ambiguous = {}, set()
        for token_id, market in (snapshot.get("spot_markets") or {}).items():
            if not isinstance(market, dict) or not market.get("pair"):
                continue
            key = str(market["pair"]).upper()
            if key in rows:
                ambiguous.add(key)
            rows[key] = {"symbol": market.get("asset"), "token_index": token_id, "quote_asset": market.get("quote_asset")}
        for key in ambiguous:
            rows.pop(key)
    return {key: row for key, row in rows.items() if isinstance(row, dict)
            and (key.startswith("@") and key[1:].isdigit() or key == f"{row.get('symbol')}/{row.get('quote_asset')}")
            and classify_spot_stock_token(row.get("symbol"), exchange="HYPERLIQUID", token_index=row.get("token_index"))}


def resolve_hyperliquid_spot_price(bal: dict[str, Any], snap: dict[str, Any]) -> float:
    ccy = str(bal.get("coin") or "").strip().upper()
    if not ccy:
        return 0.0
    if ccy in _HL_QUOTE_STABLES:
        return 1.0
    spot_tok_px = snap.get("spot_token_prices") if isinstance(snap.get("spot_token_prices"), dict) else {}
    spot_coin_px = snap.get("spot_tickers") if isinstance(snap.get("spot_tickers"), dict) else {}
    tok_idx = bal.get("token")
    if tok_idx is not None:
        try:
            return max(0.0, float(spot_tok_px.get(str(tok_idx)) or 0.0))
        except (TypeError, ValueError):
            return 0.0
    if ccy in spot_coin_px:
        try:
            return max(0.0, float(spot_coin_px[ccy] or 0.0))
        except (TypeError, ValueError):
            return 0.0
    if not snap.get("has_spot_meta") and not snap.get("has_at_mids") and tok_idx is None:
        tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
        try:
            return max(0.0, float(tickers.get(ccy) or 0.0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def resolve_hyperliquid_spot_market(
    bal: dict[str, Any], snap: dict[str, Any], *, unit_price: float, quantity: float,
) -> dict[str, Any]:
    markets = snap.get("spot_markets") or {}
    asset = str(bal.get("coin") or "").strip().upper()
    if bal.get("token") is not None:
        market = markets.get(str(bal["token"]))
    else:
        matches = [m for m in markets.values() if m.get("asset") == asset]
        market = matches[0] if len(matches) == 1 else None
    if not market or market.get("asset") != asset or unit_price <= 0 or market.get("price") != unit_price:
        return {"liquidity": "unknown"}
    volume = market.get("volume_24h_quote")
    liquidity = "unknown"
    if is_finite_number(volume) and float(volume) >= 0:
        volume = float(volume)
        if volume == 0:
            liquidity = "zero_volume"
        elif quantity * unit_price > volume:
            liquidity = "holding_exceeds_volume"
        else:
            liquidity = "unflagged"
    else:
        volume = None
    return {
        "pair": market["pair"], "quote_asset": market["quote_asset"], "price": unit_price,
        "volume_24h_quote": volume, "liquidity": liquidity,
        "source": "Hyperliquid spotMetaAndAssetCtxs" if volume is not None else None,
    }


def _norm_hl_symbol(raw_coin: str) -> str:
    c = (raw_coin or "").strip()
    if not c:
        return "UNKNOWN_USDC"
    if ":" in c:
        c = c.split(":", 1)[1]
    c_up = c.upper()
    if "_" in c_up:
        return c_up
    if c_up.endswith(("USDC", "USDT", "USD")) and len(c_up) > 4:
        return f"{c_up[:-4]}_{c_up[-4:]}"
    return f"{c_up}_USDC"
