import time
from collections import defaultdict

import httpx
import pytest

from opentradeledger.adapters.bybit.client import BybitReadOnlyClient, normalize_bybit_closed_trades
from opentradeledger.adapters.bybit.sync import sync_bybit_venue
from opentradeledger.core.store import LedgerStore


DAY = 86_400_000
SYMBOL = "ETHUSDT"
EXEC = "/v5/execution/list"
LOG = "/v5/account/transaction-log"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_sparse_history_exhausts_and_repairs_each_stream_then_returns_to_incremental(tmp_path, legacy):
    now = int(time.time() * 1000)
    store = LedgerStore(tmp_path)
    if legacy:
        store.upsert_plugin_snapshot("bybit", {"_closed_pnl_backfilled_v2": True})
    starts = defaultdict(list)
    block_cursor = True

    def serve(request):
        path, q = request.url.path, request.url.params
        data = {"list": [], "rows": []}
        if path.endswith("/wallet-balance"):
            data = {"list": [{"totalEquity": "100"}]}
        elif path.endswith("/query-account-coins-balance"):
            data = {"balance": []}
        elif path in (EXEC, LOG):
            # Bybit's execution default is seven days, but the transaction log defaults to one.
            start = int(q.get("startTime", now - (DAY if path == LOG else 7 * DAY)))
            end = int(q.get("endTime", now))
            assert start <= end and end - start <= 7 * DAY
            starts[path].append(start)
            for age in (3, 250, 729):
                if not start <= now - age * DAY <= end:
                    continue
                page = int(q.get("cursor", "0"))
                if age == 729 and page == 2 and path == EXEC and block_cursor:
                    return httpx.Response(200, json={"retCode": 10001, "retMsg": "expired cursor"})
                key = f"{age}-{page}"
                data["list"] = ([{"execId": key, "execFee": "0.01", "execTime": now - age * DAY}]
                                if path == EXEC else [{"id": key, "type": "SETTLEMENT", "funding": ".01",
                                                       "transactionTime": now - age * DAY}])
                if age == 729 and page < 3:
                    data["nextPageCursor"] = str(page + 1)
        return httpx.Response(200, json={"retCode": 0, "result": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        client = BybitReadOnlyClient(api_key="k", api_secret="s", client=http, clock_ms=lambda: now, max_pages=1)
        out = await sync_bybit_venue(client, store, now_s=now // 1000)
        snap = store.venue_scope("bybit").get_kv("snapshot")
        all_ids = {"3-0", "250-0", "729-0", "729-1", "729-2", "729-3"}
        assert {r["execId"] for r in snap["executions"]} == all_ids - {"729-2", "729-3"}
        assert {r["id"] for r in snap["tx_logs"]} == all_ids
        assert any("executions" in warning for warning in out.warnings)

        block_cursor = False
        starts.clear()
        out = await sync_bybit_venue(client, store, now_s=now // 1000)
        snap = store.venue_scope("bybit").get_kv("snapshot")
        assert not out.warnings
        assert {r["execId"] for r in snap["executions"]} == all_ids
        assert len(starts[LOG]) == 1

        starts.clear()
        await sync_bybit_venue(client, store, now_s=now // 1000)
        assert len(starts[EXEC]) == len(starts[LOG]) == 1


def fill(order, side, qty, price, fee, ts, *, closed=None):
    return {"symbol": SYMBOL, "orderId": order, "execId": str(ts), "side": side,
            "execQty": qty, "execPrice": price, "execFee": fee, "feeCurrency": "USDT",
            "execTime": ts, "closedSize": closed if closed is not None else qty if side == "Sell" else "0"}


def close(order="exit", qty="1", ts=3000, **extra):
    return {"symbol": SYMBOL, "orderId": order, "side": "Sell", "closedSize": qty, "qty": qty,
            "avgEntryPrice": "100", "avgExitPrice": "110", "createdTime": ts, "updatedTime": ts,
            "closedPnl": "9.895", **extra}


@pytest.mark.parametrize("missing", ["entry", "exit"])
def test_partial_fills_preserve_native_profit_until_both_quantities_are_complete(missing):
    en1 = fill("entry", "Buy", ".4", "100", ".02", 1000)
    en2 = fill("entry", "Buy", ".6", "100", ".03", 1100)
    ex1 = fill("exit", "Sell", ".4", "110", ".022", 2000)
    ex2 = fill("exit", "Sell", ".6", "110", ".033", 2100)
    missing_fill = en2 if missing == "entry" else ex2
    rows = [r for r in (en1, en2, ex1, ex2) if r is not missing_fill]
    trade, = normalize_bybit_closed_trades([close()], rows)
    assert trade["entry_leg"]["fee_known"] is (missing != "entry")
    assert trade["exit_leg"]["fee_known"] is (missing != "exit")
    assert trade["total_fee_known"] is False
    assert trade["net_pnl_known"] and trade["net_pnl_usd"] == 9.895
    without_native, = normalize_bybit_closed_trades([close(closedPnl="")], rows)
    assert not without_native["net_pnl_known"]
    with_native, = normalize_bybit_closed_trades([close(openFee=".05", closeFee=".055")], rows)
    assert with_native["total_fee_known"] and with_native["total_fee_usd"] == .105

    settled, = normalize_bybit_closed_trades([close()], [*rows, missing_fill])
    assert settled["total_fee_known"] and settled["total_fee_usd"] == .105


def test_split_close_checks_each_batch_and_apportions_a_reversal_fill():
    rows = [fill("entry", "Buy", "1", "100", ".05", 1000),
            fill("first", "Sell", ".4", "110", ".022", 2000),
            fill("last", "Sell", ".5", "110", ".0275", 3000)]
    closes = [close("first", ".4", 2100, closedPnl="3.958"), close("last", ".6", 3300, closedPnl="5.937")]
    partial, = normalize_bybit_closed_trades(closes, rows)
    assert [b["fee_known"] for b in partial["exit_batches"]] == [True, False]
    assert not partial["total_fee_known"] and partial["net_pnl_usd"] == 9.895
    # Only .1 of a .2-unit reversal closes this LONG. Its other half opens a SHORT.
    rows.append(fill("last", "Sell", ".2", "110", ".011", 3100, closed=".1"))
    trade, = normalize_bybit_closed_trades(closes, rows)
    assert [b["gross_fee_usd"] for b in trade["exit_batches"]] == [.022, .033]
    assert trade["total_fee_known"] and trade["total_fee_usd"] == .105


@pytest.mark.parametrize("missing", ["entry", "exit"])
def test_small_instrument_lot_is_not_lost_to_absolute_float_tolerance(missing):
    size = ".00000001"
    observed = ".0000000099"
    fills = [fill("entry", "Buy", observed if missing == "entry" else size, "100", ".001", 1000),
             fill("exit", "Sell", observed if missing == "exit" else size, "110", ".002", 2000)]
    trade, = normalize_bybit_closed_trades([close(qty=size)], fills)
    assert not trade[f"{missing}_leg"]["fee_known"]


def test_repeated_execution_cannot_substitute_the_missing_half_of_an_order():
    en = fill("entry", "Buy", "1", "100", ".05", 1000)
    half = fill("exit", "Sell", ".5", "110", ".0275", 2000)
    trade, = normalize_bybit_closed_trades([close()], [en, half, dict(half)])
    assert not trade["total_fee_known"]
    assert trade["exit_leg"]["gross_fee_usd"] == .0275


def test_partial_close_uses_pooled_entry_cost_and_preserves_native_net():
    # A single close of half the position releases half the accrued entry cost.
    rows = [fill("low_fee", "Buy", "1", "100", ".01", 1000),
            fill("high_fee", "Buy", "1", "100", ".09", 1100),
            fill("exit", "Sell", ".4", "110", ".022", 2000)]
    trade, = normalize_bybit_closed_trades([close()], rows, rebate_ratio=.2)
    assert trade["entry_leg"]["fee_known"] and trade["entry_leg"]["gross_fee_usd"] == .05
    assert not trade["exit_leg"]["fee_known"]
    assert not trade["position_events"]
    assert trade["net_pnl_known"] and trade["net_pnl_usd"] == 9.895
