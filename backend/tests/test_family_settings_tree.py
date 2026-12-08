import pytest
from fastapi.testclient import TestClient

from opentradeledger.api.app import create_app
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.subaccounts import family_tree_links
from opentradeledger.security.vault import CredentialVault, ExchangeCredentialRecord


def family(*children, status="current"):
    return {
        "discovery_status": status,
        "accounts": [
            {"uid": uid, "name": "sample"} if isinstance(uid, str) else uid
            for uid in children
        ],
    }


def test_only_unique_verified_relationships_create_branches():
    owners = {"a": "1", "b": "2", "c": "3", "alias": "3", "local": "5"}
    snapshots = {
        "a": family(
            "1",
            "3",
            "4",
            "5",
            "6",
            {"uid": "7", "identity_verified": False},
            {"uid": "8", "discovered": False},
        ),
        "b": family("4", "9"),
    }
    assert family_tree_links(snapshots, owners) == {
        "a": {"5": "local", "6": None},
        "b": {"9": None},
    }
    # A corrupt cycle cannot remove either root from the list.
    assert not any(
        family_tree_links({"a": family("2"), "b": family("1")}, owners).values()
    )


@pytest.mark.parametrize(
    "venue",
    [
        "gate",
        "binance",
        "okx",
        "mexc",
        "bybit",
        "bitget",
        "kucoin",
        "bingx",
        "htx",
        "hyperliquid",
    ],
)
def test_settings_api_links_the_exact_partition_and_masks_unbound_accounts(
    tmp_path, venue
):
    vault, store = CredentialVault(tmp_path), LedgerStore(tmp_path)
    child = venue + "__child"
    # Both child UIDs mask to 639***3535.
    uids = ("6151111598", "6391113535", "6392223535")
    for account_id, uid in [(venue, uids[0]), (child, uids[1])]:
        vault.upsert(
            ExchangeCredentialRecord(
                venue_id=account_id,
                api_key="fixture-" + account_id,
                api_secret="fixture",
                remote_uid=uid,
            )
        )
    store.venue_scope(venue).set_kv(venue + "_subaccounts", family(uids[2], uids[1]))
    client = TestClient(
        create_app(
            data_dir=tmp_path,
            enable_background_sync=False,
            require_auth=False,
            auto_prompt_setup=False,
        )
    )
    platforms = client.get("/api/v1/exchanges").json()["adapters"]
    main = next(a for a in platforms if a["venue_id"] == venue)["accounts"][0]
    remote, linked = main["subaccounts"]["accounts"]
    assert (
        remote["tree_key"] != linked["tree_key"] and "linked_account_id" not in remote
    )
    assert (
        linked["linked_account_id"] == child
        and remote["masked_uid"] == linked["masked_uid"]
    )
    assert all(uid not in str(main) for uid in uids)
