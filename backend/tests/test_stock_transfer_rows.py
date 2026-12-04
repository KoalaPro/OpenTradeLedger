from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.stock_listings import VENUE_STOCK_LISTINGS
from opentradeledger.adapters.stock_transfers import stock_transfer_rows
from opentradeledger.adapters.stock_flows import unique_stock_flows
import pytest

NOW = 1796340000000


@pytest.mark.parametrize("venue,stream,raw", [
    ("binance","cashflows",dict(cf_type="DEPOSIT", time_ms=NOW, amount="1.25", raw={"id":"d1","status":1})),
    ("mexc","transfers",dict(_source="spot_deposit", _time_ms=NOW, amount="1.25", status=5, id="d1")),
    ("okx","deposits",dict(depId="d1",state="2",ts=str(NOW),amt="1.25")),
    ("bybit","deposits",dict(id="d1",status="3",successAt=str(NOW),amount="1.25")),
    ("htx","deposits",{"id":"d1","state":"safe","created-at":NOW,"amount":"1.25"}),
    ("kucoin","deposits",dict(walletTxId="d1",status="SUCCESS",createdAt=NOW,amount="1.25")),
    ("bingx","deposits",dict(id="d1",status=6,insertTime=NOW,amount="1.25")),
])
def test_confirmed_transfer_has_original_quantity_and_receipt(venue,stream,raw):
    symbol = next(iter(VENUE_STOCK_LISTINGS[venue.upper()]))
    meta = AdapterMeta(venue_id=venue,display_name=venue,display_name_zh=venue,color_token=venue)
    def event(asset):
        return dict(raw, coin=asset, ccy=asset, asset=asset, currency=asset)
    rows = unique_stock_flows(stock_transfer_rows(meta,{stream: [event(symbol),event(symbol),event("BTC")]}))
    assert len(rows)==1
    assert rows[0]["change"] == f"+1.25 {symbol}" and rows[0]["type"]=="Deposit" and rows[0]["time_ms"]==NOW


def test_unsettled_unidentified_and_noncash_status_do_not_create_receipts():
    m=AdapterMeta(venue_id="mexc",display_name="MEXC",display_name_zh="MEXC",color_token="mexc")
    good=dict(_source="spot_withdraw",_time_ms=NOW,coin="QQQON",amount="0.12",transactionFee="0.001",status=7,id="wd1")
    rows=stock_transfer_rows(m, {"transfers":[good,dict(good,status=3),dict(good,id=""),dict(good,_source="fut_transfer")]})
    assert len(rows)==1 and rows[0]["change"]=="-0.12 QQQON" and rows[0]["fee_detail"]=="0.001 QQQON"


def test_only_identified_hypercore_token_and_own_wallet_movements_are_shown():
    meta = AdapterMeta(venue_id="hyperliquid", display_name="Hyperliquid", display_name_zh="Hyperliquid", color_token="hl")
    event = {"type":"spotTransfer", "user":"alice", "destination":"bob", "token":"QQQX", "tokenIndex":847, "amount":"0.10"}
    ledger = [{"hash":"1", "time":NOW, "delta":event},
              {"hash":"2", "time":NOW, "delta":dict(event,tokenIndex=1)},
              {"hash":"3", "time":NOW, "delta":dict(event,user="other")}]
    rows = stock_transfer_rows(meta,{"ledger_updates":ledger,"wallet_address":"alice"})
    assert len(rows) == 1 and rows[0]["change"] == "-0.1 QQQX" and rows[0]["type"] == "Transfer Out"
