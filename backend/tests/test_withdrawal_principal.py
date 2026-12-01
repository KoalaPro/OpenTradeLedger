import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


def save(store, venue, stream, rows):
    store.venue_scope(venue).upsert_records(
        stream, rows, key_fn=lambda r: r["orderId"], ts_fn=lambda r: 1_700_000_000_000,
    )


@pytest.mark.parametrize("sender", ["mexc", "bitget"])
def test_wallet_fee_is_a_cost_after_transferring_to_another_account(tmp_path, sender):
    store = LedgerStore(tmp_path)
    debit, fee, received = "75", "0.15", "74.85"
    deposit = {"orderId": "opening", "coin": "USDT"}
    withdraw = {"orderId": "transfer-out", "coin": "USDT"}
    credit = {"orderId": "transfer-in", "coin": "USDT"}
    if sender == "mexc":
        save(store, "mexc", "transfers", [
            dict(deposit, _source="spot_deposit", amount=debit, status=5),
            dict(withdraw, _source="spot_withdraw", amount=debit, transactionFee=fee, status=7),
        ])
        save(store, "bitget", "bills", [dict(credit, _source="v3_deposit", size=received, status="success")])
        store.venue_scope("bitget").set_kv("live_bundle", {"funding_assets": [{"coin": "USDT", "balance": received}]})
    else:
        save(store, "bitget", "bills", [
            dict(deposit, _source="v3_deposit", size=debit, status="success"),
            dict(withdraw, _source="v3_withdraw", size=debit, fee="-0.15", status="success"),
        ])
        save(store, "mexc", "transfers", [dict(credit, _source="spot_deposit", amount=received, status=5)])
        store.venue_scope("mexc").set_kv("live_bundle", {"spot_balances": [{"asset": "USDT", "free": received}]})
    svc = LedgerService(store, CredentialVault(tmp_path), build_default_registry())
    summary = svc.get_dashboard()["summary"]
    assert summary["net_principal_usd"] == 75
    assert summary["total_equity_usd"] == 74.85
    assert summary["whole_net_pnl_usd"] == -0.15


@pytest.mark.parametrize(("venue", "row"), [
    ("mexc", {"amount": "25", "transactionFee": "0.1", "feeCurrency": "MX"}),
    ("bitget", {"size": "25", "fee": "-0.1", "feeCoin": "BGB"}),
    ("mexc", {"amount": "25"}),
    ("bitget", {"size": "25"}),
    ("bitget", {"amount": "25", "fee": "-0.1"}),  # legacy amount, no gross size
])
def test_withdrawal_keeps_quantity_without_an_included_same_coin_fee(tmp_path, venue, row):
    store = LedgerStore(tmp_path)
    if venue == "mexc":
        save(store, venue, "transfers", [dict(row, orderId="withdraw", coin="USDT", _source="spot_withdraw", status=7)])
    else:
        save(store, venue, "bills", [dict(row, orderId="withdraw", coin="USDT", _source="v3_withdraw", status="success")])
    card = build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=1_700_000_000).exchange_card
    assert card["net_principal_usd"] == -25


@pytest.mark.parametrize("native", [True, False])
def test_bitget_rebate_without_a_matching_trade_keeps_account_in_dashboard(tmp_path, native):
    store = LedgerStore(tmp_path)
    transfer = ({"_source": "v3_deposit", "size": "60"} if native
                else {"_source": "spot_bill", "businessType": "deposit", "amount": "60"})
    save(store, "bitget", "bills", [
        dict(transfer, orderId="deposit", coin="USDT"),
        {"orderId": "rebate", "businessType": "rebate", "amount": "1", "coin": "USDT", "ts": 1_700_000_000_000},
    ])
    store.venue_scope("bitget").set_kv("live_bundle", {"uid": "sample", "funding_assets": [{"coin": "USDT", "balance": "61"}]})
    d = LedgerService(store, CredentialVault(tmp_path), build_default_registry()).get_dashboard()
    assert [r["venue_id"] for r in d["exchanges"]] == ["bitget"]
    assert d["summary"]["net_principal_usd"] == 60
    assert d["summary"]["whole_net_pnl_usd"] == 1
