from __future__ import annotations

from typing import Any

from opentradeledger.adapters.balance_validation import is_finite_number


class KucoinApiError(RuntimeError):
    """Raised when KuCoin returns code != '200000' or an HTTP error."""


def kucoin_spot_balance(row: dict[str, Any]) -> float:
    for key in ("balance", "available", "holds"):
        if key in row and not is_finite_number(row[key]):
            raise KucoinApiError("Malformed KuCoin spot accounts payload")
    if "balance" in row:
        return float(row["balance"])
    if "available" in row and "holds" in row:
        return float(row["available"]) + float(row["holds"])
    raise KucoinApiError("Malformed KuCoin spot accounts payload: missing total or its components")


def kucoin_futures_equity(row: dict[str, Any]) -> float:
    for key in ("accountEquity", "marginBalance", "availableBalance"):
        if key in row and not is_finite_number(row[key]):
            raise KucoinApiError("Malformed KuCoin futures overview payload")
    if "accountEquity" in row:
        return float(row["accountEquity"])
    if "marginBalance" in row:
        return float(row["marginBalance"])
    raise KucoinApiError("Malformed KuCoin futures overview payload: missing total equity")


def normalize_kucoin_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace("-", "_")
    if s.startswith("XBT"):
        s = "BTC" + s[3:]
    if s.endswith("USDTM") and len(s) > 5:
        return f"{s[:-5]}_USDT"
    if s.endswith("USDCM") and len(s) > 5:
        return f"{s[:-5]}_USDC"
    if s.endswith("USDM") and len(s) > 4:
        return f"{s[:-4]}_USD"
    if "_" in s:
        return s
    for q in ("USDT", "USDC", "USD"):
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}_{q}"
    return s


def _kucoin_ts_ms(raw: Any) -> int:
    if raw in (None, ""):
        return 0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    if val > 1e15:
        return int(val // 1_000_000)
    if val > 1e10:
        return int(val)
    return int(round(val * 1000.0))


def kucoin_position_unique_key(r: dict[str, Any], *, fallback_idx: int = 0) -> str:
    cid = r.get("closeId") or r.get("id")
    if cid not in (None, ""):
        return str(cid)
    ct = r.get("closeTime") or r.get("closeTimestamp") or r.get("updatedAt")
    ot = r.get("openTime") or r.get("openTimestamp") or r.get("createdAt")
    pid = r.get("positionId") or ""
    sym = r.get("symbol") or ""
    if pid or ct or ot:
        return f"{pid}_{ct}_{ot}_{sym}"
    return f"pos_{sym}_{fallback_idx}"
