import pytest

from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.adapters.spot_trade_activity import spot_trade_cash_rows
from opentradeledger.adapters.stock_channels import classify_spot_stock_token, spot_token_holding
from opentradeledger.adapters.stock_transfers import stock_transfer_rows


@pytest.mark.parametrize(("asset", "ticker"), [("TENCENTB", "00700"), ("MINIMAXB", "00100"), ("ZHIPUB", "02513")])
def test_hk_bstock_old_wallet_fills_and_deposits_keep_listing_market(asset, ticker):
    meta = build_default_registry().get("binance").meta
    identity = classify_spot_stock_token(asset, exchange="BINANCE")
    assert identity["stock_market"] == "HK" and identity["underlying"] == ticker
    holding = spot_token_holding(identity, 2, 60, venue_id="binance", venue_name="Binance", venue_name_zh="币安")
    assert holding["stock_market"] == "HK" and "港股" in holding["channel_zh"]
    fill = {"id":"4", "time":1796486400000, "isBuyer":True, "qty":"2", "price":"30", "symbol":asset+"USDT"}
    deposit = {"cf_type":"DEPOSIT", "time_ms":1796486400000, "asset":asset, "amount":"1", "raw":{"status":1,"id":"7"}}
    assert spot_trade_cash_rows(meta, {asset:[fill]}, {})[0]["stock_market"] == "HK"
    assert stock_transfer_rows(meta, {"cashflows":[deposit]})[0]["stock_market"] == "HK"
    assert classify_spot_stock_token(asset, exchange="GATE") is None
