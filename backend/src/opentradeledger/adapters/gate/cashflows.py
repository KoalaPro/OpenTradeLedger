"""Identify completed external flows in the Gate spot account book."""

from decimal import Decimal
from typing import Any, Mapping


def is_subaccount_transfer(tp: str, code: str) -> bool:
    return code in {"1401", "150215", "150216", "150217", "150218", "150219"} or tp in {"sub_account_transfer", "subaccount_trf"}


def external_flow_kind(tp: str, code: str, change: Decimal) -> str:
    if is_subaccount_transfer(tp, code):
        return ""
    # Gate's account-book code supersedes the deprecated type on P2P rows.
    if code in {"305", "315"}:
        return "buy" if change > 0 else ""
    if code == "303":
        return "sell" if change < 0 else ""
    if code in {"301", "302", "304", "308", "309", "310", "311", "312", "313", "314", "110106"}:
        return ""
    if tp in ("c2c_om", "c2c_in") and change > 0:
        return "buy"
    if tp == "c2c_out" or (tp == "c2c_om" and change < 0):
        return "sell"
    if tp in ("deposit", "push_rcvd", "pay_in") or (
        code in {"3008", "3020", "3026", "3027", "3028", "3516", "3520"} and change > 0
    ):
        return "in"
    if tp in ("withdraw", "push_dctd", "pay_out") or (code in {"3001", "3019", "3501", "3519"} and change < 0):
        return "out"
    return ""


def book_status_ok(row: Mapping[str, Any]) -> bool:
    raw_st = row.get("status") if row.get("status") not in (None, "") else row.get("state")
    if raw_st in (None, ""):
        return True
    return str(raw_st).strip().lower() not in {
        "cancelled",
        "canceled",
        "cancel",
        "failed",
        "fail",
        "rejected",
        "reject",
        "pending",
    }
