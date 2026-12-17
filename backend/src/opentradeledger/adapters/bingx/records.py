from __future__ import annotations

import math
from typing import Any


class BingxApiError(RuntimeError):
    """Raised when BingX OpenAPI returns code != 0 or an HTTP error."""


def bingx_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return None
    try:
        number = float(val)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def bingx_spot_quantity(row: dict[str, Any]) -> float:
    for key in ("free", "locked", "balance"):
        if key in row and bingx_number(row[key]) is None:
            raise BingxApiError("Malformed BingX spot balance payload")
    if "balance" in row:
        return float(row["balance"])
    if "free" in row and "locked" in row:
        return float(row["free"]) + float(row["locked"])
    raise BingxApiError("Malformed BingX spot balance payload: missing total or its components")


def normalize_bingx_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace("-", "_")
    if "_" in s:
        return s
    for q in ("USDT", "USDC", "USD"):
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}_{q}"
    return s
