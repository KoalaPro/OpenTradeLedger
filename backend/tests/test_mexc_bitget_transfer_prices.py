from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.bitget.sync import sync_bitget_venue
from opentradeledger.adapters.compat_creds import BitgetCredentials, MexcCredentials
from opentradeledger.adapters.mexc.client import MexcReadOnlyClient
from opentradeledger.adapters.mexc.sync import sync_mexc_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore


@pytest.mark.parametrize("venue", ["mexc", "bitget", "bitget_classic"])
@pytest.mark.asyncio
async def test_completed_transfer_retry_values_archived_records_at_previous_minute(tmp_path, venue):
    classic = venue == "bitget_classic"
    venue = "bitget" if classic else venue
    t = 1_700_000_010_000
    opened = t // 60_000 * 60_000 - 60_000
    now = t // 1000 + 86_400
    store = LedgerStore(tmp_path)
    scope = store.venue_scope(venue)
    quotes = []
    def market(request):
        quotes.append(request.url.path)
        q = request.url.params
        assert request.method == "GET" and q["symbol"] == "ETHUSDT" and q["interval"] == "1m"
        assert "signature" not in q and not {"access-key", "x-mexc-apikey"}.intersection(request.headers.keys())
        assert int(q["startTime"]) <= opened <= int(q["endTime"])
        quote_time = opened + 60_000 if len(quotes) == 1 else opened
        candle = [quote_time, "300", "300", "300", "300", "1", quote_time + 59_999, "300"]
        return httpx.Response(200, json=[candle] if venue == "mexc" else {"code": "00000", "data": [candle]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(market)) as http:
        if venue == "mexc":
            client = MexcReadOnlyClient(MexcCredentials("local", "local"), http_client=http)
            sync = sync_mexc_venue
            rows = [
                {"_source": "spot_deposit", "coin": "ETH-ARB", "amount": "1", "status": 5, "_time_ms": t},
                {"_source": "spot_withdraw", "coin": "ETH", "amount": ".5", "transactionFee": ".1", "status": 7, "_time_ms": t},
                {"_source": "spot_withdraw", "coin": "SOL", "amount": "5", "status": 9, "_time_ms": t},
            ]
            stream = "transfers"
            methods = ("fetch_history_positions", "fetch_order_deals", "fetch_history_orders", "fetch_funding_records",
                       "fetch_cashflows_and_rebates", "fetch_contract_specs")
        else:
            client = BitgetReadOnlyClient(BitgetCredentials("local", "local"), http_client=http)
            sync = sync_bitget_venue
            stream = "bills"
            if classic:
                rows = [
                    {"_source": "v2_spot_bill", "businessType": "deposit", "coin": "ETH", "size": "1", "cTime": t},
                    {"_source": "v2_spot_bill", "businessType": "withdraw", "coin": "ETH", "size": "-0.4", "cTime": t},
                    {"_source": "v2_spot_bill", "businessType": "withdraw_freeze", "coin": "SOL", "size": "-1", "cTime": t},
                ]
            else:
                rows = [
                    {"_source": "v3_deposit", "coin": "ETH", "size": "1", "status": "success", "createdTime": t},
                    {"_source": "v3_withdraw", "coin": "ETH", "size": ".5", "fee": "-.1", "status": "success", "createdTime": t},
                    {"_source": "v3_withdraw", "coin": "SOL", "size": "5", "status": "fail", "createdTime": t},
                ]
            methods = ("fetch_history_positions", "fetch_fills", "fetch_orders_history", "fetch_financial_bills")
        for method in methods:
            setattr(client, method, AsyncMock(return_value=[]))
        live = {"uid": "sample", "spot_tickers": {"ETH": "999"}, "account_mode": "CLASSIC" if classic else "UTA"}
        client.fetch_live_overview_bundle = AsyncMock(return_value=live)
        scope.upsert_records(stream, rows, key_fn=lambda r,i: str(i), ts_fn=lambda r: t)
        for elapsed, expected, count in [(0, 0, 1), (4_000, 180, 2), (4_120, 180, 2)]:
            await sync(client, store, now_s=now + elapsed)
            card = build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=now+elapsed).exchange_card
            assert card["net_principal_usd"] == expected
            assert len(quotes) == count
            assert card.get("net_principal_unpriced_assets") == (["ETH"] if expected == 0 else [])
            if expected == 0:
                assert card["net_principal_incomplete"]
            live["spot_tickers"]["ETH"] = "2222"
        assert scope.get_kv("transfer_minute_closes") == {f"ETH:{opened}":"300"}
