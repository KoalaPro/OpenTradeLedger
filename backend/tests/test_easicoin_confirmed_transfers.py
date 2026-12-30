from decimal import Decimal

from opentradeledger.adapters.easicoin.accounting import _build_easicoin_closed_records
from opentradeledger.adapters.easicoin.rebates import rebate_transfers, allocate_confirmed
from opentradeledger.core.store import LedgerStore


def test_confirmed_transfer_is_account_scoped_and_conserved(tmp_path):
    s = LedgerStore(tmp_path).venue_scope("easicoin")
    s.set_kv("account_uid", "owner")
    row = dict(time=1710000000000, amount="2.95", coin="USDT", from_wallet="FUNDING",
               to_wallet="TRADING", transfer_status="1")
    def options(rows):
        return rebate_transfers(s, rows)
    option, = options([row])
    assert not option["confirmed"]
    assert options([row, row]) == []
    assert options([{**row, "transfer_status": "0"}]) == []
    s.set_kv("confirmed_rebate_transfers", {option["key"]: True})
    confirmed, = options([row])
    assert confirmed["confirmed"]
    records = [dict(record_key=str(i), close_time_ms=stamp, entry_leg={"gross_fee_usd": 1},
                    exit_leg={"gross_fee_usd": 2}) for i, stamp in enumerate([1700000000000, 1705000000000, 1720000000000])]
    allocated = allocate_confirmed(records, [confirmed])
    assert sum(v for (key, leg), entries in allocated.items() for _, v in entries) == Decimal("2.95")
    assert {key for key, leg in allocated} == {"0", "1"}
    assert allocate_confirmed(records, [confirmed]) == allocated
    assert allocate_confirmed(records, [option]) == {}
    s.set_kv("account_uid", "different")
    assert not options([row])[0]["confirmed"]


def test_funding_receipt_requires_matching_position_and_settlement():
    t = 1710000000
    def fill(ref, when, side, kind, price, fee, closed=0, link="p"):
        return dict(exec_id=ref, order_id=ref, symbol="ETHUSDT", exec_time=when, side=side, exec_type=kind,
                    exec_qty="1", closed_size=closed, exec_price=price, exec_value=price, exec_fee=fee,
                    pz_link_id=link, liquidity_type="taker")
    fills = [fill("open", t, "Sell", "Trade", 100, ".05"),
             fill("fund", t+50, "Sell", "Funding", 99, ".02"),
             fill("other", t+50, "Sell", "Funding", 99, ".02", link="elsewhere"),
             fill("close", t+100, "Buy", "Trade", 98, ".049", 1)]
    close = dict(symbol="ETHUSDT", order_id="close", side="Buy", closed_size="1",
                 cum_entry_value="100", cum_exit_value="98", avg_entry_price="100", avg_exit_price="98",
                 updated_at=t+100, created_at=t+100, closed_pnl="1.881")
    def record(payments, statement):
        return _build_easicoin_closed_records(closed_pnl_rows=[statement], fills=payments, orders=[], journals={})[0]
    r = record(fills, close)
    assert r["funding_pnl_usd"] == -.02 and r["settlement_adjustment_usd"] == 0
    assert sum(r["funding_by_day"].values()) == -.02
    assert record(fills, {**close, "funding_fee": "-0.02"})["funding_pnl_usd"] == -.02
    assert record([f for f in fills if f["exec_id"] != "fund"], close)["funding_pnl_usd"] == 0



def test_dashboard_omits_transfer_candidates_and_api_has_no_confirmation_route(tmp_path):
    from fastapi.testclient import TestClient
    from opentradeledger.api.app import create_app
    from opentradeledger.adapters.registry import build_default_registry

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("easicoin")
    scope.set_kv("account_uid", "owner")
    row = dict(time=1710000000000, amount="2.95", coin="USDT", from_wallet="FUNDING",
               to_wallet="TRADING", transfer_status="1")
    scope.upsert_records("transfers", [row], key_fn=lambda r: "tx", ts_fn=lambda r: r["time"])
    adapter = build_default_registry().get("easicoin")
    bundle = adapter.build_venue_ledger(store, journals={}, now_s=1710000100)
    assert "rebate_transfers" not in bundle.fee_context
    assert "rebate_transfers" not in adapter.build_fee_matrix_row(bundle, [])
    app = create_app(data_dir=tmp_path, require_auth=False, auto_prompt_setup=False, enable_background_sync=False)
    assert not any("rebate-transfers" in getattr(route, "path", "") for route in app.routes)
    with TestClient(app) as client:
        assert client.put("/api/v1/easicoin/easicoin/rebate-transfers/example?confirmed=true").status_code in {404, 405}


def test_fresh_closed_trade_does_not_dilute_observed_rebate_rate_with_residual_funding():
    from opentradeledger.adapters.easicoin.reconciliation import (
        EC_PENDING_REBATE_WINDOW_SEC,
        _reconcile_easicoin_rebates_and_principal,
    )

    def make_rec(key: str, open_s: int, close_s: int, fee: Decimal, closed_pnl: Decimal):
        half = fee / Decimal("2")
        return {
            "record_key": key,
            "open_time_sec": open_s,
            "close_time_sec": close_s,
            "close_time_ms": close_s * 1000,
            "gate_book_pnl_usd": float(closed_pnl),
            "total_fee_usd": float(fee),
            "_raw_closed_pnl": closed_pnl,
            "_raw_total_fee": fee,
            "_raw_entry_fee": half,
            "_raw_exit_fee": fee - half,
            "_raw_entry_maker_fee": Decimal("0"),
            "_raw_exit_maker_fee": Decimal("0"),
            "entry_leg": {"gross_fee_usd": float(half), "maker_fee_usd": 0.0},
            "exit_leg": {"gross_fee_usd": float(fee - half), "maker_fee_usd": 0.0},
        }

    t_old = 1795000000
    t_tx = 1795193043
    t_new = 1798528898
    now_fresh = float(t_new + 3600)
    transfers = [
        {"time": 1791294587000, "coin": "USDT", "amount": "1161.87", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
        {"time": t_tx * 1000, "coin": "USDT", "amount": "22.95", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
    ]
    confirmed = [{"key": "k1", "time_ms": t_tx * 1000, "amount": "22.95", "confirmed": True}]

    # Within 36h settlement window, small residual funding balance (0.34 U) must NOT dilute 70% to 57.1%
    recs_fresh = [
        make_rec("old", t_old - 3600, t_old, Decimal("32.78571429"), Decimal("-10")),
        make_rec("new", t_new - 3600, t_new, Decimal("7.9770"), Decimal("36.3348")),
    ]
    _, rate_fresh, _ = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=recs_fresh,
        easicoin_transfers=transfers,
        ec_funding_usdt_usd=Decimal("0.3389"),
        ec_spot_usdt_usd=Decimal("0"),
        ec_futures_equity_usd=Decimal("1200"),
        ec_unrealized_usd=Decimal("0"),
        now_f=now_fresh,
        confirmed_transfers=confirmed,
    )
    assert abs(rate_fresh - Decimal("0.70")) < Decimal("0.001")
    assert recs_fresh[1]["rebate_state"] == "PENDING"
    assert abs(recs_fresh[1]["effective_rebate_pct"] - 70.0) < 0.1
    assert abs(recs_fresh[1]["pending_rebate_usd"] - 5.5839) < 0.01

    # Once EasiCoin credits +5.5839 U into Funding Wallet (0.3389 -> 5.9228 U),
    # the trade automatically flips from PENDING to SETTLED without manual transfer/click
    recs_arrived = [
        make_rec("old", t_old - 3600, t_old, Decimal("32.78571429"), Decimal("-10")),
        make_rec("new", t_new - 3600, t_new, Decimal("7.9770"), Decimal("36.3348")),
    ]
    _, rate_arrived, _ = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=recs_arrived,
        easicoin_transfers=transfers,
        ec_funding_usdt_usd=Decimal("5.9228"),
        ec_spot_usdt_usd=Decimal("0"),
        ec_futures_equity_usd=Decimal("1200"),
        ec_unrealized_usd=Decimal("0"),
        now_f=float(t_new + 21 * 3600),
        confirmed_transfers=confirmed,
        funding_usdt_events=[{"ms": (t_new + 20 * 3600) * 1000, "delta": 5.5839, "balance": 5.9228}],
    )
    assert abs(rate_arrived - Decimal("0.70")) < Decimal("0.001")
    assert recs_arrived[1]["rebate_state"] == "SETTLED"
    assert recs_arrived[1]["rebate_basis"] == "account_allocation"
    assert abs(recs_arrived[1]["settled_rebate_usd"] - 5.5839) < 0.01
    assert recs_arrived[1]["pending_rebate_usd"] == 0.0
    assert abs(recs_arrived[1]["realized_net_pnl_usd"] - (36.3348 + 5.5839)) < 0.01

    # Once past the 36h settlement window with no rebate arriving, rate converges to observed total pool
    recs_expired = [
        make_rec("old", t_old - 3600, t_old, Decimal("32.78571429"), Decimal("-10")),
        make_rec("new", t_new - 3600, t_new, Decimal("7.9770"), Decimal("36.3348")),
    ]
    _, rate_expired, _ = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=recs_expired,
        easicoin_transfers=transfers,
        ec_funding_usdt_usd=Decimal("0.3389"),
        ec_spot_usdt_usd=Decimal("0"),
        ec_futures_equity_usd=Decimal("1200"),
        ec_unrealized_usd=Decimal("0"),
        now_f=float(t_new + EC_PENDING_REBATE_WINDOW_SEC + 600),
        confirmed_transfers=confirmed,
    )
    assert rate_expired < Decimal("0.60")


def test_small_deposit_transfer_does_not_inflate_observed_rebate_rate():
    from opentradeledger.adapters.easicoin.reconciliation import (
        _reconcile_easicoin_rebates_and_principal,
    )

    def make_rec(key: str, open_s: int, close_s: int, fee: Decimal, closed_pnl: Decimal):
        half = fee / Decimal("2")
        return {
            "record_key": key,
            "open_time_sec": open_s,
            "close_time_sec": close_s,
            "close_time_ms": close_s * 1000,
            "gate_book_pnl_usd": float(closed_pnl),
            "total_fee_usd": float(fee),
            "_raw_closed_pnl": closed_pnl,
            "_raw_total_fee": fee,
            "_raw_entry_fee": half,
            "_raw_exit_fee": fee - half,
            "_raw_entry_maker_fee": Decimal("0"),
            "_raw_exit_maker_fee": Decimal("0"),
            "entry_leg": {"gross_fee_usd": float(half), "maker_fee_usd": 0.0},
            "exit_leg": {"gross_fee_usd": float(fee - half), "maker_fee_usd": 0.0},
        }

    t_old = 1795000000
    t_tx = 1795193043
    t_new = 1798528898
    confirmed = [{"key": "k1", "time_ms": t_tx * 1000, "amount": "22.95", "confirmed": True}]

    # Case A: All rebates already settled; user deposits 5 U and transfers 5 U FUNDING->TRADING
    # Must count 5 U as principal and keep observed rebate rate at 70.0%
    recs_a = [make_rec("old", t_old - 3600, t_old, Decimal("32.78571429"), Decimal("-10"))]
    transfers_a = [
        {"time": 1791294587000, "coin": "USDT", "amount": "1161.87", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
        {"time": t_tx * 1000, "coin": "USDT", "amount": "22.95", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
        {"time": (t_tx + 3600) * 1000, "coin": "USDT", "amount": "5.00", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
    ]
    principal_a, rate_a, _ = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=recs_a,
        easicoin_transfers=transfers_a,
        ec_funding_usdt_usd=Decimal("0"),
        ec_spot_usdt_usd=Decimal("0"),
        ec_futures_equity_usd=Decimal("1180"),
        ec_unrealized_usd=Decimal("0"),
        now_f=float(t_tx + 7200),
        confirmed_transfers=confirmed,
    )
    assert abs(rate_a - Decimal("0.70")) < Decimal("0.001")
    assert abs(principal_a - Decimal("1166.87")) < Decimal("0.01")

    # Case B: 5.5839 U rebate earned on new trade; user transfers 10 U (rebate + small deposit)
    # Must split into ~5.5839 U rebate + ~4.4161 U principal without inflating 70.0% rate
    recs_b = [
        make_rec("old", t_old - 3600, t_old, Decimal("32.78571429"), Decimal("-10")),
        make_rec("new", t_new - 3600, t_new, Decimal("7.9770"), Decimal("36.3348")),
    ]
    transfers_b = [
        {"time": 1791294587000, "coin": "USDT", "amount": "1161.87", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
        {"time": t_tx * 1000, "coin": "USDT", "amount": "22.95", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
        {"time": (t_new + 7200) * 1000, "coin": "USDT", "amount": "10.00", "from_wallet": "FUNDING", "to_wallet": "TRADING", "transfer_status": "1"},
    ]
    principal_b, rate_b, _ = _reconcile_easicoin_rebates_and_principal(
        ec_closed_records=recs_b,
        easicoin_transfers=transfers_b,
        ec_funding_usdt_usd=Decimal("0"),
        ec_spot_usdt_usd=Decimal("0"),
        ec_futures_equity_usd=Decimal("1225"),
        ec_unrealized_usd=Decimal("0"),
        now_f=float(t_new + 10800),
        confirmed_transfers=confirmed,
    )
    assert abs(rate_b - Decimal("0.70")) < Decimal("0.001")
    assert abs(principal_b - Decimal("1166.2861")) < Decimal("0.01")
    assert recs_b[1]["rebate_state"] == "SETTLED"
    assert abs(recs_b[1]["settled_rebate_usd"] - 5.5839) < 0.01

