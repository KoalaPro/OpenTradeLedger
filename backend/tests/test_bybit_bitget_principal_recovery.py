from unittest.mock import AsyncMock

import httpx
import pytest

from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.bitget.sync import sync_bitget_venue
from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
from opentradeledger.adapters.bybit.sync import sync_bybit_venue
from opentradeledger.adapters.compat_creds import BitgetCredentials
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.store import LedgerStore

NOW = 1_790_000_000
OLD = (NOW - 45 * 86400) * 1000
OPEN = OLD // 60_000 * 60_000 - 60_000


def card(store, venue):
    return build_default_registry().get(venue).build_venue_ledger(store, journals={}, now_s=NOW).exchange_card


@pytest.mark.asyncio
async def test_bybit_recovers_old_transfer_and_prices_merged_archive(tmp_path):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope('bybit')
    store.upsert_plugin_snapshot('bybit', {'deposits': [{'id': 'saved', 'coin': 'USDT', 'amount': '200'}],
                                        '_last_sync_ms': NOW * 1000})
    state = {'denied': True, 'live': '2400', 'candle': False}
    quotes = []

    def respond(req):
        path = req.url.path
        q = req.url.params
        data = {'list': []}
        if path.endswith('wallet-balance'):
            data = {'list': [{'totalEquity': '1280', 'coin': []}]}
        elif path.endswith('query-account-coins-balance'):
            data = {'balance': []}
        elif '/asset/deposit/' in path or '/asset/withdraw/' in path:
            data = {'rows': []}
            if path.endswith('deposit/query-record'):
                if state['denied']:
                    return httpx.Response(403, json={'retCode': 10005})
                if int(q.get('startTime', NOW * 1000 - 30 * 86400000)) <= OLD <= int(q.get('endTime', NOW * 1000)):
                    data['rows'] = [{'id': 'old-eth', 'coin': 'ETH', 'amount': '.5', 'successAt': str(OLD), 'status': 3}]
        elif path.endswith('/market/tickers'):
            data = {'list': [{'symbol': 'ETHUSDT', 'lastPrice': state['live']}]}
        elif path.endswith('/market/kline'):
            assert 'x-bapi-api-key' not in req.headers and 'x-bapi-sign' not in req.headers
            assert (q['symbol'], q['category'], q['interval'], int(q['start']), int(q['end'])) == ('ETHUSDT', 'spot', '1', OPEN, OPEN + 59999)
            quotes.append(OPEN)
            data = {'category': 'spot', 'symbol': 'ETHUSDT', 'list': [[str(OPEN if state['candle'] else OPEN + 60000), '1', '1', '1', '2000', '1', '1']]}
        return httpx.Response(200, json={'retCode': 0, 'result': data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        c = BybitReadOnlyClient(api_key='fixture', api_secret='fixture', client=http, clock_ms=lambda: NOW * 1000)
        out = await sync_bybit_venue(c, store, now_s=NOW)
        assert out.warnings and card(store, 'bybit').get('net_principal_incomplete') is True
        assert card(store, 'bybit')['net_principal_usd'] == 200
        state['denied'] = False
        await sync_bybit_venue(c, store, now_s=NOW + 60)
        assert len(scope.get_kv('snapshot')['deposits']) == 2
        assert card(store, 'bybit')['net_principal_usd'] == 200
        assert card(store, 'bybit')['net_principal_unpriced_assets'] == ['ETH']
        state.update(candle=True, live='2600')
        for elapsed in (4000, 4060):
            await sync_bybit_venue(c, store, now_s=NOW + elapsed)
            assert card(store, 'bybit')['net_principal_usd'] == 1200
            assert not card(store, 'bybit')['net_principal_incomplete']
        assert quotes == [OPEN, OPEN]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['UTA', 'CLASSIC'])
@pytest.mark.parametrize('failure', ['denied', 'malformed', 'bad_row'])
async def test_bitget_normal_sync_retries_45_day_history_and_keeps_saved_rows(tmp_path, mode, failure):
    store = LedgerStore(tmp_path)
    scope = store.venue_scope('bitget')
    scope.set_kv('backfill_completed', True)
    stored = {'billId': '1', 'coin': 'USDT', 'size': '50', 'cTime': OLD - 300000, 'businessType': 'deposit', '_source': 'v2_spot_bill'} if mode == 'CLASSIC' else {
        'orderId': '1', 'coin': 'USDT', 'size': '50', 'createdTime': OLD - 300000, 'status': 'success', '_source': 'v3_deposit'}
    scope.upsert_records('bills', [stored], key_fn=lambda r: 'saved1', ts_fn=lambda r: OLD - 300000)
    bad = [failure]

    def respond(req):
        q = req.url.params
        path = req.url.path
        target = '/api/v2/spot/account/bills' if mode == 'CLASSIC' else '/api/v3/account/withdrawal-records'
        data = []
        if path == target:
            if bad:
                if bad[0] == 'denied':
                    return httpx.Response(403, json={'code': '40014', 'msg': 'permission denied'})
                data = {'unrelated': []} if bad[0] == 'malformed' else [{'unexpected': 'field'}]
            elif int(q['startTime']) <= OLD <= int(q['endTime']):
                data = [{'billId': '2', 'coin': 'USDT', 'size': '-15', 'cTime': OLD, 'businessType': 'withdraw'}] if mode == 'CLASSIC' else [
                    {'orderId': '2', 'coin': 'USDT', 'size': '15', 'createdTime': OLD, 'status': 'success'}]
        return httpx.Response(200, json={'code': '00000', 'data': data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        c = BitgetReadOnlyClient(BitgetCredentials('fixture', 'fixture', 'fixture'), http_client=http, clock_ms=lambda: NOW * 1000)
        c.fetch_live_overview_bundle = AsyncMock(return_value={'account_mode': mode, 'classic_balances': [{'usdtBalance': '80'}], 'uta_assets': {} if mode == 'CLASSIC' else {'accountEquity': '80'}})
        out = await sync_bitget_venue(c, store, now_s=NOW)
        assert out.warnings and card(store, 'bitget')['net_principal_incomplete']
        assert card(store, 'bitget')['net_principal_usd'] == 50
        bad.clear()
        for elapsed in (60, 120):
            out = await sync_bitget_venue(c, store, now_s=NOW + elapsed)
            assert not out.warnings and not card(store, 'bitget')['net_principal_incomplete']
            assert card(store, 'bitget')['net_principal_usd'] == 35
            assert scope.count_records('bills') == 2
            assert out.equity_usd == card(store, 'bitget')['equity_usd'] == 80


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_page', ['missing_fields', 'ignored_window'])
async def test_bybit_invalid_transfer_page_keeps_verified_rows_and_marks_source_incomplete(bad_page):
    def respond(req):
        q = req.url.params
        path = req.url.path
        if path.endswith('wallet-balance'):
            data = {'list': [{'totalEquity': '50'}]}
        elif path.endswith('query-account-coins-balance'):
            data = {'balance': []}
        elif path.endswith('deposit/query-record'):
            valid = {'id': 'known', 'amount': '50', 'coin': 'USDT', 'successAt': (NOW - 100) * 1000}
            data = {'rows': [valid] if not q.get('startTime') or bad_page == 'ignored_window' else [{'unexpected': 3}]}
        elif '/asset/' in path:
            data = {'rows': []}
        else:
            data = {'list': []}
        return httpx.Response(200, json={'retCode': 0, 'result': data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        c = BybitReadOnlyClient(api_key='fixture', api_secret='fixture', client=http, clock_ms=lambda: NOW * 1000, max_windows=3)
        snapshot = await c.fetch_full_snapshot()
        assert 'deposits' in snapshot.get('_failed_fields', [])
        assert [row['id'] for row in snapshot['deposits']] == ['known']


@pytest.mark.asyncio
async def test_bybit_upgrade_needs_full_original_scan_before_certifying_old_archive(tmp_path):
    store = LedgerStore(tmp_path)
    store.upsert_plugin_snapshot('bybit', {'deposits': [], '_last_sync_ms': NOW * 1000})
    old = (NOW - 380 * 86400) * 1000

    def respond(req):
        q = req.url.params
        path = req.url.path
        if path.endswith('wallet-balance'):
            data = {'list': [{'totalEquity': '25'}]}
        elif path.endswith('query-account-coins-balance'):
            data = {'balance': []}
        elif '/asset/' in path:
            matches = path.endswith('deposit/query-record') and int(q.get('startTime', NOW * 1000)) <= old <= int(q['endTime'])
            data = {'rows': [{'id': 'oldest', 'amount': '25', 'coin': 'USDT', 'successAt': old}] if matches else []}
        else:
            data = {'list': []}
        return httpx.Response(200, json={'retCode': 0, 'result': data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        for windows, expected, incomplete in ((1, 0, True), (13, 25, False)):
            c = BybitReadOnlyClient(api_key='fixture', api_secret='fixture', client=http, clock_ms=lambda: NOW * 1000, max_windows=windows)
            await sync_bybit_venue(c, store, now_s=NOW)
            assert card(store, 'bybit')['net_principal_usd'] == expected
            assert card(store, 'bybit')['net_principal_incomplete'] is incomplete


@pytest.mark.asyncio
async def test_bitget_resumes_after_offline_period_from_last_verified_read(tmp_path):
    store = LedgerStore(tmp_path)
    current = [NOW - 60 * 86400]
    def respond(req):
        q = req.url.params
        rows = []
        if req.url.path.endswith('/deposit-records') and int(q['startTime']) <= OLD <= int(q['endTime']):
            rows = [{'orderId': '2', 'coin': 'USDT', 'size': '25', 'createdTime': OLD, 'status': 'success'}]
        return httpx.Response(200, json={'code': '00000', 'data': rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        c = BitgetReadOnlyClient(BitgetCredentials('fixture', 'fixture', 'fixture'), http_client=http, clock_ms=lambda: current[0] * 1000)
        c.fetch_live_overview_bundle = AsyncMock(return_value={'account_mode': 'UTA', 'uta_assets': {'accountEquity': '80'}})
        await sync_bitget_venue(c, store, now_s=current[0])
        current[0] = NOW
        await sync_bitget_venue(c, store, now_s=NOW)
        assert card(store, 'bitget')['net_principal_usd'] == 25
        assert not card(store, 'bitget')['net_principal_incomplete']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode, id_field, cursor_param', [('UTA', 'orderId', 'cursor'), ('CLASSIC', 'billId', 'idLessThan')])
async def test_bitget_exhausts_full_cashflow_page(mode, id_field, cursor_param):
    path = '/api/v3/account/deposit-records' if mode == 'UTA' else '/api/v2/spot/account/bills'
    stamp = NOW * 1000 - 1000
    def respond(req):
        rows = []
        if req.url.path == path:
            cursor = int(req.url.params.get(cursor_param, '102'))
            for n in range(cursor - 1, max(0, cursor - 101), -1):
                row = {id_field: str(n), 'coin': 'USDT', 'size': '1'}
                row.update({'createdTime': stamp, 'status': 'success'} if mode == 'UTA' else {'cTime': stamp, 'businessType': 'deposit'})
                rows.append(row)
        return httpx.Response(200, json={'code': '00000', 'data': rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        c = BitgetReadOnlyClient(BitgetCredentials('fixture', 'fixture', 'fixture'), http_client=http, clock_ms=lambda: NOW * 1000)
        bills = await c.fetch_financial_bills(since_sec=NOW - 86400, account_mode=mode)
        assert len(bills) == len({r[id_field] for r in bills}) == 101
