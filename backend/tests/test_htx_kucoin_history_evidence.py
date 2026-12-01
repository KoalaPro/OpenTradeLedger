"""Regressions from first imports with partial private history and isolated collateral."""
import httpx
import pytest

from opentradeledger.adapters.htx.client import HtxReadOnlyClient, normalize_htx_closed_trades
from opentradeledger.adapters.htx.sync import sync_htx_venue
from opentradeledger.adapters.kucoin.sync import sync_kucoin_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore


def ledger(store, venue):
    return build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=0)


HTX_MATCH = dict(contract_code="BTC-USDT", margin_mode="isolated", margin_account="BTC-USDT",
                 direction="sell", offset="open", trade_volume=3, trade_price=36606.6, trade_turnover=109.8198,
                 trade_fee=-.04392792, fee_asset="USDT", create_date=1_790_000_000_000, id="1")
HTX_CLOSE = {**HTX_MATCH, "direction": "buy", "offset": "close", "trade_volume": 9, "trade_price": 36580,
             "trade_turnover": 329.22, "trade_fee": -.131688, "real_profit": .2394,
             "create_date": HTX_MATCH["create_date"] + 1000, "id": "2"}


def test_close_receipt_is_entire_even_when_two_thirds_of_open_are_outside_retention():
    row, = normalize_htx_closed_trades([HTX_MATCH, HTX_CLOSE])
    assert (row["qty"], row["contract_count"]) == (.009, 9)
    assert (row["exit_leg"]["gross_fee_usd"], row["exit_leg"]["fee_known"]) == (.131688, True)
    assert not row["funding_pnl_known"]
    assert row["entry_leg"]["gross_fee_usd"] == .04392792
    assert not any((row["entry_leg"]["fee_known"], row["total_fee_known"], row["net_pnl_known"]))


def test_legacy_htx_failed_financial_history_invalidates_only_affected_accounts_net(tmp_path):
    store = LedgerStore(tmp_path)
    matches = [HTX_MATCH, {**HTX_CLOSE, "trade_volume": 3, "trade_turnover": 109.74}]
    cross = [{**r, "margin_account": "USDT", "margin_mode": "cross"} for r in matches]
    store.venue_scope("htx").set_kv("snapshot", {"matches": matches + cross,
        "warnings": ["financials[BTC-USDT]: permission denied"]})
    rows = sorted(ledger(store, "htx").trades, key=lambda r: r["net_pnl_known"])
    assert [r["net_pnl_known"] for r in rows] == [False, True]
    assert all(r["total_fee_known"] for r in rows)


@pytest.mark.asyncio
async def test_htx_isolated_wallet_equity_uses_deduplicated_named_accounts_and_retains_last_good(tmp_path):
    failed = False
    def handler(request):
        path = request.url.path
        data = []
        if path.endswith("/swap_account_info"):
            if failed:
                return httpx.Response(403, json={"msg": "not permitted"})
            row = {"margin_mode": "isolated", "margin_account": "BTC-USDT", "contract_code": "BTC-USDT",
                   "margin_asset": "USDT", "margin_balance": 99.75505884, "margin_available": 87.02505884}
            data = [row, dict(row), {"margin_mode": "cross", "margin_account": "USDT", "margin_balance": 23}]
        elif path.endswith("/swap_cross_account_info"):
            data = [{"margin_mode": "cross", "margin_account": "USDT", "margin_balance": 23, "margin_available": 20}]
        elif "/v3/" in path:
            return httpx.Response(200, json={"code": 200, "data": []})
        return httpx.Response(200, json={"status": "ok", "data": data})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = HtxReadOnlyClient(api_key="fixture", api_secret="fixture", client=hc)
        store = LedgerStore(tmp_path)
        for failed in (False, True):
            result = await sync_htx_venue(client, store, now_s=0)
            assert result.equity_usd == 122.7551
            card = ledger(store, "htx").exchange_card
            assert card["equity_usd"] == 122.76 and card["available_margin_usd"] == 107.03


@pytest.mark.parametrize(("venue","warning"), [
    ("kucoin","deposits: denied"), ("htx","withdrawals: denied"),
    ("kucoin","KuCoin /api/v1/withdrawals reached 10-page pagination cap."),
    ("htx","HTX deposit history reached 20-page pagination cap."),
])
def test_legacy_partial_wallet_history_is_visible_on_account_card(tmp_path, venue, warning):
    store = LedgerStore(tmp_path)
    store.venue_scope(venue).set_kv("snapshot", {"warnings": [warning]})
    assert ledger(store, venue).exchange_card["net_principal_incomplete"]


@pytest.mark.asyncio
async def test_kucoin_repairs_position_history_even_after_old_version_cleared_error(tmp_path):
    class Client:
        def __init__(self):
            self.starts = []
            self.reject = True
        async def fetch_full_snapshot(self, *, since_ms):
            self.starts.append(since_ms)
            if self.reject:
                return {"fills": [], "history_positions": [], "warnings": ["history_positions: denied"],
                        "_failed_fields": ["history_positions"]}
            return {"fills": [], "history_positions": [], "warnings": []}
    client = Client()
    store = LedgerStore(tmp_path)
    store.venue_scope("kucoin").set_kv("snapshot", {"_last_sync_ms": 1_790_000_000_000, "_fills_windows_v2": True})
    await sync_kucoin_venue(client, store, now_s=0)
    assert ledger(store, "kucoin").exchange_card["trade_history_incomplete"]
    client.reject = False
    await sync_kucoin_venue(client, store, now_s=0)
    await sync_kucoin_venue(client, store, now_s=0)
    assert client.starts[:2] == [0, 0] and client.starts[2] > 0
    assert not ledger(store, "kucoin").exchange_card["trade_history_incomplete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["htx", "kucoin"])
async def test_older_missing_quantity_gets_one_automatic_full_retry_and_then_backs_off(tmp_path, venue):
    import time

    now = int(time.time())
    day = 86_400_000
    start = now * 1000 - 12 * day
    old_htx_open = {**HTX_MATCH, "create_date": start}
    old_htx_close = {**HTX_CLOSE, "create_date": start + 1000}
    old_kucoin_position = {"closeId": "102", "positionId": "103", "symbol": "XBTUSDTM", "side": "long",
                           "closeSize": 9, "multiplier": .001, "openPrice": 200,
                           "closePrice": 220, "openTime": start, "closeTime": start + 1000, "grossPnl": .18}
    class Client:
        def __init__(self):
            self.starts = []
        async def fetch_full_snapshot(self, *, since_ms, **kwargs):
            self.starts.append(since_ms)
            if venue == "htx":
                return {"_htx_history_synced_ms": now * 1000, "matches": [old_htx_open, old_htx_close],
                        "financials": [], "warnings": []}
            return {"fills": [], "history_positions": [old_kucoin_position], "warnings": []}
    client = Client()
    store = LedgerStore(tmp_path)
    sync = sync_htx_venue if venue == "htx" else sync_kucoin_venue
    for offset, force in ((0, True), (1, False), (60, False), (86_410, False)):
        await sync(client, store, now_s=now + offset, force_full=force)
    assert client.starts[:2] == [0, 0]
    assert all(since > 0 for since in client.starts[2:])


def test_newly_discovered_older_gap_can_trigger_a_bounded_recheck():
    from opentradeledger.adapters.fill_history_retry import fill_history_retry

    now = 1_790_000_000
    day = 86_400_000
    cutoff = now * 1000 - 2 * day
    recent = {"trade_id": "a", "open_time_ms": cutoff - day, "close_time_ms": cutoff,
              "fill_quantity_complete": False}
    older = {**recent, "trade_id": "b", "open_time_ms": cutoff - 3 * day, "close_time_ms": cutoff - 2 * day}
    _, state = fill_history_retry({}, cutoff, now, 90, lambda: [recent])
    snapshot = {"_fill_history_retry": state}
    assert fill_history_retry(snapshot, cutoff, now + 1, 90, lambda: [recent, older])[0] == cutoff
    assert fill_history_retry(snapshot, cutoff, now + 86_401, 90, lambda: [recent, older])[0] == 0
