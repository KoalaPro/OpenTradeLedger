import pytest

from opentradeledger.adapters.hyperliquid.accounting import _compute_hl_principal


NOW = 1_800_000_000
MASTER = "0x" + "a" * 40
CHILD = "0x" + "b" * 40
OTHER = "0x" + "c" * 40


def test_hl_family_principal_preserves_external_transfers_and_fees():
    changes = [
        {"type": "deposit", "usdc": "100"},
        {"type": "subAccountTransfer", "user": MASTER, "destination": CHILD, "usdc": "60"},
        {"type": "internalTransfer", "user": MASTER, "destination": OTHER, "usdc": "10", "fee": "1"},
    ]
    assert _compute_hl_principal(changes, MASTER) == (89, True, set())
    assert _compute_hl_principal(changes[1:], CHILD) == (0, False, set())


@pytest.mark.asyncio
async def test_hl_parent_has_only_own_verified_children_and_unified_balance():
    from opentradeledger.adapters.hyperliquid.family import fetch_family

    class Client:
        wallet_address = MASTER

        async def request_info(self, req):
            if req["type"] == "userRole":
                return {"role": "user"}
            if req["type"] == "subAccounts":
                return [{"master": MASTER, "subAccountUser": CHILD, "name": "Trading",
                         "clearinghouseState": {"marginSummary": {"accountValue": "95"}},
                         "spotState": {"balances": [{"coin": "USDC", "token": 0, "total": "95"}]}}]
            assert req["user"] == CHILD
            if req["type"] == "userAbstraction":
                return "unifiedAccount"
            if req["type"] == "userVaultEquities":
                return []
            raise AssertionError(req)

        async def get_ledger_updates(self, **kwargs):
            return [{"time": 1001, "hash": "0x111", "delta": {"type": "subAccountTransfer", "usdc": "20",
                     "user": MASTER, "destination": CHILD}},
                    {"time": 1010, "hash": "0x222", "delta": {"type": "internalTransfer", "usdc": "17",
                     "user": MASTER, "destination": OTHER}}]

    snap = await fetch_family(Client(), NOW, {})
    assert snap["discovery_status"] == snap["transfer_status"] == "current"
    [child] = snap["accounts"]
    assert (child["uid"], child["equity_usd"], child["balance_status"]) == (CHILD, "95", "current")
    assert [(r["record_id"], r["uid"], r["direction"]) for r in snap["transfers"]] == [("0x111", CHILD, "to")]


@pytest.mark.asyncio
async def test_hl_child_never_imports_its_siblings():
    from opentradeledger.adapters.hyperliquid.family import fetch_family

    class Client:
        wallet_address = CHILD

        async def request_info(self, req):
            assert req == {"type": "userRole", "user": CHILD}
            return {"role": "subAccount", "data": {"master": MASTER}}

    snap = await fetch_family(Client(), NOW, {})
    assert snap["parent_uid"] == MASTER
    assert snap["account_role"] == "subaccount"
    assert snap["discovery_status"] == "not_applicable"
    assert snap["accounts"] == []


@pytest.mark.asyncio
async def test_bingx_pages_and_source_overlap():
    from opentradeledger.adapters.bingx.family import fetch_family

    class Client:
        async def request_readonly(self, method, path, params):
            assert method == "GET"
            if path.endswith("/list"):
                page = params["page"]
                return {"result": [{"subUid": str(81 + page), "subAccountString": f"sub{page}"}],
                        "pageId": page, "total": 2}
            if path.endswith("/allAccountBalance"):
                page = params["pageIndex"]
                return {"result": [{"subUid": str(81 + page), "accountBalances": [
                    {"accountType": "sopt", "usdtBalance": "13.21"},
                    {"accountType": "USDTMPerp", "usdtBalance": "8.19"}]}], "pageId": page, "total": 2}
            if path.endswith("/assets"):
                return {"balances": [{"asset": "usdc", "free": "13", "locked": "0.21"}]}
            if path.endswith("/transferHistory"):
                uid = str(params["uid"])
                return {"total": 1, "rows": [{"fromUid": "1", "toUid": uid, "tranId": uid,
                     "status": "CONFIRMED", "amount": "13", "asset": "USDC", "timestamp": 1300}]}
            raise AssertionError(path)

    snap = await fetch_family(Client(), NOW, {"parent_uid": "1"})
    assert snap["discovery_status"] == "current" and snap["transfer_status"] == "current"
    assert [a["equity_usd"] for a in snap["accounts"]] == ["21.40", "21.40"]
    assert [r["direction"] for r in snap["transfers"]] == ["to", "to"]
    assert snap["accounts"][0]["balances"] == [{"account_type": "funding", "currency": "USDC", "amount": "13.21"}]


@pytest.mark.asyncio
async def test_htx_parent_spot_transfer_uses_child_account_id_derivatives_use_sub_uid():
    from opentradeledger.adapters.htx.family import fetch_family

    class Client:
        async def spot_get(self, path, params=None, **kwargs):
            if path.endswith("/user-list"):
                return [{"uid": 4}], None
            if path == "/v1/account/accounts/4":
                return [{"id": 91, "type": "spot", "list": [
                    {"currency": "usdt", "type": "trade", "balance": "3"},
                    {"currency": "usdt", "type": "frozen", "balance": "2"}]}]
            if path == "/v1/account/accounts":
                return [{"id": 12, "type": "spot"}]
            if path.endswith("/ledger"):
                return [{"transactId": 123, "accountId": 12, "transactTime": NOW * 1000 - 1,
                         "transactAmt": "-5", "transactType": "transfer", "transferType": "master-transfer-out",
                         "transferer": 12, "transferee": 91, "currency": "usdt"}], None
            raise AssertionError(path)

        async def swap_query(self, path, params):
            if path.endswith("transfer_record"):
                if params.get("margin_account") == "USDT":
                    return {"current_page": 1, "total_page": 1, "transfer_record": [
                        {"id": 321, "ts": NOW * 1000 - 2, "transfer_type": 35, "asset": "USDT",
                         "sub_uid": 4, "amount": "1"}]}
                return {"current_page": 1, "total_page": 0, "transfer_record": []}
            return {"current_page": 1, "total_page": 1, "sub_list": []}

    snap = await fetch_family(Client(), NOW, {"parent_uid": "1", "transfers_through_ms": NOW * 1000 - 5000})
    assert snap["discovery_status"] == "current"
    [child] = snap["accounts"]
    assert (child["uid"], child["equity_usd"]) == ("4", "5")
    assert {(r["uid"], r["direction"], r["amount"]) for r in snap["transfers"]} == {("4", "to", "5"), ("4", "from", "1")}


@pytest.mark.asyncio
async def test_hl_independently_bound_unified_child_uses_own_spot_equity_and_filters_verified_parent(tmp_path):
    import json
    import httpx
    from opentradeledger.adapters.hyperliquid.client import HyperliquidReadOnlyClient
    from opentradeledger.adapters.hyperliquid.sync import sync_hyperliquid_venue
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    def transport(req):
        body = json.loads(req.content)
        assert req.url.path == "/info"
        if "user" in body:
            assert body["user"] == CHILD
        payload = {"userRole": {"role": "subAccount", "data": {"master": MASTER}},
                   "userAbstraction": "unifiedAccount", "allMids": {},
                   "clearinghouseState": {"marginSummary": {"accountValue": "90"}},
                   "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "90", "token": 0}]},
                   "userNonFundingLedgerUpdates": [
                       {"time": 1, "hash": "aaa", "delta": {"type": "internalTransfer", "user": MASTER,
                         "destination": CHILD, "usdc": "90"}},
                       {"time": 2, "hash": "bbb", "delta": {"type": "internalTransfer", "user": OTHER,
                         "destination": CHILD, "usdc": "3"}},
                       {"time": 3, "hash": "ccc", "delta": {"type": "spotTransfer", "user": "0x" + "d" * 40,
                         "destination": CHILD, "token": "USDC", "amount": "15", "usdcValue": "15"}}]}
        return httpx.Response(200, json=payload.get(body["type"], []))

    store = LedgerStore(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = HyperliquidReadOnlyClient(wallet_address=CHILD, client=http)
        outcome = await sync_hyperliquid_venue(client, store, now_s=NOW)
    store.family_peer_uids = {"0x" + "d" * 40}
    venue = build_default_registry().get("hyperliquid").build_venue_ledger(store, journals={}, now_s=NOW)
    assert outcome.equity_usd == 90
    assert venue.exchange_card["net_principal_usd"] == 3
    assert venue.exchange_card["equity_usd"] == 90


@pytest.mark.asyncio
async def test_htx_repeated_derivative_accounts_do_not_inflate_equity():
    from opentradeledger.adapters.htx.family import fetch_family

    class Client:
        async def spot_get(self, path, params=None, **kwargs):
            if path.endswith("/user-list"):
                return [{"uid": 41}], None
            return []

        async def swap_query(self, path, params):
            page = params["page_index"]
            if path.endswith("cross_sub_account_info_list"):
                return {"current_page": page, "total_page": 2, "sub_list": [
                    {"sub_uid": 41, "account_info_list": [
                        {"margin_account": "USDT", "margin_asset": "USDT", "margin_balance": "10"}]}]}
            if path.endswith("transfer_record"):
                return {"current_page": 1, "total_page": 0, "transfer_record": []}
            return {"current_page": 1, "total_page": 0, "sub_list": []}

    snap = await fetch_family(Client(), NOW, {"parent_uid": "1"})
    [child] = snap["accounts"]
    assert child["balance_status"] == "partial"
    assert child["equity_usd"] is None
    assert [row["amount"] for row in child["balances"]] == ["10"]


@pytest.mark.asyncio
async def test_bingx_forbidden_roster_and_child_balance_sources():
    from opentradeledger.adapters.bingx.family import fetch_family

    class Client:
        roster_forbidden = False

        async def request_readonly(self, method, path, params):
            if path.endswith("/list") and not self.roster_forbidden:
                return {"result": [{"subUid": "2"}, {"subUid": "3"}], "total": 2}
            if path.endswith("/allAccountBalance"):
                return {"result": [{"subUid": "2", "accountBalances": []}], "total": 1}
            if path.endswith("/transferHistory") and params["uid"] == "2":
                return {"rows": [], "total": 0}
            raise PermissionError("read denied")

    client = Client()
    snap = await fetch_family(client, NOW, {"parent_uid": "1"})
    assert snap["transfer_status"] == "partial"
    assert [(a["balance_status"], a["equity_usd"]) for a in snap["accounts"]] == [
        ("partial", "0"), ("unavailable", None)]
    client.roster_forbidden = True
    failed = await fetch_family(client, NOW, {"parent_uid": "1"})
    assert failed["discovery_status"] == failed["transfer_status"] == "unavailable"


@pytest.mark.asyncio
async def test_htx_uses_official_sub_uid_usd_valuation_once_for_unpriced_wallet():
    from opentradeledger.adapters.htx.family import fetch_family

    class Client:
        async def spot_get(self, path, params=None, **kwargs):
            if path.endswith("/user-list"):
                return [{"uid": 41}], None
            if path.endswith("/accounts/41"):
                return [{"id": 402, "type": "spot", "list": [
                    {"currency": "USDT", "type": "trade", "balance": "3"},
                    {"currency": "X", "type": "trade", "balance": "7"}]}]
            if path.endswith("asset-valuation"):
                assert params == {"subUid": "41", "accountType": "spot", "valuationCurrency": "USD"}
                return {"balance": "8.5"}
            return []

        async def get_spot_tickers(self):
            return {}

        async def swap_query(self, path, params):
            key = "transfer_record" if path.endswith("transfer_record") else "sub_list"
            return {"current_page": 1, "total_page": 0, key: []}

    [child] = (await fetch_family(Client(), NOW, {"parent_uid": "1"}))["accounts"]
    assert child["balance_status"] == "current"
    assert child["equity_usd"] == "8.5"
