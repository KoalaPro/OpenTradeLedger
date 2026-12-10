"""Capital coverage is separate from a successful balance read."""
from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.binance.sync import sync_binance_venue
from opentradeledger.adapters.compat_creds import BinanceCredentials
from opentradeledger.adapters.hyperliquid.accounting import _compute_hl_principal
from opentradeledger.adapters.hyperliquid.client import HyperliquidApiError, HyperliquidReadOnlyClient
from opentradeledger.core.store import LedgerStore


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/sapi/v1/capital/deposit/hisrec", "/sapi/v1/capital/withdraw/history"])
async def test_capital_permission_gap_persists_and_ordinary_sync_recovers(tmp_path, path):
    now = 1_790_000_000_000
    stamp = now - 40 * 86_400_000
    blocked = True

    def reply(req):
        if req.url.path == "/sapi/v1/pay/transactions":
            return httpx.Response(200, json={"code": "000000", "data": []})
        if req.url.path == "/sapi/v1/asset/transfer":
            return httpx.Response(200, json={"total": 0, "rows": []})
        if req.url.path == path:
            if blocked:
                return httpx.Response(403, json={"code": -2015, "msg": "permission denied"})
            start, end = (int(req.url.params[k]) for k in ("startTime", "endTime"))
            row = {"id": "transfer", "coin": "USDT", "amount": "100", "status": 1, "insertTime": stamp}
            if "withdraw" in path:
                row.update(status=6, timestamp=stamp)
            return httpx.Response(200, json=[row] if start <= stamp <= end else [])
        return httpx.Response(200, json=[])

    store = LedgerStore(tmp_path)
    scope = store.venue_scope("binance")
    scope.set_kv("backfill_completed", True)
    scope.set_kv("non_c2c_cashflows_backfilled", True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        client = BinanceReadOnlyClient(BinanceCredentials("fixture", "fixture"), client=http, clock_ms=lambda: now)
        client.fetch_live_overview_bundle = AsyncMock(return_value={"wallet_balances": [{"walletName": "Spot", "balance": "50"}]})
        client.fetch_c2c_history = AsyncMock(return_value=([], []))
        client.fetch_um_income = AsyncMock(return_value=[])
        client.fetch_bnb_daily_prices = AsyncMock(return_value={})
        for offset in (0, 20, 600, 900):
            result = await sync_binance_venue(client, store, now_s=now // 1000 + offset)
            assert scope.get_kv("live_bundle")["_capital_history_verified"] is (offset >= 600)
            assert any(path in w for w in result.warnings) is (offset < 600)
            blocked = False
    assert [r["amount"] for r in scope.load_records("cashflows")] == ["100"]


def test_hyperliquid_native_transfer_value_and_missing_cost():
    record = {"type": "spotTransfer", "token": "PURR", "amount": "60", "usdcValue": "120",
              "user": "external", "destination": "my-wallet"}
    assert _compute_hl_principal([record], "my-wallet") == (120, True, set())
    del record["usdcValue"]
    assert _compute_hl_principal([record], "my-wallet") == (0, False, {"PURR"})


@pytest.mark.asyncio
async def test_hyperliquid_capped_history_resumes_and_rejects_error_envelope():
    address = "0x" + "1" * 40
    rows = [{"time": 1000 + i, "hash": str(i), "delta": {"type": "deposit", "usdc": "1"}} for i in range(505)]
    client = HyperliquidReadOnlyClient(wallet_address=address)
    try:
        client.request_info = AsyncMock(side_effect=[rows[:500], rows[499:], {"error": "upstream rejected history"}])
        resume, warnings = [], []
        first = await client.get_ledger_updates(max_pages=1, warnings_out=warnings, continuation_out=resume)
        assert warnings and resume == [1499]
        rest = await client.get_ledger_updates(since_ms=resume[0])
        assert len({r["hash"] for r in first + rest}) == len(rows)
        with pytest.raises(HyperliquidApiError, match="Malformed"):
            await client.get_ledger_updates()
    finally:
        await client.aclose()
