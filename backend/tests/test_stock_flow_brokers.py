from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bitget import stock_flows as bg
from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.compat_creds import BitgetCredentials, GateManualCredentials
from opentradeledger.adapters.gate import stock_flows as gt
from opentradeledger.adapters.gate.client import GateReadOnlyClient
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_790_000_000
TS = (NOW - 20) * 1000


def ledger(venue, store):
    return build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=NOW)


def test_gate_native_cash_is_authoritative_and_old_sold_out_token_fills_are_visible(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    live = {"wallet_total": {"total": {"amount": "100"}}}
    scope.set_kv("live_bundle", live)
    initial = ledger("gate", store).exchange_card
    changes = [("EXAMPLE", "+1.37"), ("EXAMPLE", "-1.37"), ("EXAMPLE", "+1.37"),
               ("USDT", "-375"), ("USDT", "+375"), ("USDT", "-47.85")]
    receipts = [{"ref_id": str(i), "type": "IPO", "symbol": coin, "change": value,
                 "unit_text": "Shares" if coin == "EXAMPLE" else "USDT", "time": NOW}
                for i, (coin, value) in enumerate(changes)]
    scope.upsert_records("stock_transactions", receipts, key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    scope.upsert_records("stock_deals", [{"deal_id": "1", "side": 2, "symbol": "EXAMPLE", "quantity": "1.37",
                                         "price": "87", "time": NOW}], key_fn=lambda r: r["deal_id"], ts_fn=lambda r: NOW)
    assert len(ledger("gate", store).stocks.cash_ledger) == 6

    trade = {"id": "1", "amount": ".5", "price": "20", "side": "sell", "create_time_ms": str(TS) + ".123"}
    live["spot_stock_bundle"] = {"trades": {"NFLXX": [trade], "BTC": [trade]}}
    scope.set_kv("live_bundle", live)
    book = ledger("gate", store)
    assert book.stocks.holdings == []
    assert len(book.stocks.cash_ledger) == 7
    assert (book.stocks.cash_ledger[-1]["time_ms"], book.stocks.cash_ledger[-1]["change"]) == (TS, "-0.5 NFLXX / +10.00 USDT")
    assert [book.exchange_card[k] for k in ("equity_usd", "net_principal_usd")] == [initial[k] for k in ("equity_usd", "net_principal_usd")]


@pytest.mark.asyncio
async def test_bitget_official_stockplus_postings_fills_persist_after_sold_out_and_replay(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("bitget")
    live = {"uid": "A", "account_mode": "UTA", "uta_assets": {"accountEquity": "75"},
            "stock_bundle": {"stockplus_account": {"list": [{"netAssets": 0}]}, "spot_stock_fills": {}}}
    scope.set_kv("live_bundle", live)
    base = ledger("bitget", store).exchange_card
    b = {"businessTime": "2024-12-16T10:00:00Z", "currency": "USD", "symbol": "AAPL.US"}
    native = [
        {**b, "balance": 150, "direction": "Out", "transactionFlowName": "Buy AAPL.US"},
        {**b, "balance": 200, "direction": "In", "transactionFlowName": "Deposit Cash", "symbol": None},
        {**b, "balance": 0.009, "direction": "In", "transactionFlowName": "Cash Dividend"},
        {**b, "balance": 0.01, "direction": "Out", "transactionFlowName": "Trading Fee"},
    ]
    old_fill = {"tradeId": "100", "cTime": TS, "side": "sell", "size": ".25", "amount": "62.5",
                "feeDetail": {"feeCoin": "USDT", "totalFee": "-0.0001"}}
    old = {"stock_bundle": {"spot_stock_fills": {"AAPLON": [old_fill]}}}
    duplicate = {**old_fill, "symbol": "AAPLONUSDT"}
    future = {**duplicate, "category": "USDT-FUTURES", "tradeId": "101"}
    client = AsyncMock()
    client.fetch_stock_token_history.return_value = [duplicate, future]
    client.fetch_stock_cash_history.return_value = native
    live["stock_bundle"].update(stockplus_executions=[{"tradeId": "x", "symbol": "AAPL.US", "side": "buy"}],
                                stockplus_transfers=[{"transferId": "y", "direction": "in", "amount": "200"}])
    for i in range(2):
        assert await bg.archive_stock_history(scope, client, live, old, NOW + i, False) == []
    assert scope.count_records("stock_token_fills") == 1
    assert scope.count_records("stockplus_cashflows") == 4
    scope.set_kv("live_bundle", {"uid": "A", "uta_assets": live["uta_assets"]})
    book = ledger("bitget", store)
    changes = {f["type_zh"]: f["change"] for f in book.stocks.cash_ledger}
    assert changes == {
        "美股买入": "-150 USD", "股票账户转入": "+200 USD", "美股现金分红": "+0.009 USD",
        "交易手续费": "-0.01 USD", "卖出": "-0.25 AAPLON / +62.50 USDT",
    }
    assert book.stocks.cash_ledger[-1]["fee_detail"] == "0.0001 USDT"
    assert [book.exchange_card[k] for k in ("equity_usd", "net_principal_usd")] == [base[k] for k in ("equity_usd", "net_principal_usd")]


@pytest.mark.parametrize("mode", ["CLASSIC", "UTA"])
@pytest.mark.asyncio
async def test_bitget_readonly_spot_history_pages_sold_out_against_ordinary_crypto(mode):
    token = {"symbol": "MSFTONUSDT", "side": "sell", "tradeId": "7", "size": "1", "priceAvg": "10", "cTime": TS}
    pages = []

    def handler(req):
        q = req.url.params
        pages.append(dict(q))
        assert req.method == "GET" and "symbol" not in q and int(q["startTime"]) < int(q["endTime"])
        if mode == "UTA":
            assert q["category"] == "SPOT"
            data = {"list": [token]} if q.get("cursor") else {"list": [{"symbol": "BTCUSDT", "execId": "9"}], "cursor": "c"}
        else:
            data = [token] if q.get("idLessThan") else [{"symbol": "BTCUSDT", "tradeId": str(i)} for i in range(200, 100, -1)]
        return httpx.Response(200, json={"code": "00000", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("local", "local", "local"), http_client=http)
        warnings = []
        rows = await client.fetch_stock_token_history(account_mode=mode, since_sec=NOW - 86400, until_sec=NOW, warnings=warnings)
    assert rows == [token] and not warnings and len(pages) == 2


@pytest.mark.asyncio
async def test_gate_history_and_preupgrade_snapshot_archive(tmp_path):
    token = {"currency_pair": "NFLXX_USDT", "id": "9", "amount": "1", "price": "17", "side": "sell", "create_time": NOW}
    def handler(req):
        assert req.url.path == "/api/v4/spot/my_trades" and "currency_pair" not in req.url.params
        return httpx.Response(200, json=[token, {**token, "currency_pair": "BTC_USDT"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GateReadOnlyClient(GateManualCredentials("mock", "mock"), client=http, clock_sec=lambda: NOW)
        scope = LedgerStore(tmp_path).venue_scope("gate")
        old = {"spot_stock_bundle": {"trades": {"NFLXX": [{**token, "id": "8"}]}}}
        live = {"spot_stock_bundle": {"trades": {}}}
        assert not await gt.archive_stock_history(scope, client, live, old, NOW, False)
        assert not await gt.archive_stock_history(scope, client, live, {}, NOW + 60, False)
    assert {r["id"] for r in scope.load_records("stock_token_fills")} == {"8", "9"}


@pytest.mark.asyncio
async def test_bitget_official_cash_query_seconds_and_identical_receipts():
    receipt = {"balance": 0.05, "direction": "In", "currency": "USD", "businessTime": "2024-12-16T10:00:00.010Z",
               "transactionFlowName": "Cash Dividend", "symbol": "AMD.US"}
    def handler(req):
        q = req.url.params
        assert req.method == "GET" and req.url.path.endswith("/stockplus/asset/cash-flow")
        assert (q["startTime"], q["endTime"], q["size"], q["page"]) == (str(NOW - 300), str(NOW), "500", "1")
        return httpx.Response(200, json={"code": "00000", "data": {"list": [receipt, receipt]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("local", "local", "local"), http_client=http)
        rows = await client.fetch_stock_cash_history(since_sec=NOW - 300, until_sec=NOW, warnings=[])
    ids = [r["_stock_flow_id"] for r in bg.cash_receipts(rows)]
    assert len(set(ids)) == 2
    assert ids == [r["_stock_flow_id"] for r in bg.cash_receipts(rows)]


@pytest.mark.parametrize("venue,asset", [("gate", "NFLXX"), ("bitget", "MSFTON")])
def test_account_scoped_token_movements_ignore_trade_legs_and_failed_transfers(tmp_path, venue, asset):
    store = LedgerStore(tmp_path)
    for account, size in ((venue, 1), (f"{venue}__day", 2)):
        actual = store.for_account(account, venue)
        scope = actual.venue_scope(venue)
        if venue == "gate":
            scope.set_kv("live_bundle", {"wallet_total": {"total": {"amount": "100"}}})
            dep = {"type": "deposit", "currency": asset, "change": str(size), "id": "shared", "time": NOW}
            rows = [dep, {**dep, "id": "margin", "type": "margin_in", "change": "-0.25", "text": "3815099"},
                    {**dep, "id": "f", "status": "failed"}, {**dep, "id": "t", "type": "trade"}]
            scope.upsert_records("spot_account_book", rows, key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
        else:
            scope.set_kv("live_bundle", {"uid": account, "uta_assets": {"accountEquity": "100"}})
            dep = {"_source": "v3_deposit", "status": "success", "coin": asset, "size": str(size),
                   "orderId": "shared", "createdTime": TS}
            rows = [dep, {**dep, "status": "pending"}, {**dep, "_source": "v3_funding_fin", "type": "deposit"},
                    {**dep, "_source": "v2_spot_tax", "type": "deposit"},
                    {**dep, "_source": "v2_spot_bill", "businessType": "deposit", "bizOrderId": "shared"},
                    {**dep, "_source": "v2_spot_bill", "businessType": "buy"},
                    {"_source": "v3_funding_fin", "coin": asset, "id": "transfer", "type": "transfer_out",
                     "groupType": "transfer", "ts": TS, "balance": "25", "amount": "-0.25"}]
            scope.upsert_records("bills", rows, key_fn=lambda r, i: str(i), ts_fn=lambda r: NOW)
    for account, size in ((venue, 1), (f"{venue}__day", 2)):
        result = ledger(venue, store.for_account(account, venue)).stocks.cash_ledger
        assert sorted((row["type"], row["change"]) for row in result) == [
            ("Deposit", f"+{size} {asset}"), ("Transfer Out", f"-0.25 {asset}"),
        ]


@pytest.mark.asyncio
async def test_stock_endpoint_failure_keeps_prior_evidence_and_retries_missing_page(tmp_path):
    scope = LedgerStore(tmp_path).venue_scope("bitget")
    state = {"fail": True}
    token = {"symbol": "MSFTONUSDT", "execId": "t", "side": "buy", "execQty": "1", "execPrice": "10", "createdTime": TS}
    def handler(req):
        if req.url.params.get("cursor") and state["fail"]:
            raise httpx.ConnectTimeout("fixture")
        page = {"list": []} if req.url.params.get("cursor") else {"list": [token], "cursor": "next"}
        return httpx.Response(200, json={"code": "00000", "data": page})
    live = {"account_mode": "UTA", "stock_bundle": {"spot_stock_fills": {}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("local", "local", "local"), http_client=http)
        assert await bg.archive_stock_history(scope, client, live, {}, NOW, False)
        assert scope.count_records("stock_token_fills") == 1
        assert not scope.get_kv("stock_token_history_sec:UTA")
        state["fail"] = False
        assert not await bg.archive_stock_history(scope, client, live, {}, NOW + 300, False)
        assert scope.count_records("stock_token_fills") == 1
        assert scope.get_kv("stock_token_history_sec:UTA") == NOW + 300


@pytest.mark.asyncio
async def test_bitget_null_fill_window_preserves_later_trades_and_checkpoint(tmp_path):
    scope = LedgerStore(tmp_path).venue_scope("bitget")
    live = {"account_mode": "UTA", "stock_bundle": {"spot_stock_fills": {}}}
    token = {"symbol": "MSFTONUSDT", "execId": "new-fill", "side": "buy", "execQty": "2",
             "execPrice": "10", "createdTime": TS, "feeDetail": [{"feeCoin": "USDT", "totalFee": "0.03"}]}
    windows = set()

    def handler(req):
        args = req.url.params
        start, end = int(args["startTime"]), int(args["endTime"])
        windows.add((start, end))
        if start <= TS <= end:
            data = {"list": [token], "cursor": None} if args.get("cursor") else {"list": [], "cursor": "next"}
        else:
            data = {"list": None, "cursor": None}
        return httpx.Response(200, json={"code": "00000", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("local", "local", "local"), http_client=http)
        for _ in range(2):
            assert not await bg.archive_stock_history(scope, client, live, {}, NOW, True)
            assert scope.get_kv("stock_token_history_sec:UTA") == NOW
            assert scope.load_records("stock_token_fills") == [token]
    ordered = sorted(windows)
    assert len(ordered) == 4 and ordered[-1][1] == NOW * 1000
    assert all(a[1] + 1 == b[0] for a, b in zip(ordered, ordered[1:]))


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [{}, {"cursor": None}, {"list": "invalid", "cursor": None},
                                  {"list": None, "cursor": "repeated"}])
async def test_bitget_incomplete_fill_response_keeps_checkpoint_for_retry(tmp_path, page):
    scope = LedgerStore(tmp_path).venue_scope("bitget")
    live = {"account_mode": "UTA", "stock_bundle": {"spot_stock_fills": {}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"code": "00000", "data": page})
    )) as http:
        client = BitgetReadOnlyClient(BitgetCredentials("local", "local", "local"), http_client=http)
        assert await bg.archive_stock_history(scope, client, live, {}, NOW, False)
    assert not scope.get_kv("stock_token_history_sec:UTA")


@pytest.mark.asyncio
async def test_gate_native_backfill_reads_all_pages_retries_and_preserves_legacy_legs(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    # An old installation had completed its previous ten-page-limited backfill.
    scope.set_kv("backfill_completed", True)
    base = {"asset": "USDT", "symbol": "EXAMPLE", "type": "buy", "time": NOW - 2, "unit_text": "USDT"}
    raw = [{**base, "ref_id": f"ordinary{i}", "change": f"-{i + 1}"} for i in range(512)]
    charge = {**base, "ref_id": "swap123", "change": "-47.85"}
    share = {**charge, "unit_text": "Shares", "asset": "EXAMPLE", "change": "1.37"}
    raw.extend([charge, share])
    older = {**charge, "ref_id": "no-longer-on-exchange", "time": NOW - 1000000}
    scope.upsert_records("stock_transactions", [charge, older], key_fn=lambda r: r["ref_id"], ts_fn=lambda r: r["time"])
    headers = []
    mode = {"value": "repeat"}
    def handler(req):
        q = req.url.params
        assert req.method == "GET" and req.url.path.endswith("/stock/transactions")
        assert int(q["page_size"]) == 500
        headers.append(dict(q))
        page = int(q["page"])
        if mode["value"] == "gap":
            assert int(q["end_time"]) - int(q["begin_time"]) <= 30 * 86400
            rows = [r for r in raw if int(q["begin_time"]) <= r["time"] <= int(q["end_time"])]
        else:
            assert "begin_time" not in q
            rows = raw
        if page == 2 and mode["value"] == "error":
            return httpx.Response(500, json={"label": "internal"})
        if mode["value"] == "repeat" and page > 1:
            page = 1
        return httpx.Response(200, json={"data": {"list": rows[(page - 1)*500:page*500],
                                                  "total_page": (len(rows) + 499)//500}})
    from opentradeledger.adapters.gate.sync import sync_gate_venue
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GateReadOnlyClient(GateManualCredentials("x", "x"), client=http)
        client.fetch_live_overview_bundle = AsyncMock(return_value={"wallet_total": {"total": {"amount": "100"}}})
        client.fetch_stock_orders_and_deals = AsyncMock(return_value=([], []))
        for method in ("fetch_contract_specs", "fetch_futures_closes", "fetch_futures_trades", "fetch_futures_finished_orders",
                       "fetch_partner_rebates", "fetch_spot_account_book"):
            setattr(client, method, AsyncMock(return_value=[]))
        for failed in ("repeat", "error"):
            mode["value"] = failed
            out = await sync_gate_venue(client, store, now_s=NOW)
            assert any("stock_transactions" in w for w in out.warnings)
            assert scope.count_records("stock_transaction_legs") == 500
            assert not scope.get_kv("stock_receipts_checked_sec")
        mode["value"] = "success"
        assert not (await sync_gate_venue(client, store, now_s=NOW)).warnings
        assert scope.count_records("stock_transaction_legs") == len(raw)
        assert scope.get_kv("stock_receipts_checked_sec") == NOW
        mode["value"] = "error"
        assert (await sync_gate_venue(client, store, now_s=NOW, force_full=True)).warnings
        assert not scope.get_kv("stock_receipts_checked_sec")
        mode["value"] = "success"
        assert not (await sync_gate_venue(client, store, now_s=NOW)).warnings
        assert scope.get_kv("stock_receipts_checked_sec") == NOW
        rows = ledger("gate", store).stocks.cash_ledger
        assert len(rows) == len(raw) + 1
        assert len({r["flow_id"] for r in rows}) == len(rows)
        assert {r["change"] for r in rows} >= {"1.37 Shares", "-47.85 USDT"}
        mode["value"] = "gap"
        later = NOW + 101 * 86400
        raw.append({**charge, "ref_id": "during-downtime", "time": NOW + 50 * 86400})
        assert not (await sync_gate_venue(client, store, now_s=later)).warnings
        assert len(ledger("gate", store).stocks.cash_ledger) == len(raw) + 1
        assert scope.get_kv("stock_receipts_checked_sec") == later
        assert len([r for r in headers if r.get("begin_time") and r["page"] == "1"]) >= 4


def test_gate_ipo_matches_only_native_ipo_cash_not_a_same_amount_spot_buy(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("gate")
    scope.set_kv("live_bundle", {"wallet_total": {"total": {"amount": "100"}}, "spot_stock_bundle": {"trades": {
        "NFLXX": [{"id": "s", "create_time": NOW, "amount": "1", "price": "47.85", "side": "buy"}]}}})
    book = {"id": "ipo", "type": "unknown", "code": "150258", "time": NOW, "currency": "USDT", "change": "-47.85"}
    scope.upsert_records("spot_account_book", [book], key_fn=lambda r: r["id"], ts_fn=lambda r: NOW)
    assert len(ledger("gate", store).stocks.cash_ledger) == 2
    native = {"asset": "USDT", "unit_text": "USDT", "ref_id": "n", "type": "IPO", "time": NOW, "change": "-47.850"}
    scope.upsert_records("stock_transactions", [native], key_fn=lambda r: r["ref_id"], ts_fn=lambda r: NOW)
    assert {r["type"] for r in ledger("gate", store).stocks.cash_ledger} == {"Buy", "IPO"}


def test_gate_ipo_units_business_and_time_must_match():
    cash = {"type": "IPO", "change": "-17", "unit_text": "USDT", "time": NOW}
    spot = {"id": "b", "currency": "USDT", "change": "-17.00", "time": NOW}
    assert gt.unbooked_ipo_postings([spot], [cash]) == []
    assert gt.unbooked_ipo_postings([spot], [{**cash, "unit_text": "Shares"}]) == [spot]
    assert gt.unbooked_ipo_postings([spot], [{**cash, "time": NOW - 5000}]) == [spot]
    assert gt.unbooked_ipo_postings([spot], [{**cash, "time": NOW - 5000, "ref_id": "b"}]) == []
    assert gt.unbooked_ipo_postings([spot], [{**cash, "type": "buy"}]) == [spot]
