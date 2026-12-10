"""Cash allocations, fee offsets and balance estimates have different evidence."""
import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore
from test_native_position_costs import BASE
from test_scaleout_cycle_evidence import START
from test_split_fee_precision import write_fees


def build(store, venue, time_ms):
    adapter = build_default_registry().get(venue)
    bundle = adapter.build_venue_ledger(store, journals={}, now_s=time_ms / 1000)
    trade, = bundle.trades
    return trade, bundle


@pytest.mark.parametrize("evidence", ["funding_balance", "internal_transfer", "none"])
def test_easicoin_inferred_rebate_is_excluded_from_actual_pnl(tmp_path, evidence):
    store = LedgerStore(tmp_path)
    write_fees(store, "easicoin", ("0.2", "0.1", "0.1"))
    scope = store.venue_scope("easicoin")
    when = START + 86400_000
    if evidence == "internal_transfer":
        transfer = {"id": "cash", "time": when, "coin": "USDT", "amount": ".2",
                    "from_wallet": "FUNDING", "to_wallet": "FUTURES", "transfer_status": "1"}
        scope.upsert_records("transfers", [transfer], key_fn=lambda r: r["id"], ts_fn=lambda r: r["time"])
    if evidence == "funding_balance":
        live = scope.get_kv("live_bundle")
        live["funding_balances"] = [{"coin": "USDT", "balance": ".2"}]
        scope.set_kv("live_bundle", live)
    trade, bundle = build(store, "easicoin", when + 86400_000)
    estimate = 0.2 if evidence != "none" else 0
    assert (trade["settled_rebate_usd"], trade["pending_rebate_usd"]) == (0, estimate)
    assert trade.get("rebate_basis") == ("estimate" if estimate else None)
    assert trade["realized_net_pnl_usd"] == trade["book_pnl_usd"]
    assert trade["net_pnl_usd"] == pytest.approx(trade["book_pnl_usd"] + estimate)
    assert trade["entry_leg"]["settled_at"] == trade["exit_leg"]["settled_at"] == ""
    assert trade["rebate_status"] == ("PENDING" if estimate else "NONE")
    futures, = [s for s in bundle.reconcile_streams if s["key"] == "easicoin_futures"]
    assert futures["amount_usd"] == pytest.approx(trade["book_pnl_usd"], abs=.005)
    assert sum(s["amount_usd"] for s in bundle.reconcile_streams) == pytest.approx(bundle.exchange_card["net_pnl_usd"])


@pytest.mark.parametrize("converted", ["0.2", None])
def test_mexc_point_offset_uses_reported_convert_value_once(tmp_path, converted):
    store = LedgerStore(tmp_path)
    write_fees(store, "mexc", ("1", "0.1", "0.1"))
    scope = store.venue_scope("mexc")
    deals = sorted(scope.load_records("deals"), key=lambda r: r["timestamp"])
    deals[0].update(feeCurrency="MXPOINT", taker=False)
    scope.upsert_records("deals", deals, key_fn=lambda r: r["id"], ts_fn=lambda r: r["timestamp"])
    if converted:
        hist, = scope.load_records("positions_history")
        hist["deductFeeList"] = [{"currency": "MXPOINT", "deductFee": "1", "convertSettleFee": converted}]
        scope.upsert_records("positions_history", [hist], key_fn=lambda r: r["positionId"], ts_fn=lambda r: r["updateTime"])
    trade, bundle = build(store, "mexc", BASE + 86400_000)
    matrix = build_default_registry().get("mexc").build_fee_matrix_row(bundle, bundle.trades)
    if converted:
        assert trade["rebate_basis"] == "fee_offset" and trade["total_rebate_usd"] == .2
        assert (matrix["gross_fee_usd"], matrix["rebate_usd"], matrix["discount_saved_usd"], matrix["net_fee_usd"]) == (.4, .2, 0, .2)
        assert matrix["maker_gross_bps"] > 0 and matrix["maker_net_bps"] == 0
        assert trade["position_events"][0]["rebate_usd"] == .2
    else:
        assert not trade["total_fee_known"] and not trade["entry_leg"]["fee_known"]
        assert trade["position_events"][0]["fee_usd"] is None
        assert trade["total_rebate_usd"] == 0 and "rebate_basis" not in trade


def test_bitget_identified_wallet_cash_is_allocated_once_across_legs(tmp_path):
    store = LedgerStore(tmp_path)
    write_fees(store, "bitget", ("0.2", "0.1", "0.1"))
    scope = store.venue_scope("bitget")
    trade, _ = build(store, "bitget", BASE + 86400_000)
    assert "rebate_basis" not in trade
    when = BASE + 86400_000
    bills = [{"_source": "v3_funding_fin", "id": key, "type": "rebate_rewards",
              "ts": when, "coin": "USDT", "amount": ".1"} for key in ["a", "b"]]
    bills.append({**bills[0], "_source": "v2_spot_tax", "spotTaxType": "rebate rewards"})
    scope.upsert_records("bills", bills, key_fn=lambda r: r["_source"] + r["id"], ts_fn=lambda r: r["ts"])
    trade, _ = build(store, "bitget", when + 86400_000)
    assert trade["rebate_basis"] == "account_allocation"
    assert trade["settled_rebate_usd"] == pytest.approx(.2)
    assert trade["entry_leg"]["rebate_usd"] + trade["exit_leg"]["rebate_usd"] == pytest.approx(.2)


def test_bitget_wallet_rebates_follow_receipt_dates_once(tmp_path):
    from opentradeledger.core.venue_primitives import fmt_ms

    store = LedgerStore(tmp_path)
    write_fees(store, "bitget", ("0.2", "0.1", "0.1"))
    scope = store.venue_scope("bitget")
    first, second = BASE + 86400_000, BASE + 20 * 86400_000
    bills = [{"_source": "v3_funding_fin", "id": str(i), "type": "rebate_rewards",
              "ts": when, "coin": "USDT", "amount": amount}
             for i, (when, amount) in enumerate([(first, ".1"), (second, "1.5")])]
    scope.upsert_records("bills", bills, key_fn=lambda r: r["id"], ts_fn=lambda r: r["ts"])
    trade, bundle = build(store, "bitget", second + 86400_000)
    assert trade["settled_rebate_usd"] == .1
    for when, amount in ((first, .1), (second, 1.5)):
        day = fmt_ms(when, "%Y-%m-%d")
        assert float(bundle.daily_components[day]["bitget_account_rebates"]) == amount
        assert float(bundle.daily_pnl[day]) == pytest.approx(amount)
    streams = {row["key"]: row["amount_usd"] for row in bundle.reconcile_streams}
    assert streams["bitget_account_rebates"] == 1.6
    assert streams["bitget_futures"] == pytest.approx(trade["book_pnl_usd"])
    assert sum(streams.values()) == pytest.approx(bundle.exchange_card["net_pnl_usd"])


@pytest.mark.parametrize("venue", ["htx", "bingx", "kucoin"])
@pytest.mark.parametrize("mode", ["wallet", "mixed", "native_only", "unpriced"])
def test_native_credit_is_separate_from_the_wallet_allocation(tmp_path, venue, mode):
    from test_scaleout_cycle_evidence import _snapshot
    store = LedgerStore(tmp_path)
    snap = _snapshot(venue, [(2, 100, 0), (-1, 110, 10), (-1, 120, 20)])
    fee_key = {"htx": "trade_fee", "bingx": "commission", "kucoin": "fee"}[venue]
    fills = snap.get("matches") or snap["fills"]
    if mode in {"mixed", "native_only"}:
        fills[0][fee_key] = -.2 if venue == "kucoin" else .2
    coin = "BTC" if mode == "unpriced" else "USDT"
    stream, bill = {
        "htx": ("financials", {"type": 29, "asset": coin, "id": 1, "amount": ".04", "ts": START}),
        "bingx": ("income", {"incomeType": "FEE_REBATE", "asset": coin, "tranId": 1, "income": ".04", "time": START}),
        "kucoin": ("tx_history", {"type": "REBATE", "status": "COMPLETED", "currency": coin,
                                   "offset": 1, "amount": ".04", "time": START}),
    }[venue]
    snap[stream] = [] if mode == "native_only" else [bill, bill.copy()]
    if venue == "kucoin":
        snap[stream].append({**bill, "offset": 2, "currency": "USDT", "amount": 5, "status": "PENDING"})
    store.upsert_plugin_snapshot(venue, snap)
    trade, _ = build(store, venue, START + 86400_000)
    allocated = .04 if mode in {"mixed", "wallet"} else 0
    assert trade.get("account_allocated_rebate_usd", 0) == pytest.approx(allocated)
    own_credit = .2 if venue != "kucoin" and mode in {"mixed", "native_only"} else 0
    assert trade["total_rebate_usd"] == pytest.approx(allocated + own_credit)
    assert trade.get("rebate_basis") == ("account_allocation" if allocated and not own_credit else None)
    assert trade["rebate_status"] == ("SETTLED" if allocated or own_credit else "NONE")
    assert not trade["entry_leg"]["settled_at"] and not trade["exit_leg"]["settled_at"]


def test_kucoin_signed_maker_fee_cannot_multiply_wallet_cash(tmp_path):
    from test_scaleout_cycle_evidence import _snapshot
    store = LedgerStore(tmp_path)
    snap = _snapshot("kucoin", [(2, 100, 0), (-1, 110, 10), (-1, 120, 20)])
    snap["fills"][0]["fee"] = "-0.19"
    # The exchange reports the net fee as 0.01, while the two exit fees cost 0.20.
    for row in snap["history_positions"]:
        row["tradeFee"] = "0.005"
    snap["tx_history"] = [{"offset": "1", "time": START, "type": "REBATE",
                           "status": "COMPLETED", "currency": "USDT", "amount": ".01"}]
    store.upsert_plugin_snapshot("kucoin", snap)
    trade, _ = build(store, "kucoin", START + 86400_000)
    assert trade["entry_leg"]["gross_fee_usd"] == pytest.approx(-.19)
    assert trade["entry_leg"]["rebate_usd"] == 0
    assert trade["total_rebate_usd"] == pytest.approx(.01)
    assert trade["exit_leg"]["rebate_usd"] == pytest.approx(.01)
    assert sum(b["rebate_usd"] for b in trade["exit_batches"]) == pytest.approx(.01)
