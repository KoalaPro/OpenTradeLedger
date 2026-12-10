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



def test_confirmation_route_replays_only_the_original_transfer(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from opentradeledger.api.app import create_app
    from opentradeledger.core.ledger_service import LedgerService

    store = LedgerStore(tmp_path)
    account = store.venue_scope("easicoin")
    account.set_kv("account_uid", "owner")
    transfer = dict(time=1710000000000, coin="USDT", amount="2.95", transfer_status="1",
                    from_wallet="FUNDING", to_wallet="TRADING")
    account.upsert_records("transfers", [transfer], key_fn=lambda r: "tx", ts_fn=lambda r: r["time"])
    opt, = rebate_transfers(account, [transfer])
    route = "/api/v1/easicoin/easicoin/rebate-transfers/" + opt["key"]
    monkeypatch.setattr(LedgerService, "is_demo_active", lambda self: True)
    with TestClient(create_app(data_dir=tmp_path, require_auth=False, auto_prompt_setup=False, enable_background_sync=False)) as app:
        assert app.put(route, params={"confirmed": True}).status_code == 409
        monkeypatch.setattr(LedgerService, "is_demo_active", lambda self: False)
        for flag in (True, True, False, True):
            response = app.put(route, params={"confirmed": flag})
            assert response.json() == {"confirmed": flag}
            assert rebate_transfers(account, [transfer])[0]["confirmed"] == flag
        account.set_kv("account_uid", "replacement")
        assert app.put(route, params={"confirmed": True}).status_code == 409
        assert not rebate_transfers(account, [transfer])[0]["confirmed"]
