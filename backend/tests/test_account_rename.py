"""Tests for lightweight account renaming (PATCH /api/v1/exchanges/{id}/label) and full-site propagation."""

from __future__ import annotations

from pathlib import Path
import time

from fastapi.testclient import TestClient

from opentradeledger.api.app import create_app
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord


def _seed_gate_partition(store: LedgerStore, venue_id: str, trade_id: str, pnl: str) -> None:
    now_ms = int(time.time() * 1000)
    sc = store.venue_scope(venue_id)
    sc.set_kv(
        "live_bundle",
        {
            "account_detail": {"user_id": 10001 if venue_id == "gate" else 10002},
            "wallet_total": {"total": {"amount": "1200.00"}, "details": {"spot": {"amount": "200.00"}}},
            "unified": {
                "unified_account_total_equity": "1200.00",
                "balances": {
                    "USDT": {"equity": "1000.00", "available": "1000.00"},
                    "ETH": {"equity": "0.1", "available": "0.1"},
                },
            },
            "futures_account": {"available": "1000.00", "total": "1000.00"},
            "spot_tickers": {"ETH_USDT": "2000"},
        },
    )
    sc.upsert_records(
        "gate_position_closes",
        [
            {
                "close_id": trade_id,
                "contract": "ETH_USDT",
                "side": "long",
                "pnl": pnl,
                "pnl_pnl": pnl,
                "pnl_fee": "-1.0",
                "pnl_fund": "0",
                "long_price": "2000",
                "short_price": "2100",
                "max_size": 10,
                "first_open_time": int(now_ms / 1000) - 3600,
                "time": int(now_ms / 1000) - 600,
            }
        ],
        key_fn=lambda r: str(r["close_id"]),
        ts_fn=lambda r: float(r["time"]),
    )


def test_rename_connected_and_archived_accounts_updates_all_dashboard_views(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    vault = CredentialVault(tmp_path)

    primary_masked = vault.upsert(
        ExchangeCredentialRecord(
            venue_id="gate",
            label="Gate",
            api_key="gate-key-1",
            api_secret="gate-sec-1",
            remote_uid="10001",
            account_role="master",
        )
    )
    secondary_masked = vault.upsert(
        ExchangeCredentialRecord(
            venue_id="gate__sub01",
            adapter_id="gate",
            label="Gate",
            api_key="gate-key-2",
            api_secret="gate-sec-2",
            remote_uid="10002",
            account_role="subaccount",
        )
    )
    _seed_gate_partition(store, "gate", "close-1", "100.0")
    _seed_gate_partition(store, "gate__sub01", "close-2", "50.0")
    store.set_meta("demo_mode", False)

    client = TestClient(create_app(data_dir=tmp_path, auto_prompt_setup=False, enable_background_sync=False))

    # Before rename: multiple Gate accounts show Gate #1 / Gate · 子账户 #2 (or default)
    res_rename = client.patch(
        "/api/v1/exchanges/gate/label",
        json={"label": "主力趋势号", "expected_revision": primary_masked["revision"]},
    )
    assert res_rename.status_code == 200
    body = res_rename.json()
    assert body["ok"] is True
    assert body["label"] == "主力趋势号"
    new_rev = body["credential"]["revision"]
    assert new_rev != primary_masked["revision"]

    # Stale revision rejected with 409
    res_conflict = client.patch(
        "/api/v1/exchanges/gate/label",
        json={"label": "冲突名字", "expected_revision": primary_masked["revision"]},
    )
    assert res_conflict.status_code == 409
    assert res_conflict.json()["error_code"] == "CREDENTIAL_EDIT_CONFLICT"

    # Settings exchange list reflects updated label without touching API secret
    ex_resp = client.get("/api/v1/exchanges")
    assert ex_resp.status_code == 200
    gate_adapter = next(a for a in ex_resp.json()["adapters"] if a["venue_id"] == "gate")
    gate_primary = next(a for a in gate_adapter["accounts"] if a["account_id"] == "gate")
    assert gate_primary["label"] == "主力趋势号"
    assert CredentialVault(tmp_path).get_decrypted("gate").api_secret == "gate-sec-1"  # type: ignore[union-attr]

    # Dashboard propagates renamed account across cards, trades, spot, fee matrix, and symbol attribution
    dash = client.get("/api/v1/dashboard?range=all").json()
    ex_card = next(e for e in dash["exchanges"] if e["venue_id"] == "gate")
    assert ex_card["display_name"] == "Gate · 主力趋势号"
    assert ex_card["display_name_zh"] == "Gate · 主力趋势号"

    for tr in [t for t in dash["trades"] if t["venue_id"] == "gate"]:
        assert tr["venue_name"] == "Gate · 主力趋势号"
        assert tr["venue_name_zh"] == "Gate · 主力趋势号"

    for sh in [s for s in dash.get("spot_holdings", []) if s["venue_id"] == "gate"]:
        assert sh["venue_name"] == "Gate · 主力趋势号"
        assert sh["venue_name_zh"] == "Gate · 主力趋势号"

    for sw in [s for s in dash.get("spot_wallet_balances", []) if s["venue_id"] == "gate"]:
        assert sw["venue_name"] == "Gate · 主力趋势号"
        assert sw["venue_name_zh"] == "Gate · 主力趋势号"

    fee_row = next(r for r in dash["fee_matrix"] if r["venue_id"] == "gate")
    assert fee_row["display_name"] == "Gate · 主力趋势号"
    assert fee_row["display_name_zh"] == "Gate · 主力趋势号"

    # Clear custom label restores default numbering
    res_clear = client.patch(
        "/api/v1/exchanges/gate/label",
        json={"label": "   ", "expected_revision": new_rev},
    )
    assert res_clear.status_code == 200
    assert res_clear.json()["label"] == ""
    dash_default = client.get("/api/v1/dashboard?range=all").json()
    ex_default = next(e for e in dash_default["exchanges"] if e["venue_id"] == "gate")
    assert ex_default["display_name"] == "Gate #1"

    # Archived account can also be renamed
    del_resp = client.delete(
        f"/api/v1/exchanges/gate__sub01?keep_data=true&expected_revision={secondary_masked['revision']}"
    )
    assert del_resp.status_code == 200
    arch_rename = client.patch(
        "/api/v1/exchanges/gate__sub01/label",
        json={"label": "归档老号", "expected_revision": "absent"},
    )
    assert arch_rename.status_code == 200
    assert arch_rename.json()["label"] == "归档老号"

    # Nonexistent account returns 404
    missing = client.patch("/api/v1/exchanges/bybit/label", json={"label": "不存在"})
    assert missing.status_code == 404
