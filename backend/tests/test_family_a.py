"""Ordinary sub-account read contracts; all fixtures use exchange field names."""
from decimal import Decimal

import pytest

from opentradeledger.adapters.binance import family as bn
from opentradeledger.adapters.mexc import family as mx
from opentradeledger.adapters.okx import family as ok

NOW = 1_798_000_000
TS = NOW * 1000 - 5000
PRE = {"parent_uid": "77", "account_role": "master"}


class Exchange:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def raw_get(self, path, params=(), *, signed=True):
        self.calls.append((path, dict(params)))
        return self.respond(path, dict(params))

    async def request_readonly(self, method, path, params=None):
        assert method == "GET"
        return await self.raw_get(path, params or {})

    async def spot_request(self, method, path, params=(), *, signed=True):
        assert method == "GET"
        return await self.raw_get(path, params, signed=signed)


def test_binance_futures_margin_transfers_do_not_establish_external_principal(tmp_path):
    from opentradeledger.adapters.binance.accounting import build_binance_venue_ledger
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    scope.set_kv("live_bundle", {"uid": "10", "wallet_balances": [{"walletName": "Futures", "balance": "70"}],
                                "_c2c_history_backfilled": True})
    scope.upsert_records("income", [{"incomeType": "TRANSFER", "income": "70", "asset": "USDT", "time": TS}],
                         key_fn=lambda row: "move", ts_fn=lambda row: NOW)
    card = build_binance_venue_ledger(store, build_default_registry().get("binance").meta,
                                     journals={}, now_s=NOW).exchange_card
    assert card["net_principal_usd"] == card["net_pnl_usd"] == 0
    assert card["net_principal_incomplete"]


@pytest.mark.asyncio
async def test_binance_uid_read_scopes_and_receipt_identity():
    def response(path, p):
        if path == bn.LIST:
            return {"subAccounts": [
                {"email": "one@example.com", "subUserId": 10, "isManagedSubAccount": False, "remark": "Bots"},
                {"email": "two@example.com", "subUserId": 20, "isManagedSubAccount": False},
                {"email": "fund@example.com", "subUserId": 30, "isManagedSubAccount": True},
            ]}
        if path == bn.STATUS:
            return [{"email": email, "isFutureEnabled": i == 0, "isMarginEnabled": False}
                    for i, email in enumerate(("one@example.com", "two@example.com"))]
        if path == bn.SPOT:
            return {"balances": [{"asset": "USDT", "free": "5", "locked": "2"}]}
        if path == bn.FUTURES:
            return {"futureAccountResp": {"email": p["email"], "assets": [
                {"asset": "USDT", "marginBalance": "3", "walletBalance": "2"}]}} if p["futuresType"] == 1 else {
                "deliveryAccountResp": {"email": p["email"], "assets": []}}
        if path == bn.FUTURES_HISTORY:
            transfers = [{"tranId": 5501, "from": "master@example.com", "to": p["email"],
                          "qty": ".03", "asset": "BTC", "time": TS}] if p["futuresType"] == 2 else []
            return {"success": True, "futuresType": p["futuresType"], "transfers": transfers}
        if path in (bn.UNIVERSAL, bn.SPOT_HISTORY):
            assert int(p["endTime"]) - int(p["startTime"]) < 7 * 86400000
            rows = []
            if int(p["startTime"]) <= TS <= int(p["endTime"]):
                src = p.get("fromEmail", "master@example.com")
                dst = "one@example.com" if src == "master@example.com" else "master@example.com"
                rows = [{"tranId": src[:1], "fromEmail": src, "toEmail": dst, "asset": "USDT",
                         "amount": "3", "createTimeStamp": TS, "status": "SUCCESS"}]
                if src == "one@example.com":
                    rows.append(dict(rows[0], tranId="sibling", toEmail="two@example.com"))
                    rows.append(dict(rows[0], tranId="failed", status="FAILED"))
            return {"result": rows, "totalCount": len(rows)} if path == bn.UNIVERSAL else []
        raise AssertionError(path)

    result = await bn.fetch_family(Exchange(response), NOW, PRE)
    first, second = result["accounts"]
    assert [first["uid"], second["uid"]] == ["10", "20"]
    assert Decimal(first["equity_usd"]) == 10 and Decimal(second["equity_usd"]) == 7
    assert any(r["record_id"] == "5501" and r["currency"] == "BTC" for r in result["transfers"])
    assert first["name"] == "Bots" and "@example.com" not in str(result)
    assert result["discovery_status"] == result["transfer_status"] == "current"
    assert {(r["uid"], r["direction"]) for r in result["transfers"]} == {
        ("10", "to"), ("10", "from"), ("20", "from")}


@pytest.mark.asyncio
async def test_mexc_required_wallet_and_account_filters_in_both_directions():
    def response(path, p):
        if path == mx.LIST:
            return {"subAccounts": [{"subAccount": "alpha", "uid": "31"}, {"subAccount": "beta", "uid": "32"}]}
        if path == mx.ASSETS:
            assert p["accountType"] == "SPOT"
            if p["subAccount"] == "beta":
                return {"code": 700007, "msg": "No permission"}
            return {"balances": [{"asset": "USDT", "free": "1.2", "locked": "0.1"}]}
        if path == mx.TRANSFERS:
            if (p["fromAccountType"], p["toAccountType"]) == ("FUTURES", "SPOT") and "fromAccount" in p:
                return {"tranId": p["fromAccount"], "fromAccount": p["fromAccount"], "toAccount": "master@test.com",
                        "fromAccountType": "FUTURE", "toAccountType": "SPOT", "asset": "BTC", "amount": ".02",
                        "status": "SUCCESS", "timestamp": TS}
            return {"rows": [], "total": 0}
        raise AssertionError(path)

    ex = Exchange(response)
    result = await mx.fetch_family(ex, NOW, PRE)
    assert result["transfer_status"] == "current"
    assert len([True for path, p in ex.calls if path == mx.TRANSFERS]) == 16
    assert {(r["uid"], r["direction"]) for r in result["transfers"]} == {("31", "from"), ("32", "from")}
    a, b = result["accounts"]
    assert Decimal(a["equity_usd"]) == Decimal("1.3") and a["balance_scope"] == ["SPOT"]
    assert b["balance_status"] == "unavailable" and b["equity_usd"] is None


@pytest.mark.asyncio
async def test_okx_standard_children_wallet_partial_and_bill_timestamp_pagination(monkeypatch):
    monkeypatch.setattr(ok, "LIMIT", 2)
    def response(path, p):
        if path == ok.LIST:
            all_rows = [{"type": "1", "subAcct": "alpha", "uid": "41", "ts": "111"},
                        {"type": "2", "subAcct": "managed", "uid": "99", "ts": "110"},
                        {"type": "1", "subAcct": "beta", "uid": "42", "ts": "109"}]
        elif path == ok.BILLS:
            all_rows = [{"type": str(i % 2), "subAcct": "alpha", "ts": str(TS-i), "amt": "10",
                         "ccy": "USDT", "billId": str(i+1)} for i in range(3)]
        elif path == ok.TRADING:
            return [{"totalEq": "12", "details": [{"ccy": "BTC", "eq": ".01", "availBal": ".008"}]}]
        elif path == ok.FUNDING:
            if p["subAcct"] == "beta":
                raise PermissionError("unavailable")
            return [{"ccy": "USDT", "bal": "8", "availBal": "3"}]
        else:
            raise AssertionError(path)
        return [r for r in all_rows if ("after" not in p or int(r["ts"]) < int(p["after"]))][:int(p["limit"])]
    result = await ok.fetch_family(Exchange(response), NOW, PRE)
    assert result["discovery_status"] == result["transfer_status"] == "current"
    first, second = result["accounts"]
    assert Decimal(first["equity_usd"]) == 20
    assert second["balance_status"] == "partial" and second["equity_usd"] is None
    assert len(result["transfers"]) == 3 and result["transfers"][1]["direction"] == "from"


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [ok, bn, mx])
async def test_family_does_not_assume_empty_on_denial(module):
    def denied(path, p):
        raise PermissionError("read is denied")
    result = await module.fetch_family(Exchange(denied), NOW, PRE)
    assert result["discovery_status"] == result["transfer_status"] == "unavailable"
    assert not result.get("transfers_through_ms")
    sub = await module.fetch_family(Exchange(denied), NOW, {"account_role": "subaccount"})
    assert sub["discovery_status"] == "not_applicable"


def test_mexc_master_with_children_cannot_infer_principal_from_its_remaining_equity(tmp_path):
    from opentradeledger.core.store import LedgerStore
    from test_mexc_spot_principal import card_for

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("mexc")
    scope.set_kv("live_bundle", {"spot_balances": [{"asset": "USDT", "free": "80"}]})
    scope.set_kv("mexc_subaccounts", {"accounts": [{"uid": "31", "equity_usd": "20"}]})
    card = card_for(store)
    assert card["net_principal_usd"] == card["net_pnl_usd"] == 0
    assert card["net_principal_incomplete"]


def test_okx_internal_funding_bill_is_never_external_principal(tmp_path):
    from opentradeledger.adapters.okx.accounting import build_okx_venue_ledger
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("okx")
    scope.set_kv("snapshot", {"balances": [{"totalEq": "5", "details": []}], "funding": [],
                             "asset_bills": [{"billId": "b1", "ccy": "USDT", "type": "sub_account_transfer",
                                              "balChg": "5", "ts": TS}]})
    card = build_okx_venue_ledger(store, build_default_registry().get("okx").meta,
                                  journals={}, now_s=NOW).exchange_card
    assert card["net_principal_usd"] == card["net_pnl_usd"] == 0
    assert card["net_principal_incomplete"]


@pytest.mark.asyncio
async def test_server_total_and_repeated_dense_timestamp_are_not_complete():
    from opentradeledger.adapters.family_read import pages

    async def capped(page):
        return ([{"id": page}], 2)
    records, status = await pages(capped, lambda r: r["id"], 500)
    assert status == "current" and len(records) == 2

    async def tied(cursor):
        return [{"id": i, "ts": "2222"} for i in range(2)]
    records, status = await pages(tied, lambda r: r["id"], 2, timestamp_cursor=True)
    assert status == "partial" and len(records) == 2


@pytest.mark.asyncio
async def test_all_family_endpoints_signed_get_and_guard_post_blocked():
    import httpx
    from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
    from opentradeledger.adapters.compat_creds import BinanceCredentials, MexcCredentials
    from opentradeledger.adapters.mexc.client import MexcReadOnlyClient, MexcReadOnlyViolationError
    from opentradeledger.adapters.okx.client import OkxReadOnlyClient
    from opentradeledger.security.readonly_guard import ReadOnlyGuardError, ReadOnlyViolationError

    checked = []
    def server(request):
        assert request.method == "GET"
        if request.url.path.startswith("/api/v5/"):
            assert request.headers.get("OK-ACCESS-SIGN")
            result = {"data": [], "code": "0"}
        else:
            assert request.url.params["signature"]
            assert request.headers.get("X-MBX-APIKEY") or request.headers.get("X-MEXC-APIKEY")
            result = {}
        checked.append(request.url.path)
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        bc = BinanceReadOnlyClient(BinanceCredentials(api_key="key", api_secret="secret"), client=http, clock_ms=lambda: TS)
        mc = MexcReadOnlyClient(MexcCredentials(api_key="key", api_secret="secret"), http_client=http)
        oc = OkxReadOnlyClient(api_key="key", api_secret="secret", passphrase="pass", client=http)
        for path in (bn.LIST, bn.SPOT, bn.STATUS, bn.MARGIN, bn.FUTURES, bn.UNIVERSAL, bn.SPOT_HISTORY, bn.FUTURES_HISTORY):
            await bc.raw_get(path)
            with pytest.raises(ReadOnlyGuardError):
                await bc._request("POST", path)
        for path in (mx.LIST, mx.ASSETS, mx.TRANSFERS):
            await mc.spot_request("GET", path)
            with pytest.raises(MexcReadOnlyViolationError):
                await mc.spot_request("POST", path)
        for path in (ok.LIST, ok.TRADING, ok.FUNDING, ok.BILLS):
            await oc.request_readonly("GET", path)
            with pytest.raises(ReadOnlyViolationError):
                await oc.request_readonly("POST", path)
            with pytest.raises((ReadOnlyGuardError, ReadOnlyViolationError)):
                await oc.request_readonly("GET", path + "/unlisted")
    assert len(checked) == 15


def test_okx_uses_exchange_withdrawal_id_for_receipts_and_typed_destination_uid(tmp_path):
    from types import SimpleNamespace
    from opentradeledger.adapters.okx.accounting import build_okx_venue_ledger
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("okx")
    store.family_peer_uids = {"41"}
    snap = {"balances": [{"totalEq": "0", "details": []}],
            "deposits": [{"fromWdId": "peer-order", "amt": "10", "ccy": "USDT", "state": "2", "ts": TS},
                         {"fromWdId": "other-order", "amt": "10", "ccy": "USDT", "state": "2", "ts": TS}],
            "withdrawals": [{"wdId": "uid", "toAddrType": "2", "to": "41", "txId": "", "state": "2", "amt": "8", "ccy": "USDT", "ts": TS},
                            {"wdId": "link", "toAddrType": "1", "to": "a***", "txId": "", "state": "2", "amt": "6", "ccy": "USDT", "ts": TS},
                            {"wdId": "other", "toAddrType": "2", "to": "88", "txId": "", "state": "2", "amt": "3", "ccy": "USDT", "ts": TS}]}
    scope.set_kv("snapshot", snap)
    peer = {"deposits": [{"fromWdId": "link", "state": "2", "amt": "6", "ccy": "USDT"}],
            "withdrawals": [{"wdId": "peer-order", "to": "m***", "toAddrType": "1", "txId": "", "state": "2", "amt": "10", "ccy": "USDT"},
                            {"wdId": "other-order", "toAddrType": "1", "txId": "", "state": "2", "amt": "10", "ccy": "BTC"}]}
    ok.attach_peer_receipts(store, [SimpleNamespace(get_kv=lambda key: peer)])
    card = build_okx_venue_ledger(store, build_default_registry().get("okx").meta,
                                  journals={}, now_s=NOW).exchange_card
    assert card["net_principal_usd"] == 7


def test_binance_pay_matches_binance_uid_and_keeps_unrelated_pay_id(tmp_path):
    from opentradeledger.adapters.binance.accounting import build_binance_venue_ledger
    from opentradeledger.adapters.registry import build_default_registry
    from opentradeledger.core.store import LedgerStore

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    store.family_peer_uids = {"10"}
    scope.set_kv("live_bundle", {"uid": "20"})
    rows = [{"cf_type": "PAY", "amount": "-8", "asset": "USDT", "time_ms": TS,
             "raw": {"receiverInfo": {"binanceId": "10"}}},
            {"cf_type": "PAY", "amount": "-5", "asset": "USDT", "time_ms": TS,
             "raw": {"receiverInfo": {"binanceId": "88", "accountId": "10"}}}]
    scope.upsert_records("cashflows", rows, key_fn=lambda row, i: str(i), ts_fn=lambda row: NOW)
    card = build_binance_venue_ledger(store, build_default_registry().get("binance").meta,
                                      journals={}, now_s=NOW).exchange_card
    assert card["net_principal_usd"] == -5
