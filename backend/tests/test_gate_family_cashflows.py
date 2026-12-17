from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from opentradeledger.adapters.gate.sync import sync_gate_venue
from opentradeledger.adapters.transfer_valuation import PRICE_KEY
from opentradeledger.api.app import create_app
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord
from test_gate_subaccount_sync import (
    CHILD,
    NOW,
    PARENT,
    Exchange,
    make_client,
    transfer,
)

T = 1_795_000_000


def seed(store, vault, account, uid, role, equity, rows):
    vault.upsert(ExchangeCredentialRecord(venue_id=account, remote_uid=uid, account_role=role,
                                        api_key="key" + uid, api_secret="secret"))
    scope = store.venue_scope(account)
    scope.set_kv("account_uid", uid)
    scope.set_kv("spot_window_backfill_v3", True)
    scope.set_kv("live_bundle", {"wallet_total": {"total": {"amount": str(equity)}}})
    scope.upsert_records("spot_account_book", [
        {"id": str(i), "time": T, "currency": "USDT", "change": amount, "type": kind, "code": code}
        for i, (kind, code, amount) in enumerate(rows)
    ], key_fn=lambda row: row["id"], ts_fn=lambda row: T)
    return scope


def dashboard(path):
    with TestClient(create_app(data_dir=path, enable_background_sync=False, require_auth=False,
                               auto_prompt_setup=False)) as client:
        return client.get("/api/v1/dashboard").json()


def test_one_futures_transfer_on_both_sides_preserves_equal_external_deposit(tmp_path):
    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    parent = seed(store, vault, "gate", PARENT, "master", "0",
                  [("deposit", "110", "10"), ("subaccount_trf", "1401", "-10")])
    seed(store, vault, "gate__child", CHILD, "subaccount", "9.99497",
         [("deposit", "150219", "10"), ("withdraw", "150218", "-10")])
    parent.set_kv("gate_subaccounts", {"transfer_status": "current", "transfers_from_ms": (T - 10) * 1000,
                                        "transfers_through_ms": (T + 10) * 1000})
    receipt = {"record_id": "economic", "uid": CHILD, "time_ms": T * 1000, "status": "success",
               "amount": "10", "currency": "USDT", "direction": "to", "account_type": "futures"}
    for _ in range(2):
        parent.upsert_records("gate_subaccount_transfers", [receipt], key_fn=lambda r: r["record_id"], ts_fn=lambda r: T)
    result = dashboard(tmp_path)
    cards = {r["venue_id"]: r for r in result["exchanges"]}
    assert cards["gate"]["net_principal_usd"] == 10
    assert cards["gate"]["net_pnl_usd"] == 0
    assert cards["gate__child"]["net_principal_usd"] == 0
    assert cards["gate__child"]["net_pnl_usd"] == -.01
    assert result["summary"]["whole_net_pnl_usd"] == -.01
    assert result["summary"]["range_whole_net_pnl_usd"] == -.01


def test_non_stablecoin_receipts_use_the_same_historical_price_in_both_accounts(tmp_path):
    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    parent = seed(store, vault, "gate", PARENT, "master", "80", [("deposit", "110", "100")])
    seed(store, vault, "gate__child", CHILD, "subaccount", "20", [])
    minute = T // 60 * 60_000 - 60_000
    parent.set_kv(PRICE_KEY, {f"ETH:{minute}": "3000", f"ETH:{minute + 60_000}": "2000"})
    receipts = [
        {"record_id": "to-child", "uid": CHILD, "time_ms": T * 1000, "amount": ".01", "direction": "to"},
        {"record_id": "to-parent", "uid": CHILD, "time_ms": (T + 60) * 1000, "amount": ".005", "direction": "from"},
        {"record_id": "pending", "uid": CHILD, "time_ms": T * 1000, "amount": ".02", "direction": "to", "status": "pending"},
    ]
    parent.upsert_records("gate_subaccount_transfers", [{**row, "currency": "ETH"} for row in receipts],
                          key_fn=lambda row: row["record_id"], ts_fn=lambda row: row["time_ms"] / 1000)
    result = dashboard(tmp_path)
    assert {r["venue_id"]: r["net_pnl_usd"] for r in result["exchanges"]} == {"gate": 0, "gate__child": 0}
    assert result["summary"]["whole_net_pnl_known"]


def test_unpriced_internal_receipt_cannot_turn_futures_deposit_or_token_balance_into_pnl(tmp_path):
    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    parent = seed(store, vault, "gate", PARENT, "master", "0", [])
    child = seed(store, vault, "gate__child", CHILD, "subaccount", "30", [])
    child.set_kv("live_bundle", {
        "wallet_total": {"total": {"amount": "30"}},
        "unified": {"total_equity_usd": "30", "balances": {"USDT": {"equity": "0"}}},
        "futures_account": {"history": {"dnw": "30"}},
    })
    parent.upsert_records("gate_subaccount_transfers", [{
        "record_id": "unpriced", "uid": CHILD, "time_ms": T * 1000,
        "amount": ".01", "direction": "to", "currency": "ETH",
    }], key_fn=lambda row: row["record_id"], ts_fn=lambda row: T)
    result = dashboard(tmp_path)
    card = next(r for r in result["exchanges"] if r["venue_id"] == "gate__child")
    assert card["net_principal_incomplete"] and card["net_principal_unpriced_assets"] == ["ETH"]
    assert card["net_pnl_usd"] == 0


def test_child_without_parent_receipts_does_not_report_wallet_funding_as_profit(tmp_path):
    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    scope = seed(store, vault, "gate", CHILD, "subaccount", "9.99497",
                 [("subaccount_trf", "", "10"), ("withdraw", "150218", "-10")])
    scope.set_kv("live_bundle", {"wallet_total": {"total": {"amount": "9.99497"}},
                                 "futures_account": {"history": {"dnw": "10"}}})
    result = dashboard(tmp_path)
    card, = result["exchanges"]
    assert card["net_principal_incomplete"]
    assert abs(card["net_pnl_usd"]) < .1
    assert abs(result["summary"]["range_whole_net_pnl_usd"]) < .1


@pytest.mark.asyncio
async def test_authenticated_transfer_receipt_gets_its_historical_minute_price(tmp_path):
    ex = Exchange()
    ex.transfers = [transfer(t=T, currency="ETH", amount=".01", sub_account_type="futures")]
    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(ex)) as http:
        client = make_client(http)
        client.fetch_transfer_close = AsyncMock(return_value="3000")
        await sync_gate_venue(client, store, force_full=True, now_s=NOW)
        minute = T // 60 * 60_000 - 60_000
        assert store.venue_scope("gate").get_kv(PRICE_KEY, {})[f"ETH:{minute}"] == "3000"


def test_unreadable_family_evidence_isolated_without_assuming_zero_internal_transfers(tmp_path, monkeypatch):
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.ledger_service import LedgerService

    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    seed(store, vault, "gate", PARENT, "master", "100", [])
    seed(store, vault, "gate__child", CHILD, "subaccount", "10", [])
    store.upsert_plugin_snapshot("okx", {"balances": [{"totalEq": "75", "details": []}]})
    registry = build_default_registry()
    ledger = LedgerService(store, vault, registry)
    seen = {}

    def unreadable(_store, identities):
        seen.update(identities)
        raise ValueError("synthetic malformed transfer receipt")

    monkeypatch.setattr(registry.get("gate"), "prepare_family_capital_context", unreadable)
    result = ledger.get_dashboard()
    assert seen == {"gate": (PARENT, "master"), "gate__child": (CHILD, "subaccount")}
    assert [card["venue_id"] for card in result["exchanges"]] == ["okx"]
    assert result["summary"]["total_equity_usd"] == 75
    assert result["summary"]["net_principal_incomplete"]
    assert {w["venue_id"] for w in result["warnings"]} >= {"gate", "gate__child"}
