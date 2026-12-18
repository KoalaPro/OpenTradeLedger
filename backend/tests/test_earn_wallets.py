"""An Earn position can be a separate wallet, or detail inside an already reported total."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from opentradeledger.adapters.binance.earn import flexible_positions
from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
from opentradeledger.adapters.bybit.sync import extract_bybit_snapshot_activity
from opentradeledger.adapters.kucoin.client import KucoinReadOnlyClient
from opentradeledger.adapters.kucoin.sync import extract_kucoin_snapshot_activity
from opentradeledger.adapters.okx.client import OkxReadOnlyClient
from opentradeledger.adapters.okx.sync import extract_okx_snapshot_activity
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


def dashboard(tmp_path, venue, data):
    store = LedgerStore(tmp_path)
    key = "live_bundle" if venue in {"binance", "bitget", "mexc", "easicoin"} else "snapshot"
    store.venue_scope(venue).set_kv(key, data)
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)
    return service.get_dashboard(range_key="all")


@pytest.mark.parametrize("venue,asset,source,read", [
    ("okx", "XNVDA", {"balances": [{"totalEq": "10", "details": [
        {"ccy": "XNVDA", "eq": "1", "eqUsd": "10"}]}], "funding": [{"ccy": "XNVDA", "bal": "1"}]},
     extract_okx_snapshot_activity),
    ("bybit", "NVDAX", {"wallet": {"list": [{"totalEquity": "10", "coin": [
        {"coin": "NVDAX", "walletBalance": "1", "usdValue": "10"}]}]},
        "funding": {"balance": [{"coin": "NVDAX", "walletBalance": "1"}]}}, extract_bybit_snapshot_activity),
    ("kucoin", "NVDAX", {"spot_accounts": [{"currency": "NVDAX", "type": "trade", "balance": "2"}]},
     extract_kucoin_snapshot_activity),
])
def test_separate_wallets_keep_all_units_once(tmp_path, venue, asset, source, read):
    snap = {**source, "earn_balances": {asset: "1", "BTC": ".01"}, "tickers": {asset: 10, "BTC": 100}}
    assert read(snap)[0] == 31
    dash = dashboard(tmp_path, venue, snap)
    assert dash["summary"]["total_equity_usd"] == 31
    assert sum(dash["equity_breakdown"].values()) == 31
    assert [(r["asset"], r["wallet_type"], r["qty"]) for r in dash["spot_wallet_balances"]] == [("BTC", "EARN", .01)]
    (stock,) = dash["extensions"]["stocks"]["holdings"]
    assert (stock["symbol"], stock["shares"], stock["market_value_usd"]) == (asset, 3, 30)


@pytest.mark.parametrize("venue,asset,source", [
    ("binance", "NVDAB", {"wallet_balances": [{"walletName": "Spot", "balance": "10"},
                                             {"walletName": "Earn", "balance": "21"}],
                           "spot_balances": [{"asset": "NVDAB", "free": "1"},
                                             {"asset": "LDNVDAB", "free": "2"}, {"asset": "LDBTC", "free": ".01"}]}),
    ("bitget", "NVDAON", {"account_mode": "CLASSIC", "classic_balances": [{"usdtBalance": "31"}],
                           "spot_assets": [{"coin": "NVDAON", "available": ".5", "frozen": ".5"}]}),
])
def test_earn_detail_does_not_increase_wallet_total(tmp_path, venue, asset, source):
    snap = {**source, "spot_tickers": {asset: "10", "BTC": "100"}, "earn_balances": {asset: "2", "BTC": ".01"}}
    dash = dashboard(tmp_path, venue, snap)
    assert dash["summary"]["total_equity_usd"] == 31
    assert [(r["asset"], r["qty"]) for r in dash["spot_holdings"]] == [("BTC", .01)]
    (stock,) = dash["extensions"]["stocks"]["holdings"]
    assert (stock["symbol"], stock["shares"], stock["market_value_usd"]) == (asset, 3, 30)


@pytest.mark.asyncio
async def test_earn_readers_count_principal_once_only():
    okx = SimpleNamespace(request_readonly=AsyncMock(return_value=[
        {"ccy": "BTC", "amt": "2", "loanAmt": "1.5", "pendingAmt": ".5", "earnings": ".1"}]))
    assert await OkxReadOnlyClient.get_earn_balances(okx) == {"BTC": "2"}
    okx.request_readonly.assert_awaited_once_with("GET", "/api/v5/finance/savings/balance")
    bybit = SimpleNamespace(request_readonly=AsyncMock(return_value={"list": [
        {"coin": "BTC", "amount": "2", "claimableYield": ".1"}, {"coin": "ETH", "amount": "0"}]}))
    assert await BybitReadOnlyClient.get_earn_balances(bybit) == {"BTC": "2"}
    bybit.request_readonly.assert_awaited_once_with("GET", "/v5/earn/position", {"category": "FlexibleSaving"})
    item = {"orderId": "1", "currency": "BTC", "holdAmount": "2", "redeemingAmount": "1"}
    kucoin = SimpleNamespace(request_readonly=AsyncMock(side_effect=[
        {"items": [item], "totalPage": 2}, {"items": [item, {**item, "orderId": "2"}], "totalPage": 2}]))
    assert await KucoinReadOnlyClient.get_earn_balances(kucoin) == {"BTC": "4"}
    binance = SimpleNamespace(_safe_get=AsyncMock(return_value={
        "total": 1, "rows": [{"asset": "BTC", "totalAmount": "2", "collateralAmount": "1"}]}))
    assert await flexible_positions(binance, []) == {"BTC": "2"}
    bitget = SimpleNamespace(_safe_get=AsyncMock(return_value={
        "resultList": [{"productCoin": "BTC", "holdAmount": "2", "totalProfit": ".1", "status": "in_holding"}]}))
    assert await BitgetReadOnlyClient._flexible_savings(bitget, []) == {"BTC": "2"}


@pytest.mark.parametrize("venue,asset,source", [
    ("bingx", "NVDAX", {"spot_balances": [{"asset": "NVDAX", "balance": "2", "free": "1", "locked": "1"}]}),
    ("htx", "NVDA", {"spot_balances": [{"currency": "nvda", "balance": "1", "type": t} for t in ("trade", "frozen")]}),
    ("mexc", "QQQON", {"spot_balances": [{"asset": "QQQON", "free": "1", "locked": "1"}]}),
])
def test_wallet_and_frozen_units_are_not_extra_assets(tmp_path, venue, asset, source):
    dash = dashboard(tmp_path, venue, {**source, "tickers": {asset: 10}, "spot_tickers": {asset: 10}})
    assert dash["summary"]["total_equity_usd"] == 20
    (stock,) = dash["extensions"]["stocks"]["holdings"]
    assert (stock["symbol"], stock["shares"], stock["market_value_usd"]) == (asset, 2, 20)
    assert not dash["spot_holdings"] and not dash["spot_wallet_balances"]


def test_small_position_is_classified_before_overview_filter(tmp_path):
    dash = dashboard(tmp_path, "kucoin", {
        "spot_accounts": [{"type": "earn", "currency": "NVDAX", "balance": ".01"}],
        "earn_balances": {"NVDAX": ".01"}, "tickers": {"NVDAX": 10},
    })
    (stock,) = dash["extensions"]["stocks"]["holdings"]
    assert stock["shares"] == .01 and stock["market_value_usd"] == .1
    assert dash["summary"]["total_equity_usd"] == .1


def test_easicoin_spot_and_funding_wallet_totals_include_frozen_once(tmp_path):
    dash = dashboard(tmp_path, "easicoin", {
        "funding_balances": [{"coin": "USDT", "total_equity": "12", "available_balance": "8"}],
        "spot_balances": [{"token_name": "USDT", "balance": "10", "available": "7"}],
    })
    assert dash["summary"]["total_equity_usd"] == 22
    assert sum(r["qty"] for r in dash["spot_wallet_balances"]) == 22
