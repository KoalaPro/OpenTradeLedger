from importlib import import_module
from importlib.util import find_spec
from decimal import Decimal

import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_798_000_000
TS = NOW * 1000 - 5000
PRE = {"parent_uid": "77", "account_role": "master"}


class Fixture:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def get(self, path, params=None):
        params = dict(params or {})
        self.calls.append((path, params))
        return self.respond(path, params)

    async def request_readonly(self, method, path, params=None):
        assert method == "GET"
        return await self.get(path, params)


async def fetch(venue, client, previous=None):
    path = f"opentradeledger.adapters.{venue}.family"
    assert find_spec(path), f"{venue} family reader missing"
    return await import_module(path).fetch_family(client, NOW, PRE if previous is None else previous)


@pytest.mark.asyncio
async def test_bitget_modes_and_paginated_direct_two_way_history():
    def respond(path, p):
        if path.endswith("/sub-list"):
            idx = "20" if p.get("cursor") else "10"
            return {"list": [{"subUid": idx, "username": "bot", "type": "normal", "accountMode": "UNIFIED"}],
                    "hasNext": idx == "10", "cursor": idx}
        if path.endswith("/sub-unified-assets"):
            return [{"subUid": "10", "assets": [{"coin": "ETH", "equity": "0.25", "usdValue": "500"}]}]
        if path.endswith("/sub-transfer-record"):
            outgoing = {"transferId": "a", "coin": "ETH", "amount": "1", "status": "Successful",
                        "createdTime": TS, "fromUserId": "77", "toUserId": "10"}
            if p['role'] == 'receiver':
                return {"list": [dict(outgoing, transferId="b", fromUserId="20", toUserId="77"),
                                 dict(outgoing, transferId="s", fromUserId="20"),
                                 dict(outgoing, transferId="p", status="Processing")], "cursor": ""}
            return {"list": [outgoing], "cursor": "" if p.get("cursor") else "next"}
        raise AssertionError(path)

    got = await fetch("bitget", Fixture(respond))
    assert got["discovery_status"] == got["transfer_status"] == "current"
    first, second = got["accounts"]
    assert first["balances"][0]["amount"] == "0.25" and "UNIFIED" in first["balance_scope"]
    assert second["equity_usd"] is None
    assert {(r["record_id"], r["direction"]) for r in got["transfers"]} == {("a","to"), ("b","from")}


@pytest.mark.asyncio
async def test_bybit_native_members_detail_keeps_denied_products_separate_and_skips_siblings():
    def respond(path,p):
        if path.endswith("total-members-assets"):
            return {"stat":0, "list":[{"uid":77,"isM":True,"stat":0,"origb":"10000"},
                {"uid":10,"type":1,"stat":0,"origb":"12","items":[]},
                {"uid":20,"type":1,"stat":3,"origb":"0","items":[]},
                {"uid":30,"type":4,"stat":0,"origb":"321","items":[]}]}
        if path.endswith("asset-overview"):
            if p["memberId"] == "20":
                raise RuntimeError("denied")
            return {"totalEquity":"12","list":[{"accountType":"UnifiedTradingAccount",
                "categories":[{"category":"crypto","coinDetail":[{"coin":"ETH","equity":".006"}]}]}]}
        if path.endswith("universal-transfer-list"):
            assert p['endTime'] - p['startTime'] <= 7*86400000
            row = {"transferId":"r","coin":"USDT","amount":"2","fromMemberId":"10","toMemberId":"77",
                   "status":"SUCCESS","timestamp":TS}
            return {"list": ([row,dict(row,transferId="q",toMemberId="20")] if p["startTime"] <= TS <= p["endTime"] else []),
                    "nextPageCursor": "" if p.get("cursor") or p["endTime"] < TS else "next"}
        raise AssertionError(path)

    got=await fetch("bybit",Fixture(respond))
    assert [a["uid"] for a in got["accounts"]] == ["10","20"]
    first, second=got["accounts"]
    assert Decimal(first["equity_usd"]) == 12 and first["balances"][0]["currency"] == "ETH"
    assert second["equity_usd"] is None and second["balance_status"] != "current"
    assert [(r["record_id"],r["uid"]) for r in got["transfers"]] == [("r","10")]


@pytest.mark.asyncio
async def test_kucoin_paged_discovery_uses_equity_and_leaves_unsigned_ledger_unattributed():
    def respond(path,p):
        if path.endswith("sub-account-list"):
            i = p["currentPage"]
            return {"currentPage": i,"totalPage":2,"items":[{"uid":i*10, "type":0,"subName":f"Child {i}", "userId":f"id{i}"}]}
        if path.endswith("sub-account/balance"):
            if p["uid"] == "20":
                raise RuntimeError("denied")
            return {"userList":[{"uid":10,"accounts":[{"accountType":"FUTURES","currencies":[
                {"currency":"USDT","balance":"12","equity":"9"}]}]}]}
        if path.endswith("accounts/ledgers"):
            items = ([{"id":"r","bizType":"SUB_TRANSFER","amount":"8","currency":"USDT","createdAt":TS,
                       "direction":"out","context":""}] if p["startAt"] <= TS <= p["endAt"] else [])
            return {"currentPage":1,"totalPage":1,"totalNum":len(items),"items":items}
        raise AssertionError(path)

    got=await fetch("kucoin",Fixture(respond))
    assert got["discovery_status"]=="current"
    first,second=got["accounts"]
    assert first["uid"]=="10" and first["aliases"] == ["id1"] and Decimal(first["equity_usd"])==9
    assert second["balance_status"]=="unavailable" and second["equity_usd"] is None
    assert got["transfer_status"]=="partial" and got["transfers"]==[] and got["unattributed_transfer_count"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("venue",["bitget","bybit","kucoin"])
async def test_read_denial_and_known_child_cannot_fabricate_clean_empty_family(venue):
    def deny(path, p):
        raise RuntimeError("access denied")
    c = Fixture(deny)
    assert (await fetch(venue,c,{"account_role":"subaccount"}))["discovery_status"]=="not_applicable"
    assert c.calls==[]
    result=await fetch(venue,c)
    assert result["discovery_status"] == result["transfer_status"] == "unavailable"
    assert result["accounts"]==[] and "transfers_through_ms" not in result


def test_bitget_parent_with_family_evidence_cannot_estimate_parent_principal_from_equity(tmp_path):
    store=LedgerStore(tmp_path)
    scope=store.venue_scope("bitget")
    scope.set_kv("live_bundle",{"account_mode":"UTA","uta_assets":{"accountEquity":"50"}})
    scope.set_kv("bitget_subaccounts",{"accounts":[{"uid":"10"}]})
    card=build_default_registry().get("bitget").build_venue_ledger(store, journals={},now_s=NOW).exchange_card
    assert card["net_principal_usd"] == 0 and card["net_principal_incomplete"] is True
    assert card["net_principal_basis"] != "equity_estimate"


def test_bybit_offchain_family_uids_are_ineligible_as_external_but_unrelated_uid_is_external(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bybit")
    scope.set_kv("bybit_subaccounts", {"accounts": [{"uid":"10"}]})
    rows = [{"status":2, "amount":"30", "coin":"USDT", "createdTime":TS, "fromMemberId":uid} for uid in ("10","123")]
    scope.set_kv("snapshot",{"wallet":{"list":[{"totalEquity":"100","coin":[]}]}, "internal_deposits":rows,
        "withdrawals":[{"status":"success","amount":"10","coin":"USDT","withdrawType":1,"toAddress":"10","createTime":TS}]})
    card = build_default_registry().get("bybit").build_venue_ledger(store,journals={},now_s=NOW).exchange_card
    assert card["net_principal_usd"]==30


def test_bitget_internal_deposit_and_withdrawal_match_only_family_uid(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bitget")
    scope.set_kv("bitget_subaccounts", {"accounts":[{"uid":"10"}]})
    scope.set_kv("live_bundle",{"account_mode":"UTA","uta_assets":{"accountEquity":"100"}})
    deposit = {"_source":"v3_deposit","dest":"internal_transfer","coin":"USDT","amount":"25","status":"success","createdTime":TS}
    bills = [dict(deposit, fromAddress="10"), dict(deposit, fromAddress="22"),
             dict(deposit, _source="v3_withdraw", amount="10", toAddress="10")]
    scope.upsert_records("bills",bills,key_fn=lambda r,i: str(i),ts_fn=lambda r:TS)
    card = build_default_registry().get("bitget").build_venue_ledger(store,journals={},now_s=NOW).exchange_card
    assert card["net_principal_usd"]==25


@pytest.mark.asyncio
async def test_bitget_classic_fallback_keeps_partial_coverage_and_recovers_both_transfer_roles(monkeypatch):
    async def no_wait(seconds):
        pass
    monkeypatch.setattr("asyncio.sleep",no_wait)
    def respond(path,p):
        if path.endswith("/sub-list") or path.endswith("/sub-transfer-record"):
            raise RuntimeError("no UTA permission")
        if path.endswith("virtual-subaccount-list"):
            return {"endId":"10", "subAccountList":[{"subAccountUid":"10","label":"desk"}]}
        if path.endswith("/subaccount-assets"):
            return [{"id":"1","userId":"10","assetsList":[{"coin":"USDT","available":"1","frozen":"2","locked":"3"}]}]
        if path.endswith("/sub-account-assets"):
            if p["productType"] == "COIN-FUTURES":
                raise RuntimeError("denied")
            return [{"userId":"10","assetList":[{"marginCoin":"USDT", "accountEquity":"5"}]}]
        if path.endswith("/sub-main-trans-record"):
            return [{"fromUserId":"10","toUserId":"77","transferId":"old","newTransferId":"new","ts":TS,
                     "size":"1","coin":"USDT","status":"Successful"}]
        raise AssertionError(path)
    out = await fetch("bitget",Fixture(respond))
    assert out["discovery_status"] == out["transfer_status"] == "partial"
    a = out["accounts"][0]
    assert a["uid"] == "10" and a["balances"][0]["amount"]=="6"
    assert set(a["balance_scope"]) == {"SPOT","USDT-FUTURES","USDC-FUTURES"} and a["equity_usd"] is None
    assert [t["record_id"] for t in out["transfers"]] == ["new"]


@pytest.mark.asyncio
async def test_kucoin_denied_or_broken_wallet_preserves_sibling_product_balances():
    def respond(path,p):
        if path.endswith("sub-account-list"):
            return {"items":[{"uid":10,"type":0}],"currentPage":1,"totalPage":1}
        if path.endswith("sub-account/balance"):
            return {"userList":[{"uid":10,"accounts":[
                {"accountType":"SPOT","currencies":[{"currency":"USDT","balance":"7"}]},
                {"accountType":"FUTURES","currencies":[{"currency":"USDT","equity":"NaN"}]}]}]}
        if path.endswith("accounts/ledgers"):
            raise RuntimeError("denied")
        raise AssertionError(path)
    account=(await fetch("kucoin",Fixture(respond)))["accounts"][0]
    assert account["balances"] == [{"account_type":"SPOT","currency":"USDT","amount":"7"}]
    assert account["balance_status"]=="partial" and account["equity_usd"] is None


@pytest.mark.asyncio
async def test_bybit_upgrades_onchain_only_archive_to_both_withdrawal_types():
    from unittest.mock import AsyncMock
    from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
    from opentradeledger.adapters.bybit.sync import HISTORY_MARKERS

    client = BybitReadOnlyClient(api_key="fixture", api_secret="fixture")
    client._paginate_30d_windows = AsyncMock(return_value=[])
    await client.get_withdrawals()
    assert client._paginate_30d_windows.await_args.args[1].get("withdrawType") == 2
    assert HISTORY_MARKERS["withdrawals"] != "_withdrawals_backfilled_v1"


def test_kucoin_station_withdrawal_to_verified_member_does_not_count_as_external(tmp_path):
    store = LedgerStore(tmp_path)
    store.family_peer_uids = {"77"}
    scope = store.venue_scope("kucoin")
    scope.set_kv("snapshot", {"withdrawals":[
        {"status":"SUCCESS","isInner":True,"address":"77","chain":"","amount":"9","currency":"USDT"},
        {"status":"SUCCESS","isInner":True,"address":"99","chain":"","amount":"4","currency":"USDT"},
        {"status":"SUCCESS","isInner":False,"address":"77","chain":"trx","amount":"2","currency":"USDT"}]})
    card = build_default_registry().get("kucoin").build_venue_ledger(store,journals={},now_s=NOW).exchange_card
    assert card["net_principal_usd"] == -6
