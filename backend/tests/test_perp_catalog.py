"""Tests for dynamic cross-venue stock/HK/Pre-IPO/commodity perpetual catalog recognition."""

from __future__ import annotations

from pathlib import Path

import pytest

from opentradeledger.core.perp_catalog import (
    PERP_CATALOG_KV_KEY,
    merge_shared_perp_catalog,
    parse_binance_perp_catalog,
    parse_bitget_perp_catalog,
    parse_bybit_perp_catalog,
    parse_gate_perp_catalog,
    parse_mexc_perp_catalog,
    parse_okx_perp_catalog,
    resolve_perp_category,
    sync_venue_perp_catalog,
)
from opentradeledger.core.store import LedgerStore


def test_parse_all_six_exchange_perp_catalogs():
    bn = parse_binance_perp_catalog({
        "symbols": [
            {"symbol": "BTCUSDT", "underlyingType": "COIN", "underlyingSubType": [], "contractType": "PERPETUAL"},
            {"symbol": "TENCENTUSDT", "underlyingType": "HK_EQUITY", "underlyingSubType": ["TradFi"], "contractType": "TRADIFI_PERPETUAL"},
            {"symbol": "NEWHKUSDT", "underlyingType": "HK_EQUITY", "underlyingSubType": ["TradFi"], "contractType": "TRADIFI_PERPETUAL"},
            {"symbol": "SKHYNIXUSDT", "underlyingType": "KR_EQUITY", "underlyingSubType": ["TradFi"], "contractType": "TRADIFI_PERPETUAL"},
            {"symbol": "MOONSHOTUSDT", "underlyingType": "EQUITY", "underlyingSubType": ["TradFi", "Pre-IPO"], "contractType": "TRADIFI_PERPETUAL"},
            {"symbol": "CLUSDT", "underlyingType": "COMMODITY", "underlyingSubType": ["TradFi"], "contractType": "TRADIFI_PERPETUAL"},
            {"symbol": "TSLAUSDT", "underlyingType": "EQUITY", "underlyingSubType": ["TradFi"], "contractType": "TRADIFI_PERPETUAL"},
        ]
    })
    assert "BTC_USDT" not in bn
    assert bn["TENCENT_USDT"] == "HK_EQUITY"
    assert bn["NEWHK_USDT"] == "HK_EQUITY"
    assert bn["SKHYNIX_USDT"] == "KR_EQUITY"
    assert bn["MOONSHOT_USDT"] == "PRE_IPO"
    assert bn["CL_USDT"] == "COMMODITY"
    assert bn["TSLA_USDT"] == "US_EQUITY"

    mx = parse_mexc_perp_catalog({
        "data": [
            {"symbol": "SONYJPSTOCK_USDT", "conceptPlate": ["mc-trade-zone-jpstocks", "mc-trade-zone-Stock"]},
            {"symbol": "TSMCTWSTOCK_USDT", "conceptPlate": ["mc-trade-zone-twstocks", "mc-trade-zone-Stock"]},
            {"symbol": "HKNEWSTOCK_USDT", "conceptPlate": ["mc-trade-zone-hkstocks", "mc-trade-zone-Stock"]},
            {"symbol": "OURASTOCK_USDT", "conceptPlate": ["mc-trade-zone-preipo", "mc-trade-zone-Stock"]},
            {"symbol": "BTC_USDT", "conceptPlate": ["mc-trade-zone-mainly"]},
        ]
    })
    assert mx["SONYJPSTOCK_USDT"] == "JP_EQUITY"
    assert mx["TSMCTWSTOCK_USDT"] == "TW_EQUITY"
    assert mx["HKNEWSTOCK_USDT"] == "HK_EQUITY"
    assert mx["OURASTOCK_USDT"] == "PRE_IPO"
    assert "BTC_USDT" not in mx

    gt = parse_gate_perp_catalog({
        "BTC_USDT": {"contract_type": ""},
        "NEW_HK_USDT": {"contract_type": "stocks"},
        "XAU_USDT": {"contract_type": "metals"},
        "HK50_USDT": {"contract_type": "indices"},
    })
    assert gt == {"NEW_HK_USDT": "STOCK", "XAU_USDT": "COMMODITY", "HK50_USDT": "INDEX"}

    bg = parse_bitget_perp_catalog([
        {"symbol": "BTCUSDT", "isRwa": "NO"},
        {"symbol": "MOONSHOTUSDT", "isRwa": "YES"},
    ])
    assert bg == {"MOONSHOT_USDT": "STOCK"}

    okx = parse_okx_perp_catalog([
        {"instId": "BTC-USDT-SWAP", "instCategory": "1"},
        {"instId": "ANTHROPIC-USDT-SWAP", "instCategory": "3"},
        {"instId": "XCU-USDT-SWAP", "instCategory": "4"},
    ])
    assert okx == {"ANTHROPIC_USDT": "STOCK", "XCU_USDT": "COMMODITY"}

    bybit = parse_bybit_perp_catalog([
        {"symbol": "BTCUSDT", "symbolType": "crypto"},
        {"symbol": "NEWUSUSDT", "symbolType": "stock"},
        {"symbol": "XAUUSDT", "symbolType": "commodity"},
    ])
    assert bybit == {"NEWUS_USDT": "STOCK", "XAU_USDT": "COMMODITY"}


def test_cross_venue_refinement_and_crypto_collision_guard():
    bn = {"NEW_HK_USDT": "HK_EQUITY", "MOONSHOT_USDT": "PRE_IPO", "CAT_USDT": "US_EQUITY"}
    mx = {"SONYJPSTOCK_USDT": "JP_EQUITY"}
    gt = {"NEW_HK_USDT": "STOCK", "BRANDNEW_USDT": "STOCK"}
    shared = merge_shared_perp_catalog([bn, mx, gt])

    # Gate coarse "STOCK" refined by Binance HK_EQUITY -> 港股永续
    assert resolve_perp_category(
        "NEW_HK_USDT", venue_name_en="Gate", venue_name_zh="Gate", venue_catalog=gt, shared_catalog=shared,
    ) == (True, "HK Equity Perp", "港股永续")

    # Bitget coarse "STOCK" refined by Binance PRE_IPO -> 独角兽股权永续
    assert resolve_perp_category(
        "MOONSHOT_USDT", venue_name_en="Bitget", venue_name_zh="Bitget",
        venue_catalog={"MOONSHOT_USDT": "STOCK"}, shared_catalog=shared,
    ) == (True, "Pre-IPO Perp", "独角兽股权永续")

    # Venue without official catalog (EasiCoin/KuCoin/BingX/HTX/Hyperliquid) inherits shared HK/JP/Pre-IPO
    assert resolve_perp_category(
        "NEW_HK_USDT", venue_name_en="EasiCoin", venue_name_zh="易币", venue_catalog={}, shared_catalog=shared,
    ) == (True, "HK Equity Perp", "港股永续")
    assert resolve_perp_category(
        "SONYJP_USDT", venue_name_en="KuCoin", venue_name_zh="KuCoin", venue_catalog={}, shared_catalog=shared,
    ) == (True, "JP Equity Perp", "日股永续")

    # Crypto collision guard: CAT_USDT on a venue with NO official tag must NOT be promoted via shared fallback
    assert resolve_perp_category(
        "CAT_USDT", venue_name_en="KuCoin", venue_name_zh="KuCoin", venue_catalog={}, shared_catalog=shared,
    ) == (False, "", "")
    # But on Binance where Binance itself explicitly tagged CAT_USDT as US_EQUITY, it IS recognized
    assert resolve_perp_category(
        "CAT_USDT", venue_name_en="Binance", venue_name_zh="币安", venue_catalog=bn, shared_catalog=shared,
    ) == (True, "US Equity Perp", "美股永续")


@pytest.mark.asyncio
async def test_sync_venue_perp_catalog_throttles_24h(tmp_path: Path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    calls = 0

    class DummyClient:
        async def fetch_perp_catalog(self) -> dict[str, str]:
            nonlocal calls
            calls += 1
            return {"TENCENT_USDT": "HK_EQUITY"}

    client = DummyClient()
    await sync_venue_perp_catalog(scope, client, now_s=1_000_000, force=False)
    assert calls == 1
    assert scope.get_kv(PERP_CATALOG_KV_KEY) == {"TENCENT_USDT": "HK_EQUITY"}

    # Within 24h: skipped
    await sync_venue_perp_catalog(scope, client, now_s=1_000_000 + 3600, force=False)
    assert calls == 1

    # After 24h: refreshed
    await sync_venue_perp_catalog(scope, client, now_s=1_000_000 + 86401, force=False)
    assert calls == 2
