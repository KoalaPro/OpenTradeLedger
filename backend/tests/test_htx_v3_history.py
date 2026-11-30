import json

import httpx
import pytest

from opentradeledger.adapters.htx.client import HtxApiError, HtxReadOnlyClient, normalize_htx_closed_trades
from opentradeledger.adapters.htx.sync import HTX_MERGE_SPECS, sync_htx_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


# HTX's isolated v3 exact-match example. Its 9 contracts represent 0.009 BTC.
CLOSE = {
    "id": "13752484857-807038270541733888-1", "query_id": 138798248, "match_id": 13752484857,
    "order_id": 807038270541733888, "contract_code": "BTC-USDT", "margin_account": "BTC-USDT",
    "margin_mode": "isolated", "direction": "buy", "offset": "close", "trade_volume": 9,
    "trade_price": 36580, "trade_turnover": 329.22, "trade_fee": -0.131688, "real_profit": 0.2394,
    "offset_profitloss": 0.3636, "create_date": 1612454517757, "role": "Taker", "fee_asset": "USDT",
}
OPEN = {
    **CLOSE, "id": "isolated-open", "query_id": 3, "match_id": 3, "order_id": 3,
    "direction": "sell", "offset": "open", "trade_price": 36606.6, "trade_turnover": 329.4594,
    "trade_fee": -0.02, "real_profit": 0, "offset_profitloss": 0, "create_date": CLOSE["create_date"] - 60000,
}


@pytest.mark.asyncio
async def test_v3_history_discovery_migration_and_replay(tmp_path):
    now = CLOSE["create_date"] + 1000
    old_time = now - 20 * 86_400_000
    expired = "BTC-USDT-210129"
    margin_transfer = {"query_id": 4, "id": 101, "type": 39, "contract_code": "", "margin_account": "USDT",
                       "face_margin_account": "BTC-USDT", "amount": -20, "ts": now - 1000}
    expired_fee = {"query_id": 2, "id": 100, "type": 5, "contract_code": expired, "margin_account": "USDT",
                   "amount": -0.1, "ts": old_time}
    expired_match = {**OPEN, "query_id": 1, "id": "expired", "margin_account": "USDT", "margin_mode": "cross",
                     "contract_code": expired, "create_date": old_time}
    isolated_funding = {"query_id": 7, "id": 102, "type": 30, "contract_code": "BTC-USDT",
                        "margin_account": "BTC-USDT", "amount": 0, "ts": now - 500}
    isolated_matches = [CLOSE]
    calls = set()

    def handler(req: httpx.Request):
        path = req.url.path
        if "/v3/" not in path:
            assert "matchresults" not in path and "financial_record" not in path
            return httpx.Response(200, json={"status": "ok", "data": []})
        body = json.loads(req.content)
        assert req.url.params["Signature"] and body["direct"] == "prev"
        assert 0 <= body["end_time"] - body["start_time"] <= 48 * 3600_000
        if path.endswith("swap_financial_record_exact"):
            account = body["mar_acct"]
            assert account in {"USDT", "BTC-USDT"} and "margin_account" not in body
            rows = [margin_transfer, expired_fee] if account == "USDT" else [isolated_funding]
        else:
            account = body["contract"]
            assert "size" not in body and body["trade_type"] == 0
            if path.endswith("swap_cross_matchresults_exact"):
                assert account in {expired, "OLD-USDT"}
                rows = [expired_match] if account == expired else []
            else:
                assert path.endswith("swap_matchresults_exact") and account == "BTC-USDT"
                rows = isolated_matches
        calls.add((path.rsplit("/", 1)[-1], account))
        rows = [r for r in rows if body["start_time"] <= (r.get("ts") or r["create_date"]) <= body["end_time"]]
        # One row per page, without an advertised page size or remaining count.
        rows = sorted(rows, key=lambda r: r["query_id"], reverse=True)
        if "from_id" in body:
            rows = [r for r in rows if r["query_id"] < body["from_id"]]
        return httpx.Response(200, json={"code": 200, "msg": "", "data": rows[:1]})

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("htx")
    # v1 left an old snapshot with a recent sync time but no v3 backfill.
    scope.set_kv("snapshot", {"_last_sync_ms": now, "matches": [{**expired_match, "id": "old", "contract_code": "OLD-USDT"}]})
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)

    def trade():
        return service.get_dashboard(range_key="all")["trades"][0]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = HtxReadOnlyClient(api_key="fixture", api_secret="fixture", client=http, clock_ms=lambda: now)
        outcome = await sync_htx_venue(client, store, now_s=now // 1000)
        snap = scope.get_kv("snapshot")
        assert snap["_htx_history_synced_ms"] == now
        assert len(outcome.warnings) == 1 and "Inactive contracts" in outcome.warnings[0]
        assert calls == {("swap_cross_matchresults_exact", expired), ("swap_cross_matchresults_exact", "OLD-USDT"),
                         ("swap_matchresults_exact", "BTC-USDT"), ("swap_financial_record_exact", "USDT"),
                         ("swap_financial_record_exact", "BTC-USDT")}
        assert {r["id"] for r in snap["financials"]} == {100, 101, 102}
        assert len(snap["matches"]) == 3 and any(r["id"] == "expired" for r in snap["matches"])
        closed = trade()
        assert (closed["qty"], closed["contract_count"]) == (0.009, 9)
        assert closed["exit_leg"]["fee_known"] and closed["exit_leg"]["gross_fee_usd"] == 0.131688
        assert not any([closed["entry_leg"]["fee_known"], closed["total_fee_known"], closed["net_pnl_known"]])

        isolated_matches.append(OPEN)
        await sync_htx_venue(client, store, now_s=now // 1000)
        isolated_matches.clear()
        await sync_htx_venue(client, store, now_s=now // 1000)
        closed = trade()
        assert closed["net_pnl_known"] and closed["total_fee_known"]
        assert (closed["total_fee_usd"], closed["net_pnl_usd"]) == (0.151688, 0.0877)
        assert len(scope.get_kv("snapshot")["matches"]) == 4


def test_htx_cross_open_does_not_supply_isolated_close_fee():
    cross_open = {**OPEN, "margin_mode": "cross", "margin_account": "USDT"}
    closed, = normalize_htx_closed_trades([cross_open, CLOSE])
    assert closed["exit_leg"]["fee_known"]
    assert not closed["net_pnl_known"] and not closed["total_fee_known"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_page", [{"code": 403, "msg": "denied"}, {"code": 200, "data": {}},
                                      {"code": 200, "data": [{"id": "trade"}]}])
async def test_invalid_v3_response_is_not_empty_history(bad_page):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=bad_page))) as http:
        client = HtxReadOnlyClient(api_key="fixture", api_secret="fixture", client=http)
        with pytest.raises(HtxApiError):
            await client.get_swap_matches(contract="BTC-USDT")

def test_identical_ids_and_times_across_contracts_and_margin_accounts(tmp_path):
    store = LedgerStore(tmp_path)
    legacy = {k: v for k, v in CLOSE.items() if k not in {"margin_mode", "margin_account"}}
    cross = {**legacy, "margin_mode": "cross", "margin_account": "USDT"}
    other = {**cross, "contract_code": "ETH-USDT"}
    isolated = dict(CLOSE)
    rows = [cross, other, isolated]
    funding = [{"id": 23, "type": 30, "margin_account": row["margin_account"], "contract_code": row["contract_code"],
                "ts": row["create_date"], "amount": i} for i, row in enumerate(rows, start=1)]
    old_trade, = normalize_htx_closed_trades([legacy])
    old_key = f"htx_{CLOSE['id']}_{CLOSE['match_id']}_{CLOSE['create_date']}"
    assert old_trade["trade_id"] == old_key

    # The pre-v3 row and its newly qualified cross-margin copy are the same receipt.
    store.venue_scope("htx").set_kv("snapshot", {"matches": [legacy]})
    for batch in (rows, list(reversed(rows))):
        merged = store.upsert_plugin_snapshot("htx", {"matches": batch, "financials": funding},
                                              merge_specs=HTX_MERGE_SPECS)
        assert (len(merged["matches"]), len(merged["financials"])) == (3, 3)
        trades = normalize_htx_closed_trades(merged["matches"], merged["financials"])
        assert len({t["trade_id"] for t in trades}) == 3
        assert sorted(t["funding_pnl_usd"] for t in trades) == [1, 2, 3]
        assert all(t["total_fee_known"] is False for t in trades)
    mixed = normalize_htx_closed_trades([cross, isolated])
    assert len(mixed) == 2 and old_key in {t["trade_id"] for t in mixed}
