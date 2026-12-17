from __future__ import annotations

from functools import partial
from typing import Any

from opentradeledger.adapters.balance_validation import InvalidWalletSnapshot, wallet_rows
from opentradeledger.adapters.okx.contracts import (
    positive_number,
)
from opentradeledger.core.position_rebate_receipts import cash_receipt, unique_cash


def fill_key(row: dict) -> str:
    if row.get("billId"):
        return str(row["billId"])
    trade = row.get("tradeId") or (row.get("ordId"), row.get("ts"))
    return str((row.get("instId"), trade))


valid_funding_balances = partial(wallet_rows, names=("ccy",), amounts=("bal",))


def validate_snapshot_funding(snapshot: dict[str, Any]) -> None:
    funding = snapshot.get("funding", [])
    if not valid_funding_balances(funding):
        raise InvalidWalletSnapshot("Invalid funding balance in saved OKX snapshot")


def okx_fill_credit_ids(fills: list[dict[str, Any]]) -> set[str]:
    return {str(fill["billId"]) for fill in fills if fill.get("billId") and positive_number(fill.get("fee"))}


def is_okx_trading_rebate(b: dict[str, Any]) -> bool:
    b_type = str(b.get("type") or "").strip()
    sub_type = str(b.get("subType") or "").strip().lower()
    return (
        # Older plugin snapshots explicitly represented a commission with this
        # pair. In the trading account, subtypes 173/174 alone are funding.
        (b_type == "15" and sub_type == "173")
        or "rebate" in sub_type
        or "commission" in sub_type
    )


def okx_rebate_receipts(bills, fills):
    embedded = okx_fill_credit_ids(fills)
    rows = []
    for bill in bills:
        if not is_okx_trading_rebate(bill) or str(bill.get("billId") or "") in embedded:
            continue
        symbol = str(bill.get("instId") or "").upper()
        # Old linear swap archives omitted the bill currency.
        parts = symbol.split("-")
        currency = bill.get("ccy") or (parts[1] if len(parts) == 3 and parts[1] in {"USDT", "USDC"} else "")
        rows.append(cash_receipt(bill.get("billId"), symbol, bill.get("ordId"), currency,
                                 bill.get("balChg"), bill.get("ts")))
    return unique_cash(rows)


def okx_funding_rebate_receipts(bills, excluded):
    return unique_cash(
        cash_receipt(b.get("billId"), "", "", b.get("ccy"), b.get("balChg"), b.get("ts"))
        for b in bills if str(b.get("type")) in {"68", "173", "299", "300"}
        and str(b.get("billId")) not in excluded
    )
