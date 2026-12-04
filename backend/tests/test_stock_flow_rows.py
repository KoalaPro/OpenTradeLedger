from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.stock_flows import equity_fill_row, ordered_stock_flows, unique_stock_flows

META = AdapterMeta(venue_id="mexc", display_name="MEXC", display_name_zh="MEXC", color_token="mexc")
ARGS = dict(symbol="QQQON", trade_id="001", time_ms=1794504600000, side="buy", qty="0.125",
            price="84", quote_asset="USDT", fee="0", fee_asset="USDT")


def test_debit_credit_original_fee_and_exact_quantity():
    row = equity_fill_row(META, **ARGS)
    assert row["change"] == "+0.125 QQQON / -10.50 USDT"
    assert row["fee_detail"] == "0 USDT" and row["type_zh"] == "买入"
    sell = equity_fill_row(META, **{**ARGS, "side": "SELL", "quote_amount": "10.49873", "fee": "0.000002"})
    assert sell["change"] == "-0.125 QQQON / +10.49873 USDT"
    assert sell["fee_detail"] == "0.000002 USDT"


def test_invalid_records_do_not_become_stock_activity():
    for overrides in ({"time_ms": 0}, {"trade_id": ""}, {"side": "settle"}, {"qty": "NaN"},
                      {"qty": "Infinity"}, {"qty": -1}):
        assert equity_fill_row(META, **{**ARGS, **overrides}) is None
    row = equity_fill_row(META, **{**ARGS, "quote_amount": None, "price": None, "fee": None, "trade_id": 0})
    assert row["change"] == "+0.125 QQQON" and "fee_detail" not in row


def test_replays_only_collapse_identical_id_within_one_account():
    row = equity_fill_row(META, **ARGS)
    other = equity_fill_row(META, **{**ARGS, "trade_id": 2})
    old = {"time_str": "2026-11-01 08:00", "symbol": "ANT", "change": "1 Shares"}
    ipo = {"time_str": "IPO / Launchpad", "change": "-10 USDT"}
    rows = unique_stock_flows([old, row, ipo, other, dict(row, fee_detail="0.01 MX")])
    assert len(rows) == 4
    assert [x["fee_detail"] for x in rows if x.get("flow_id") == row["flow_id"]] == ["0.01 MX"]
    merged = ordered_stock_flows([*rows, dict(row, venue_id="mexc_2")])
    assert merged[-2:] == [old, ipo]
    assert len(merged) == 5
