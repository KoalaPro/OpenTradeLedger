from datetime import datetime, timezone

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


def test_receipts_keep_parent_scope_and_filter_by_date_without_changing_totals(tmp_path, monkeypatch):
    store = LedgerStore(tmp_path)
    registry = build_default_registry()
    svc = LedgerService(store, CredentialVault(tmp_path), registry, default_demo_mode=False)
    store.upsert_plugin_snapshot("okx", {"balances": [{"totalEq": "100", "details": []}]})
    adapter = registry.get("okx")
    original = adapter.build_venue_ledger
    before = svc.get_dashboard(force_demo=False)
    receipt = {"recipient_account_id": "okx", "source_basis": "unknown", "amount": "0.00000510",
               "currency": "USDT", "time_ms": int(datetime(2025, 1, 6, tzinfo=timezone.utc).timestamp() * 1000)}

    def read_family(store, account_ids):
        assert account_ids == ["okx"]
        return {"okx": {"test_credited_receipt": receipt}}

    def build(scoped, **kwargs):
        bundle = original(scoped, **kwargs)
        bundle.fee_context["unassigned_rebate_receipts"] = [scoped.family_rebate_context["test_credited_receipt"].copy()]
        return bundle

    monkeypatch.setattr(adapter, "prepare_family_rebate_context", read_family, raising=False)
    monkeypatch.setattr(adapter, "build_venue_ledger", build)
    all_time = svc.get_dashboard(force_demo=False)
    listed, = all_time["unassigned_rebate_receipts"]
    assert listed == {**receipt, "recipient_label": "OKX"}
    assert all_time["summary"] == before["summary"]
    assert svc.get_dashboard(range_key="2025-01", venue_filter="okx")["unassigned_rebate_receipts"] == [listed]
    for filters in ({"range_key": "2025-02"}, {"venue_filter": "gate"}, {"symbol_filter": "ETH_USDT"}):
        assert svc.get_dashboard(**filters)["unassigned_rebate_receipts"] == []
    assert svc.get_dashboard(force_demo=True)["unassigned_rebate_receipts"] == []
