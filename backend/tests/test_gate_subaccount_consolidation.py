from fastapi.testclient import TestClient
import pytest

from opentradeledger.api.app import create_app
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord
from opentradeledger.adapters.gate.cashflows import external_flow_kind
from decimal import Decimal


@pytest.mark.parametrize(
    "code", ["1401", "150215", "150216", "150217", "150218", "150219"]
)
def test_internal_codes_override_legacy_deposit_and_withdraw(code):
    assert external_flow_kind("deposit", code, Decimal(3)) == ""
    assert external_flow_kind("withdraw", code, Decimal(-3)) == ""


def test_child_connected_later_changes_source_only(tmp_path):
    store, vault = LedgerStore(tmp_path), CredentialVault(tmp_path)
    parent_uid, child_uid = "7011111111", "8022222222"
    t = 1796300000

    def seed(account, uid, role, equity, flows):
        vault.upsert(
            ExchangeCredentialRecord(
                venue_id=account,
                remote_uid=uid,
                account_role=role,
                api_key="key" + uid,
                api_secret="secret",
            )
        )
        scope = store.venue_scope(account)
        scope.set_kv("account_uid", uid)
        scope.set_kv("spot_window_backfill_v3", True)
        scope.set_kv(
            "live_bundle",
            {
                "wallet_total": {"total": {"amount": str(equity)}},
                "account_detail": {"user_id": uid},
            },
        )
        scope.upsert_records(
            "spot_account_book",
            [
                {
                    "id": str(i),
                    "time": t,
                    "currency": "USDT",
                    "change": change,
                    "type": kind,
                    "code": code,
                }
                for i, (change, kind, code) in enumerate(flows)
            ],
            key_fn=lambda r: r["id"],
            ts_fn=lambda r: t,
        )
        return scope

    p = seed(
        "gate",
        parent_uid,
        "master",
        70,
        [("100", "deposit", "110"), ("-30", "withdraw", "1401")],
    )
    p.set_kv(
        "gate_subaccounts",
        {
            "discovery_status": "current",
            "transfer_status": "current",
            "discovery_asof_ms": t * 1000,
            "accounts": [
                {
                    "uid": child_uid,
                    "name": "Child",
                    "discovered": True,
                    "balance_status": "current",
                    "balance_asof_ms": t * 1000,
                    "equity_usd": "30",
                    "balances": [
                        {"account_type": "spot", "currency": "USDT", "amount": "30"}
                    ],
                }
            ],
        },
    )
    p.upsert_records(
        "gate_subaccount_transfers",
        [
            {
                "uid": child_uid,
                "record_id": "abc",
                "time_ms": t * 1000,
                "currency": "USDT",
                "amount": "30",
                "direction": "to",
            }
        ],
        key_fn=lambda r: r["record_id"],
        ts_fn=lambda r: t,
    )
    p.upsert_records(
        "gate_subaccount_transfers",
        [
            {
                "uid": child_uid,
                "record_id": "pending",
                "time_ms": t * 1000,
                "currency": "USDT",
                "amount": "3",
                "direction": "from",
                "status": "pending",
            }
        ],
        key_fn=lambda row: row["record_id"],
        ts_fn=lambda row: t,
    )
    client = TestClient(
        create_app(
            data_dir=tmp_path,
            enable_background_sync=False,
            require_auth=False,
            auto_prompt_setup=False,
        )
    )

    def check(connected):
        summary = client.get("/api/v1/dashboard").json()["summary"]
        assert (
            summary["total_equity_usd"],
            summary["net_principal_usd"],
            summary["whole_net_pnl_usd"],
        ) == (100, 100, 0)
        gate = next(
            v
            for v in client.get("/api/v1/exchanges").json()["adapters"]
            if v["venue_id"] == "gate"
        )
        view = next(a for a in gate["accounts"] if a["account_id"] == "gate")[
            "gate_subaccounts"
        ]
        assert view["status"] == "ok" and child_uid not in str(view)
        (child,) = view["accounts"]
        assert (
            child["connected"] is connected and child["balances"][0]["amount"] == "30"
        )
        assert [r["record_id"] for r in child["transfers"]] == ["abc"]

    check(False)
    seed("gate__abcdef12", child_uid, "subaccount", 30, [("30", "deposit", "150215")])
    check(True)
