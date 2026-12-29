from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from opentradeledger.adapters.base import AdapterMeta
from opentradeledger.adapters.binance.executions import _build_binance_closed_records
from opentradeledger.adapters.binance.sync import _record_observed_leverages
from opentradeledger.adapters.bingx.executions import normalize_bingx_closed_trades
from opentradeledger.adapters.bitget.executions import _build_bitget_closed_records
from opentradeledger.adapters.bybit.executions import normalize_bybit_closed_trades
from opentradeledger.adapters.easicoin.executions import _build_easicoin_closed_records
from opentradeledger.adapters.gate.futures import _build_gate_futures_records
from opentradeledger.adapters.htx.executions import normalize_htx_closed_trades
from opentradeledger.adapters.hyperliquid.executions import normalize_hyperliquid_closed_trades
from opentradeledger.adapters.kucoin.executions import normalize_kucoin_closed_trades
from opentradeledger.adapters.mexc.executions import _build_mexc_closed_records
from opentradeledger.adapters.okx.executions import normalize_okx_closed_trades
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_primitives import (
    normalize_internal_record_to_public_trade,
    record_observed_leverages,
    trade_roi_fields,
)


def test_trade_roi_fields_invariants() -> None:
    # No rebate -> net_roi_pct equals roi_pct without rounding drift
    no_reb = trade_roi_fields(
        book_pnl=Decimal("-25.6724"),
        entry_notional=Decimal("1998.38"),
        leverage="100",
        reported_ratio="-1.2846",
        net_pnl=Decimal("-25.6724"),
    )
    assert no_reb["leverage"] == 100.0
    assert no_reb["roi_pct"] == -128.46
    assert no_reb["net_roi_pct"] == -128.46
    assert no_reb["roi_basis"] == "exchange_reported"

    # Missing leverage & margin -> never fabricates ROI
    missing = trade_roi_fields(
        book_pnl=Decimal("27.44"),
        entry_notional=Decimal("3220.0"),
        leverage=None,
        net_pnl=Decimal("28.73"),
    )
    assert "roi_pct" not in missing
    assert "net_roi_pct" not in missing
    assert "leverage" not in missing


def test_gate_roi_uses_pnl_margin_and_falls_back_to_lever() -> None:
    meta = AdapterMeta(
        venue_id="gate",
        display_name="Gate",
        display_name_zh="Gate",
        color_token="#2F6DF6",
        credential_fields=(),
    )
    t_open = 1767000000
    t_close = 1767004920
    futures_closes = [
        {
            "contract": "ETH_USDT",
            "side": "short",
            "first_open_time": t_open,
            "time": t_close,
            "accum_size": "780",
            "long_price": "1568.81",
            "short_price": "1576.80",
            "pnl_pnl": "62.322",
            "pnl_fee": "-8.578167",
            "pnl_fund": "0",
            "pnl": "53.743833",
            "lever": "200",
            "leverage": "0",
            "order_id": "g-close-1",
        },
        {
            "contract": "BTC_USDT",
            "side": "long",
            "first_open_time": t_open + 10000,
            "time": t_close + 10000,
            "accum_size": "100",
            "long_price": "90000",
            "short_price": "90500",
            "pnl_pnl": "50.0",
            "pnl_fee": "-2.0",
            "pnl_fund": "0",
            "pnl": "48.0",
            "lever": "50",
            "leverage": "0",
            "order_id": "g-close-2",
        },
    ]
    futures_orders = [
        {"id": "g-close-1", "contract": "ETH_USDT", "pnl_margin": "70.7656014", "leverage": "200"},
    ]
    futures_trades = [
        {"id": "t1", "order_id": "g-open-1", "contract": "ETH_USDT", "size": -780, "close_size": 0, "price": "1576.80", "fee": "4.304664", "role": "taker", "create_time": t_open},
        {"id": "t2", "order_id": "g-close-1", "contract": "ETH_USDT", "size": 780, "close_size": 780, "price": "1568.81", "fee": "4.273503", "role": "taker", "create_time": t_close},
        {"id": "t3", "order_id": "g-open-2", "contract": "BTC_USDT", "size": 100, "close_size": 0, "price": "90000", "fee": "1.0", "role": "taker", "create_time": t_open + 10000},
        {"id": "t4", "order_id": "g-close-2", "contract": "BTC_USDT", "size": -100, "close_size": -100, "price": "90500", "fee": "1.0", "role": "taker", "create_time": t_close + 10000},
    ]
    paired_rebates = {
        "t1": {"rebate_usd": Decimal("3.228498"), "commission_time": t_close + 60},
        "t2": {"rebate_usd": Decimal("3.205127"), "commission_time": t_close + 60},
    }
    specs = {
        "ETH_USDT": {"quanto_multiplier": "0.01"},
        "BTC_USDT": {"quanto_multiplier": "0.001"},
    }
    _, public_trades, _ = _build_gate_futures_records(
        futures_orders=futures_orders,
        futures_trades=futures_trades,
        futures_closes=futures_closes,
        live_bundle={},
        contract_specs=specs,
        journals={},
        paired_rebates=paired_rebates,
        rebate_context={"recipient_label": "Gate"},
        maker_reb_rate=Decimal("0"),
        taker_reb_rate=Decimal("0"),
        now_s=t_close + 20000,
        meta=meta,
    )
    by_sym = {tr["symbol"]: tr for tr in public_trades}
    eth = by_sym["ETH_USDT"]
    assert eth["leverage"] == 200.0
    assert eth["roi_basis"] == "exchange_margin"
    assert eth["roi_pct"] == 75.95
    assert eth["net_roi_pct"] == 85.04

    btc = by_sym["BTC_USDT"]
    assert btc["leverage"] == 50.0
    assert btc["roi_basis"] == "entry_leverage"
    # Entry notional = 0.1 * 90000 = 9000; 50x initial margin = 180; 48 / 180 = 26.67%
    assert btc["roi_pct"] == 26.67
    assert btc["net_roi_pct"] == 26.67


def test_easicoin_roi_and_post_rebate_net_roi() -> None:
    t_open = 1767000000
    t_close = 1767004620
    closed_rows = [
        {
            "order_id": "ec-close-1",
            "symbol": "ETHUSDT",
            "side": "Buy",
            "closed_size": "5.07",
            "avg_entry_price": "1577.74",
            "avg_exit_price": "1569.00",
            "cum_entry_value": "7999.1418",
            "cum_exit_value": "7954.83",
            "closed_pnl": "36.33481410",
            "funding_fee": "0",
            "leverage": "200",
            "created_at": t_close * 1000,
        }
    ]
    fills = [
        {"order_id": "ec-open-1", "symbol": "ETHUSDT", "side": "Sell", "exec_qty": "5.07", "exec_price": "1577.74", "exec_value": "7999.1418", "exec_fee": "3.9995709", "liquidity_type": "taker", "exec_time": t_open * 1000, "pz_link_id": "pz1"},
        {"order_id": "ec-close-1", "symbol": "ETHUSDT", "side": "Buy", "exec_qty": "5.07", "exec_price": "1569.00", "exec_value": "7954.83", "exec_fee": "3.977415", "liquidity_type": "taker", "exec_time": t_close * 1000, "pz_link_id": "pz1"},
    ]
    recs = _build_easicoin_closed_records(
        closed_pnl_rows=closed_rows,
        fills=fills,
        orders=[],
        journals={},
    )
    assert len(recs) == 1
    rec = recs[0]
    assert rec["leverage"] == 200.0
    assert rec["roi_pct"] == 90.85
    assert rec["roi_basis"] == "entry_leverage"
    assert abs(rec["roi_margin_usd"] - 39.9957) < 0.001

    # Simulate reconciliation adding 70% pending rebate (+5.5843 U)
    rec["pending_rebate_usd"] = 5.5843
    rec["expected_net_pnl_usd"] = round(36.33481410 + 5.5843, 4)
    rec["rebate_state"] = "PENDING"
    pub = normalize_internal_record_to_public_trade(
        rec,
        venue_id="easicoin",
        venue_name="EasiCoin",
        venue_name_zh="易币",
        color_token="#10B981",
    )
    assert pub["roi_pct"] == 90.85
    assert pub["net_roi_pct"] == 104.81


def test_mexc_okx_bybit_bitget_roi() -> None:
    # MEXC directly uses profitRatio
    t0 = 1760000000000
    mx_recs, _ = _build_mexc_closed_records(
        mexc_positions_history=[
            {
                "positionId": "mx1",
                "symbol": "SNDKSTOCK_USDT",
                "positionType": 1,
                "leverage": 100,
                "profitRatio": "-1.2846",
                "closeVol": "1.226",
                "openAvgPrice": "1630",
                "closeAvgPrice": "1609.06",
                "closeProfitLoss": "-25.6724",
                "holdFee": "0",
                "fee": "0",
                "createTime": t0,
                "updateTime": t0 + 228000,
            }
        ],
        mexc_deals=[],
        mexc_orders=[],
        mexc_transfers=[],
        mexc_contract_specs={"SNDKSTOCK_USDT": {"contractSize": "1"}},
        transfer_prices={},
        spot_tickers={},
        journals={},
    )
    assert mx_recs[0]["leverage"] == 100.0
    assert mx_recs[0]["roi_pct"] == -128.46
    assert mx_recs[0]["roi_basis"] == "exchange_reported"

    # OKX directly uses pnlRatio + lever and computes post-rebate net_roi_pct
    okx_recs = normalize_okx_closed_trades(
        positions_history=[
            {
                "instId": "ETH-USDT-SWAP",
                "posId": "ok1",
                "direction": "long",
                "lever": "20",
                "pnlRatio": "0.50",
                "realizedPnl": "50",
                "pnl": "54",
                "fee": "-4",
                "fundingFee": "0",
                "closeTotalPos": "10",
                "openAvgPx": "2000",
                "closeAvgPx": "2054",
                "cTime": str(t0),
                "uTime": str(t0 + 60000),
            }
        ],
        fills=[],
        rebate_ratio=0.5,
    )
    assert okx_recs[0]["leverage"] == 20.0
    assert okx_recs[0]["roi_pct"] == 50.0
    assert okx_recs[0]["roi_basis"] == "exchange_reported"
    # book_pnl = 50, margin = 50 / 0.5 = 100, rebate = 2 -> net_pnl = 52 -> net_roi_pct = 52.0%
    assert okx_recs[0]["net_roi_pct"] == 52.0

    # Bybit uses leverage + cumEntryValue
    bb_recs = normalize_bybit_closed_trades(
        closed_pnl_rows=[
            {
                "symbol": "ETHUSDT",
                "orderId": "bb1",
                "side": "Sell",
                "closedSize": "1",
                "avgEntryPrice": "2000",
                "avgExitPrice": "2100",
                "cumEntryValue": "2000",
                "cumExitValue": "2100",
                "closedPnl": "98",
                "openFee": "1",
                "closeFee": "1",
                "leverage": "20",
                "createdTime": str(t0),
                "updatedTime": str(t0 + 60000),
            }
        ],
        executions=[],
        rebate_ratio=0.5,
    )
    assert bb_recs[0]["leverage"] == 20.0
    assert bb_recs[0]["roi_pct"] == 98.0
    assert bb_recs[0]["net_roi_pct"] == 99.0

    # Bitget: with leverage vs CSV row without leverage
    bg_recs, _ = _build_bitget_closed_records(
        bitget_positions_history=[
            {
                "positionId": "bg1",
                "symbol": "ETHUSDT",
                "holdSide": "long",
                "closeTotalPos": "1",
                "openAvgPrice": "2000",
                "closeAvgPrice": "2050",
                "pnl": "50",
                "netProfit": "48",
                "openFee": "-1",
                "closeFee": "-1",
                "totalFunding": "0",
                "leverage": "10",
                "ctime": str(t0),
                "utime": str(t0 + 60000),
            },
            {
                "positionId": "bg2",
                "symbol": "BTCUSDT",
                "holdSide": "short",
                "closeTotalPos": "0.1",
                "openAvgPrice": "90000",
                "closeAvgPrice": "89000",
                "pnl": "100",
                "netProfit": "95",
                "openFee": "-2.5",
                "closeFee": "-2.5",
                "totalFunding": "0",
                "ctime": str(t0 + 120000),
                "utime": str(t0 + 180000),
            },
        ],
        bitget_fills=[],
        bitget_orders=[],
        bitget_bills=[],
        bitget_fee_rates={},
        transfer_prices={},
        spot_tickers={},
        journals={},
        now_f=(t0 + 300000) / 1000.0,
    )
    bg_by_sym = {r["contract"]: r for r in bg_recs}
    assert bg_by_sym["ETH_USDT"]["leverage"] == 10.0
    assert bg_by_sym["ETH_USDT"]["roi_pct"] == 24.0
    assert "roi_pct" not in bg_by_sym["BTC_USDT"]


def test_binance_option3_live_leverage_capture_and_matching(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path / "bn.db")
    scope = store.venue_scope("binance")

    t_open_s = 1767000000
    t_mid_s = t_open_s + 120
    t_mid2_s = t_open_s + 300
    t_close_s = t_open_s + 600

    # Sync #1 & #2 observe ETHUSDT LONG at 25x (should merge into 1 interval)
    _record_observed_leverages(
        scope,
        [{"symbol": "ETHUSDT", "positionAmt": "2.0", "positionSide": "BOTH", "leverage": "25", "updateTime": t_open_s * 1000}],
        now_s=t_mid_s,
    )
    _record_observed_leverages(
        scope,
        [{"symbol": "ETHUSDT", "positionAmt": "2.0", "positionSide": "BOTH", "leverage": "25", "updateTime": t_open_s * 1000}],
        now_s=t_mid2_s,
    )
    # Later sync observes a brand new position at 50x after the first one closed
    _record_observed_leverages(
        scope,
        [{"symbol": "ETHUSDT", "positionAmt": "1.0", "positionSide": "BOTH", "leverage": "50", "updateTime": (t_close_s + 120) * 1000}],
        now_s=t_close_s + 150,
    )
    snaps = scope.get_kv("observed_leverages", [])
    assert len(snaps) == 2
    assert snaps[0]["leverage"] == 25.0
    assert snaps[0]["first_seen_ms"] == t_mid_s * 1000
    assert snaps[0]["last_seen_ms"] == t_mid2_s * 1000
    assert snaps[1]["leverage"] == 50.0

    fills = [
        # Historical BTCUSDT trade with NO observed leverage snapshot
        {"id": 1, "orderId": "o1", "symbol": "BTCUSDT", "side": "BUY", "positionSide": "BOTH", "qty": "0.1", "price": "90000", "quoteQty": "9000", "realizedPnl": "0", "commission": "1.8", "commissionAsset": "USDT", "maker": False, "time": (t_open_s - 86400) * 1000},
        {"id": 2, "orderId": "o2", "symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "qty": "0.1", "price": "91000", "quoteQty": "9100", "realizedPnl": "100", "commission": "1.8", "commissionAsset": "USDT", "maker": False, "time": (t_open_s - 86000) * 1000},
        # Live-captured ETHUSDT trade matching the 25x snapshot (NOT the later 50x snapshot!)
        {"id": 3, "orderId": "o3", "symbol": "ETHUSDT", "side": "BUY", "positionSide": "BOTH", "qty": "2.0", "price": "2000", "quoteQty": "4000", "realizedPnl": "0", "commission": "1.6", "commissionAsset": "USDT", "maker": False, "time": t_open_s * 1000},
        {"id": 4, "orderId": "o4", "symbol": "ETHUSDT", "side": "SELL", "positionSide": "BOTH", "qty": "2.0", "price": "2020", "quoteQty": "4040", "realizedPnl": "40", "commission": "1.6", "commissionAsset": "USDT", "maker": False, "time": t_close_s * 1000},
    ]
    recs, _ = _build_binance_closed_records(
        binance_fills=fills,
        binance_income=[],
        binance_orders=[],
        binance_cashflows=[],
        binance_bnb_prices={},
        binance_commission_rates={},
        journals={},
        now_f=float(t_close_s + 1000),
        observed_leverages=snaps,
    )
    by_sym = {r["contract"]: r for r in recs}
    # Historical BTC trade has NO fabricated ROI
    assert "roi_pct" not in by_sym["BTC_USDT"]
    assert "leverage" not in by_sym["BTC_USDT"]

    # Observed ETH trade uses 25x -> margin = 4000 / 25 = 160; book_pnl = 40 - 3.2 = 36.8 -> 23.0%
    eth = by_sym["ETH_USDT"]
    assert eth["leverage"] == 25.0
    assert eth["roi_basis"] == "observed_live_leverage"
    assert eth["roi_pct"] == 23.0
    assert eth["net_roi_pct"] == 23.0


def test_bitget_bingx_htx_hyperliquid_kucoin_roi_and_observed_leverages(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path / "all_venues.db")
    t_open_s = 1767000000
    t_mid_s = t_open_s + 120
    t_close_s = t_open_s + 600
    t_open_ms = t_open_s * 1000
    t_close_ms = t_close_s * 1000

    # 1) Bitget UTA v3 (no historical leverage) matches observed live leverage snapshot
    bg_scope = store.venue_scope("bitget")
    record_observed_leverages(bg_scope, [("ETH_USDT", "LONG", 20, t_open_ms)], now_s=t_mid_s)
    bg_snaps = bg_scope.get_kv("observed_leverages", [])
    bg_recs, _ = _build_bitget_closed_records(
        bitget_positions_history=[
            {
                "positionId": "bg-uta-1",
                "symbol": "ETHUSDT",
                "posSide": "long",
                "closeTotalPos": "1",
                "openPriceAvg": "2000",
                "closePriceAvg": "2040",
                "cumRealisedPnl": "40",
                "netProfit": "38",
                "openFeeTotal": "-1",
                "closeFeeTotal": "-1",
                "totalFunding": "0",
                "createdTime": str(t_open_ms),
                "updatedTime": str(t_close_ms),
            }
        ],
        bitget_fills=[],
        bitget_orders=[],
        bitget_bills=[],
        bitget_fee_rates={},
        transfer_prices={},
        spot_tickers={},
        observed_leverages=bg_snaps,
        journals={},
        now_f=float(t_close_s + 60),
    )
    assert bg_recs[0]["leverage"] == 20.0
    assert bg_recs[0]["roi_basis"] == "observed_live_leverage"
    # margin = 2000 / 20 = 100; book_pnl = 38 -> 38.0%
    assert bg_recs[0]["roi_pct"] == 38.0

    # 2) BingX matches observed live leverage snapshot
    bx_scope = store.venue_scope("bingx")
    record_observed_leverages(bx_scope, [("ETH_USDT", "LONG", 10, t_open_ms)], now_s=t_mid_s)
    bx_recs = normalize_bingx_closed_trades(
        fills=[
            {"orderId": "o1", "symbol": "ETH-USDT", "side": "BUY", "positionSide": "LONG", "qty": "1", "price": "2000", "quoteQty": "2000", "commission": "-1", "commissionAsset": "USDT", "realizedPnl": "0", "filledTime": t_open_ms},
            {"orderId": "o2", "symbol": "ETH-USDT", "side": "SELL", "positionSide": "LONG", "qty": "1", "price": "2050", "quoteQty": "2050", "commission": "-1", "commissionAsset": "USDT", "realizedPnl": "50", "filledTime": t_close_ms},
        ],
        income_rows=[],
        observed_leverages=bx_scope.get_kv("observed_leverages", []),
    )
    assert bx_recs[0]["leverage"] == 10.0
    assert bx_recs[0]["roi_basis"] == "observed_live_leverage"
    # margin = 2000 / 10 = 200; book_pnl = 50 - 2 = 48 -> 24.0%
    assert bx_recs[0]["roi_pct"] == 24.0

    # 3) HTX matches observed live leverage snapshot
    htx_scope = store.venue_scope("htx")
    record_observed_leverages(htx_scope, [("ETH_USDT", "LONG", 20, t_open_ms)], now_s=t_mid_s)
    htx_recs = normalize_htx_closed_trades(
        matches=[
            {"match_id": 1, "order_id": "h1", "contract_code": "ETH-USDT", "direction": "buy", "offset": "open", "trade_volume": 10, "trade_price": 2000, "trade_turnover": 2000, "trade_fee": -1, "fee_asset": "USDT", "role": "taker", "create_date": t_open_ms},
            {"match_id": 2, "order_id": "h2", "contract_code": "ETH-USDT", "direction": "sell", "offset": "close", "trade_volume": 10, "trade_price": 2050, "trade_turnover": 2050, "trade_fee": -1, "fee_asset": "USDT", "offset_profitloss": 50, "role": "taker", "create_date": t_close_ms},
        ],
        financials=[],
        observed_leverages=htx_scope.get_kv("observed_leverages", []),
    )
    assert htx_recs[0]["leverage"] == 20.0
    assert htx_recs[0]["roi_basis"] == "observed_live_leverage"
    # margin = 2000 / 20 = 100; book_pnl = 48 -> 48.0%
    assert htx_recs[0]["roi_pct"] == 48.0

    # 4) Hyperliquid matches observed live leverage snapshot (Hyperliquid perps normalize to *_USDC)
    hl_scope = store.venue_scope("hyperliquid")
    record_observed_leverages(hl_scope, [("ETH_USDC", "LONG", 25, t_open_ms)], now_s=t_mid_s)
    hl_recs = normalize_hyperliquid_closed_trades(
        fills=[
            {"tid": 1, "oid": 10, "coin": "ETH", "side": "B", "dir": "Open Long", "sz": "1", "px": "2000", "fee": "1", "feeToken": "USDC", "closedPnl": "0", "crossed": True, "time": t_open_ms},
            {"tid": 2, "oid": 11, "coin": "ETH", "side": "A", "dir": "Close Long", "sz": "1", "px": "2040", "fee": "1", "feeToken": "USDC", "closedPnl": "40", "crossed": True, "time": t_close_ms},
        ],
        funding_rows=[],
        observed_leverages=hl_scope.get_kv("observed_leverages", []),
    )
    assert hl_recs[0]["leverage"] == 25.0
    assert hl_recs[0]["roi_basis"] == "observed_live_leverage"
    # margin = 2000 / 25 = 80; book_pnl = 38 -> 47.5%
    assert hl_recs[0]["roi_pct"] == 47.5

    # 5) KuCoin: native `roe` (plus wallet rebate updating `net_roi_pct`) AND observed leverage fallback
    kc_scope = store.venue_scope("kucoin")
    record_observed_leverages(kc_scope, [("BTC_USDT", "SHORT", 10, t_open_ms)], now_s=t_mid_s)
    kc_recs = normalize_kucoin_closed_trades(
        history_positions=[
            {
                "positionId": "kc1",
                "symbol": "ETHUSDTM",
                "side": "long",
                "openTime": t_open_ms,
                "closeTime": t_close_ms,
                "openPrice": "2000",
                "closePrice": "2050",
                "closeSize": "1",
                "multiplier": "1",
                "openValue": "2000",
                "closeValue": "2050",
                "tradeFee": "2",
                "fundingFee": "0",
                "pnl": "48",
                "realisedGrossPnl": "50",
                "leverage": "20",
                "roe": "0.48",
            },
            {
                "positionId": "kc2",
                "symbol": "XBTUSDTM",
                "side": "short",
                "openTime": t_open_ms,
                "closeTime": t_close_ms + 1000,
                "openPrice": "90000",
                "closePrice": "89000",
                "closeSize": "1",
                "multiplier": "0.01",
                "openValue": "900",
                "closeValue": "890",
                "tradeFee": "1",
                "fundingFee": "0",
                "pnl": "9",
                "realisedGrossPnl": "10",
            },
        ],
        fills=[],
        tx_history=[],
        observed_leverages=kc_scope.get_kv("observed_leverages", []),
    )
    kc_by_sym = {r["symbol"]: r for r in kc_recs}
    assert kc_by_sym["ETH_USDT"]["leverage"] == 20.0
    assert kc_by_sym["ETH_USDT"]["roi_pct"] == 48.0
    assert kc_by_sym["ETH_USDT"]["roi_basis"] == "exchange_reported"
    assert kc_by_sym["BTC_USDT"]["leverage"] == 10.0
    assert kc_by_sym["BTC_USDT"]["roi_basis"] == "observed_live_leverage"
    # margin = 900 / 10 = 90; book_pnl = 9 -> 10.0%
    assert kc_by_sym["BTC_USDT"]["roi_pct"] == 10.0
