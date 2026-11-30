"""Only complete executions or native positions can establish OKX trading costs."""
import pytest

from opentradeledger.adapters.okx.client import normalize_okx_closed_trades
from opentradeledger.adapters.okx.sync import sync_okx_venue
from opentradeledger.adapters.registry import build_default_registry
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.security.vault import CredentialVault


START = 1795478400000
INST = 'ETH-USDT-SWAP'
SPEC = dict(instId=INST, ctType='linear', ctVal='.1', ctValCcy='ETH')
POS = dict(instId=INST, posId='1', direction='long', type='2', openAvgPx='100', closeAvgPx='110',
           closeTotalPos='10', pnl='10', cTime=START, uTime=START + 1300)


def fill(bill, order, side, size, fee, dt):
    return dict(instId=INST, posId='1', billId=bill, ordId=order, side=side, fillSz=size,
                fillPx='100' if side == 'buy' else '110', fee=fee, feeCcy='USDT', ts=START + dt)


OPEN = fill('10', '400', 'buy', '10', '-.05', 0)
REDUCE = fill('11', '401', 'sell', '4', '-.022', 1000)
CLOSE = fill('12', '401', 'sell', '6', '-.033', 1250)


def trade(fills, **pos):
    [result] = normalize_okx_closed_trades([{**POS, **pos}], fills, instruments=[SPEC])
    return result


@pytest.mark.asyncio
async def test_incremental_close_and_replay_update_ledger_once(tmp_path):
    store = LedgerStore(tmp_path)
    svc = LedgerService(store, CredentialVault(tmp_path), build_default_registry())

    class Reply:
        def __init__(self, fills):
            self.fills = fills

        async def fetch_full_snapshot(self, **kwargs):
            return dict(positions_history=[POS], fills=self.fills, instruments=[SPEC])

    for fills, complete in [([OPEN, REDUCE], False), ([CLOSE], True), ([OPEN, REDUCE, CLOSE], True)]:
        await sync_okx_venue(Reply(fills), store, now_s=START // 1000)
        dash = svc.get_dashboard(force_demo=False, range_key='all', venue_filter='okx')
        [row] = dash['trades']
        assert row['entry_leg']['fee_known'] is True
        assert row['exit_leg']['fee_known'] is complete
        for scope in [row, dash['summary'], dash['symbol_attribution'][0]]:
            assert scope['total_fee_known'] is complete
            assert scope['net_pnl_known'] is complete
        assert dash['fee_matrix'][0]['total_fee_known'] is complete
        [activity] = dash['calendar_days'][0]['trade_activity']
        if complete:
            assert (row['total_fee_usd'], row['net_pnl_usd']) == (.105, 9.895)
            assert activity['amount_usd'] == 9.895
            assert [e['action'] for e in row['position_events']] == ['OPEN', 'REDUCE', 'CLOSE']
        else:
            assert row['net_pnl_usd'] == row['book_pnl_usd'] == dash['summary']['whole_net_pnl_usd'] == 0
            assert row['position_events'] == []
            assert activity['amount_usd'] is None


@pytest.mark.parametrize('extra, fee_known, fee, net_known, net', [
    ({'fee': '-.105'}, True, .105, True, 9.895),
    ({'realizedPnl': '0'}, False, .072, True, 0),
    ({'realizedPnl': '9.88'}, False, .072, True, 9.88),
    ({'fee': '0'}, True, 0, True, 10),
    ({'fee': 'NaN', 'realizedPnl': 'NaN'}, False, .072, False, 0),
])
def test_native_fee_and_net_evidence_are_independent(extra, fee_known, fee, net_known, net):
    fills = [OPEN, REDUCE] if extra.get('fee') != '0' else []
    row = trade(fills, **extra)
    assert row['exit_leg']['fee_known'] is False
    assert (row['total_fee_known'], row['total_fee_usd']) == (fee_known, fee)
    assert (row['net_pnl_known'], row['net_pnl_usd']) == (net_known, net)


@pytest.mark.parametrize('entry_size', ['4', '14', '', 'NaN'])
def test_closed_entry_coverage_requires_matching_positive_contracts(entry_size):
    row = trade([dict(OPEN, fillSz=entry_size), REDUCE, CLOSE])
    assert row['entry_leg']['fee_known'] is False and row['exit_leg']['fee_known'] is True
    assert not row['total_fee_known'] and not row['net_pnl_known'] and row['net_pnl_usd'] == 0
    assert not row['position_events']


def test_incomplete_multi_order_exit_does_not_price_an_unfinished_order():
    other_exit = dict(CLOSE, ordId='402', fillSz='3', fee='-.0165', fillPnl='3')
    row = trade([OPEN, dict(REDUCE, fillPnl='4'), other_exit])
    assert not row['exit_leg']['fee_known'] and not row['total_fee_known']
    assert all(not b['fee_known'] and b['net_pnl_usd'] is None for b in row['exit_batches'])


def test_complete_zero_fills_require_gross_evidence_for_net():
    fills = [dict(f, fee='0') for f in (OPEN, REDUCE, CLOSE)]
    known = trade(fills, pnl='0')
    assert known['total_fee_known'] and known['net_pnl_known'] and known['net_pnl_usd'] == 0
    unknown = trade(fills, pnl='invalid')
    assert unknown['total_fee_known'] and not unknown['net_pnl_known']


def test_inverse_fills_cover_contracts_and_value_each_coin_fee_at_execution():
    inst = 'ETH-USD-SWAP'
    spec = dict(instId=inst, ctType='inverse', ctVal='1', ctValCcy='USD', settleCcy='ETH')
    pos = dict(POS, instId=inst, pnl='.1', closeAvgPx='150')
    fills = [dict(f, instId=inst, feeCcy='ETH', fee='-.001', fillPx=px)
             for f, px in zip((OPEN, REDUCE, CLOSE), ('100', '125', '175'))]
    [partial] = normalize_okx_closed_trades([pos], fills[:2], instruments=[spec])
    assert not partial['total_fee_known'] and not partial['net_pnl_known']
    [complete] = normalize_okx_closed_trades([pos], fills, instruments=[spec])
    assert complete['total_fee_known'] and complete['net_pnl_known']
    assert (complete['total_fee_usd'], complete['net_pnl_usd']) == (.4, 14.6)


def test_repeated_bill_cannot_complete_missing_contracts():
    half = dict(REDUCE, fillSz='5', fee='-.025')
    row = trade([OPEN, half, dict(half)])
    assert not row['exit_leg']['fee_known'] and not row['net_pnl_known']
    assert row['exit_leg']['gross_fee_usd'] == .025


def test_wire_quantities_preserve_small_contract_gaps_exactly():
    row = trade([OPEN, REDUCE, dict(CLOSE, fillSz='5.9999999999999999')])
    assert not row['exit_leg']['fee_known'] and not row['net_pnl_known']


def test_unpriced_statement_cannot_supply_fictional_usd_net_or_fee():
    row = trade([OPEN, REDUCE], ccy='ETH', closeAvgPx='0', realizedPnl='.1', fee='-.001')
    assert not row['net_pnl_known'] and not row['total_fee_known']


def test_partial_fee_sample_cannot_inflate_native_net_with_an_estimated_rebate():
    pos = dict(POS, realizedPnl='9.89')
    [row] = normalize_okx_closed_trades([pos], [OPEN, REDUCE], instruments=[SPEC], rebate_ratio=.5)
    assert row['net_pnl_known'] and row['net_pnl_usd'] == 9.89
    assert row['total_rebate_usd'] == 0


def test_partial_report_below_native_peak_cannot_reconstruct_position_events():
    row = trade([dict(OPEN, fillSz='6'), REDUCE], type='1', openMaxPos='10', closeTotalPos='4')
    assert row['exit_leg']['fee_known'] and not row['entry_leg']['fee_known']
    assert not row['net_pnl_known'] and not row['position_events']
