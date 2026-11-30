from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bingx.client import BingxApiError, BingxReadOnlyClient
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.models import OpenPosition
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_health import humanize_exchange_error
from opentradeledger.security.readonly_guard import ReadOnlyViolationError
from opentradeledger.security.vault import CredentialVault


@pytest.mark.asyncio
async def test_commission_rate_uses_signed_account_route_and_preserves_zero(tmp_path: Path) -> None:
    rates = {"makerCommissionRate": 0, "takerCommissionRate": 0.00031}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/openApi/swap/v2/user/commissionRate"
        assert "signature" in request.url.params and request.headers["X-BX-APIKEY"] == "fixture"
        return httpx.Response(200, json={"code": 0, "data": {"commission": rates}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BingxReadOnlyClient(api_key="fixture", api_secret="fixture", client=http)
        commission = await client.get_commission_rate()
        assert commission == rates
        with pytest.raises(ReadOnlyViolationError):
            await client.request_readonly("GET", "/openApi/swap/v2/trade/commissionRate")

    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bingx", {"commission": commission})
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)
    fee_row, = service.get_dashboard(range_key="all", force_demo=False)["fee_matrix"]
    assert fee_row["maker_rate_source"] == fee_row["taker_rate_source"] == "configured"
    assert (fee_row["maker_gross_bps"], fee_row["taker_gross_bps"]) == (0, 3.1)


@pytest.mark.parametrize("account", ["bingx", "bingx__secondary"])
def test_invalid_key_business_code_is_a_credentials_error(account: str) -> None:
    error = BingxApiError("BingX GET /openApi/swap/v2/user/balance code=100413: Incorrect apiKey")
    assert humanize_exchange_error(account, error)["code"] == "INVALID_CREDENTIALS"


@pytest.mark.asyncio
async def test_close_only_snapshot_and_later_entry_recompute_totals(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    registry = build_default_registry()
    service = LedgerService(store, CredentialVault(tmp_path), registry, default_demo_mode=False)
    close = {"tradeId": "b", "orderId": "2", "symbol": "BTC-USDT", "side": "SELL", "qty": "1",
             "price": "110", "realizedPnl": "10", "fee": "-0.055", "time": 1_760_000_001_000}
    entry = {**close, "tradeId": "a", "orderId": "1", "side": "BUY", "price": "100",
             "realizedPnl": "0", "fee": "-0.05", "time": 1_760_000_000_000}
    # Existing installations already persist the raw exit. Opening the dashboard must recompute it.
    store.upsert_plugin_snapshot("bingx", {"fills": [close]})
    first = service.get_dashboard(range_key="all", force_demo=False)
    trade, = first["trades"]
    assert trade["entry_leg"]["fee_known"] is False
    assert (trade["exit_leg"]["fee_known"], trade["exit_leg"]["gross_fee_usd"]) == (True, 0.055)
    assert trade["total_fee_known"] is trade["net_pnl_known"] is False
    assert first["summary"]["total_fee_known"] is first["summary"]["net_pnl_known"] is False

    for incoming in ([entry], [entry, close], []):
        client = AsyncMock()
        client.fetch_full_snapshot.return_value = {"fills": incoming}
        await registry.get("bingx").sync_venue(client, store, now_s=1_760_000_001)
        restored, = service.get_dashboard(range_key="all", force_demo=False)["trades"]
        assert restored["trade_id"] == trade["trade_id"]
        assert restored["total_fee_known"] is restored["net_pnl_known"] is True
        assert (restored["total_fee_usd"], restored["net_pnl_usd"]) == (0.105, 9.895)


@pytest.mark.parametrize(("fields", "mark", "notional", "roi"), [
    ({}, None, None, None),
    ({"markPrice": "0", "pnlRatio": ""}, None, None, None),
    ({"markPrice": "NaN", "positionValue": "49.4"}, None, 49.4, None),
    ({"markPrice": "247", "pnlRatio": "0"}, 247, 49.4, 0),
    ({"markPrice": "247", "positionValue": "-49.5", "pnlRatio": "-0.01"}, 247, 49.5, -1),
])
def test_position_snapshot_preserves_missing_mark_and_roi(tmp_path: Path, fields, mark, notional, roi) -> None:
    # BingX's documented BNB short includes entry, margin and UPL but no mark or ROI.
    position = {"symbol": "BNB-USDT", "positionAmt": "0.20", "positionSide": "SHORT", "avgPrice": "246.43",
                "initialMargin": "9.7914", "leverage": 5, "unrealizedProfit": "-0.0653", **fields}
    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot("bingx", {"positions": [position]})
    service = LedgerService(store, CredentialVault(tmp_path), build_default_registry(), default_demo_mode=False)
    raw, = service.get_dashboard(force_demo=False)["open_positions"]
    output = OpenPosition.model_validate(raw)
    assert (output.entry_price, output.unrealized_pnl_usd) == (246.43, -0.07)
    assert (output.mark_price, output.notional_usd, output.unrealized_roi_pct) == (mark, notional, roi)
