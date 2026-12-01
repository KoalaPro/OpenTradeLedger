from pathlib import Path

import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


def dashboard(tmp_path: Path, transfers: list[dict], *, tickers=None, funding="0"):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("easicoin")
    scope.set_kv("live_bundle", {
        "uid": "sample",
        "futures_balances": [{"coin": "USDT", "equity": "100"}],
        "funding_balances": [{"coin": "USDT", "balance": funding}],
        "tickers": tickers or {},
    })
    scope.upsert_records(
        "transfers", transfers, key_fn=lambda row: row["id"], ts_fn=lambda row: row["time"],
    )
    return LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()


def transfer(transfer_id="one", **fields):
    return {
        "id": transfer_id, "time": 1700000000, "coin": "USDT", "amount": "1",
        "from_wallet": "FUNDING", "to_wallet": "FUTURES", "transfer_status": "1", **fields,
    }


@pytest.mark.parametrize("row", [
    transfer(transfer_status="FAILED"), transfer(transfer_status="0"), transfer(transfer_status=""),
    transfer(from_wallet="SPOT"), transfer(amount="0"), transfer(coin="ETH"),
    transfer(to_wallet="COPY", transfer_status="CANCELLED"),
])
def test_unusable_transfer_preserves_balance_estimate_and_pnl(tmp_path, row):
    before = dashboard(tmp_path, [])
    after = dashboard(tmp_path, [row])
    for report in (after, before):
        card = report["exchanges"][0]
        assert (card["net_principal_usd"], card["net_pnl_usd"]) == (100, 0)
        assert card["net_principal_basis"] == "equity_estimate"
        assert card["net_principal_incomplete"] and report["summary"]["net_principal_incomplete"]


def test_historical_internal_transfer_does_not_use_spot_price(tmp_path):
    row = transfer(coin="ETH", amount="0.1")
    for px in ("2000", "3000"):
        card = dashboard(tmp_path, [row], tickers={"ETHUSDT": px})["exchanges"][0]
        assert (card["net_principal_usd"], card["net_pnl_usd"]) == (100, 0)
        assert card["net_principal_incomplete"]


def test_settled_internal_transfers_are_an_estimate(tmp_path):
    rows = [transfer("first", amount="70"), transfer("second", amount="20"),
            transfer("failed", amount="5", transfer_status="failed")]
    card = dashboard(tmp_path, rows)["exchanges"][0]
    assert (card["net_principal_usd"], card["net_pnl_usd"]) == (90, 10)
    assert card["net_principal_incomplete"] and card["net_principal_basis"] == "internal_transfer_estimate"


def test_explicit_deposit_counts_once_across_internal_wallets(tmp_path):
    rows = [transfer("receive", from_wallet="", to_wallet="FUNDING", type="deposit", amount="120"),
            transfer("move", amount="90")]
    card = dashboard(tmp_path, rows, funding="30")["exchanges"][0]
    assert (card["net_principal_usd"], card["net_pnl_usd"]) == (120, 10)
    assert card["net_principal_basis"] == "observed_transfers"
