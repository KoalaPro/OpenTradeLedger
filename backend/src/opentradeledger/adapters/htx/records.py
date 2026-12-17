from __future__ import annotations

from typing import Any

from opentradeledger.adapters.balance_validation import is_finite_number


class HtxApiError(RuntimeError):
    """Raised when HTX returns an error status/code or HTTP failure."""


def htx_swap_equity(row: dict[str, Any]) -> float:
    for key in ("margin_balance", "margin_available", "margin_static"):
        if key in row and not is_finite_number(row[key]):
            raise HtxApiError("Malformed HTX swap account payload")
    if "margin_balance" in row:
        return float(row["margin_balance"])
    if "margin_static" in row:
        return float(row["margin_static"])
    raise HtxApiError("Malformed HTX swap account payload: missing total equity")


def normalize_htx_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace("-", "_")
    if "_" in s:
        return s
    for q in ("USDT", "USDC", "USD"):
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}_{q}"
    return s


def _margin_account(row: dict[str, Any]) -> str:
    # Pre-v3 snapshots only fetched cross-margin history.
    account = row.get("margin_account")
    if not account and row.get("margin_mode") == "isolated":
        account = row.get("contract_code")
    return str(account or "USDT").upper()


def _scoped_record_key(row: dict[str, Any], native_id: str) -> str:
    contract = normalize_htx_symbol(str(row.get("contract_code") or row.get("symbol") or ""))
    return f"{_margin_account(row)}:{contract}:{native_id}"


def htx_financial_key(row: dict[str, Any]) -> str:
    record_id = row.get("id") or f"{row.get('ts')}_{row.get('type')}_{row.get('amount')}"
    return _scoped_record_key(row, str(record_id))


def _native_match_id(r: dict[str, Any], fallback_idx: int = 0) -> str:
    rid = r.get("id") or r.get("query_id")
    mid = r.get("match_id")
    if rid not in (None, "") and mid not in (None, ""):
        return f"{rid}_{mid}"
    if rid not in (None, ""):
        return str(rid)
    if mid not in (None, ""):
        return str(mid)
    oid = r.get("order_id")
    cd = r.get("create_date") or r.get("ts")
    if oid not in (None, "") or cd not in (None, ""):
        return f"{oid}_{cd}"
    return f"m_{fallback_idx}"


def htx_match_unique_key(row: dict[str, Any], *, fallback_idx: int = 0) -> str:
    return _scoped_record_key(row, _native_match_id(row, fallback_idx))
