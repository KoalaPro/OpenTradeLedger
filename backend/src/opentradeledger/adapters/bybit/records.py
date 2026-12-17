from __future__ import annotations

from typing import Any

from opentradeledger.adapters.balance_validation import InvalidWalletSnapshot, wallet_rows
from opentradeledger.core.position_rebate_receipts import cash_receipt, unique_cash


def valid_funding_balance(res: Any) -> bool:
    return isinstance(res, dict) and wallet_rows(
        res.get("balance"), names=("coin",), amounts=("walletBalance",), optional=("usdValue",),
    )


def validate_snapshot_funding(snapshot: dict[str, Any]) -> None:
    funding = snapshot.get("funding", {})
    if funding != {} and not valid_funding_balance(funding):
        raise InvalidWalletSnapshot("Invalid funding balance in saved Bybit snapshot")


def _is_bybit_rebate_log(tx: dict[str, Any]) -> bool:
    t = str(tx.get("type") or "").strip().upper()
    return t in {"REBATE", "COMMISSION", "CASHBACK", "FEE_REFUND", "AFFILIATE"} or "REBATE" in t


def bybit_rebate_receipts(tx_logs):
    rows = []
    for tx in tx_logs:
        if not _is_bybit_rebate_log(tx):
            continue
        symbol = str(tx.get("symbol") or "").upper()
        currency = tx.get("currency") or next((c for c in ("USDT", "USDC") if symbol.endswith(c)), "")
        # Affiliate commissions and other wallet-level credits can belong to
        # another trader. Only explicit fee refunds on linear products compete.
        fee_credit = str(tx.get("type") or "").upper() in {"FEE_REFUND", "FEE_REBATE", "REBATE"}
        if not fee_credit or str(tx.get("category") or "linear").lower() != "linear":
            symbol = ""
        value = tx.get("change") if tx.get("change") not in (None, "") else tx.get("cashFlow")
        rows.append(cash_receipt(tx.get("id"), symbol, tx.get("orderId"), currency, value, tx.get("transactionTime")))
    return unique_cash(rows)
