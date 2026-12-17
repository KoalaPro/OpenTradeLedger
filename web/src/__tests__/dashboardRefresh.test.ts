import { expect, it } from 'vitest'
import { refreshDashboard, withJournal } from '../lib/dashboardRefresh'
import type { DashboardData } from '../lib/types'

function sample() {
  return {
    demo_mode: false, range_key: 'all', last_sync_ms: 100,
    trades: [
      { trade_id: 'first', note: 'entry', tags: ['A'] },
      { trade_id: 'second', fees: [{ amount: 1, currency: 'BTC' }] },
    ],
    equity_curve: [{ date: '2026-01-01', cum_net_usd: 123 }],
    calendar_days: [], available_months: ['2026-01'],
  } as unknown as DashboardData
}

it('retains unchanged rows while accepting every new response and scope', () => {
  const prev = sample()
  const next = { ...sample(), last_sync_ms: 200 }
  const result = refreshDashboard(prev, next)
  expect(result).toStrictEqual(next)
  expect(result.trades).toBe(prev.trades)
  expect(result.equity_curve).toBe(prev.equity_curve)
  expect(refreshDashboard(null, next)).toBe(next)
  for (const change of [{ demo_mode: true }, { range_key: '7d' }, { symbol_filter: 'ETH' }, { venue_filter: 'gate' }]) {
    const changed = { ...next, ...change }
    expect(refreshDashboard(prev, changed)).toBe(changed)
  }
})

it('preserves order, new rows, nested corrections, removals and notes', () => {
  const prev = sample()
  const next = sample()
  next.trades.reverse()
  Object.assign(next.trades[0], { fees: [{ amount: 1.00000001, currency: 'BTC' }] })
  next.equity_curve[0].cum_net_usd = -123
  const changed = refreshDashboard(prev, next)
  expect(changed).toStrictEqual(next)
  expect(changed.trades[1]).toBe(prev.trades[0])
  expect(changed.trades[0]).toBe(next.trades[0])
  const edited = sample()
  edited.trades[0].note = ''
  edited.trades.pop()
  expect(refreshDashboard(prev, edited)).toStrictEqual(edited)
  expect(refreshDashboard(edited, prev)).toStrictEqual(prev)
})

it('keeps a saved draft over an empty refresh and accepts a populated response', () => {
  const saved = { tradeId: 'first', tags: ['new'], note: 'edited' }
  const server = sample()
  const optimistic = withJournal(server, saved)
  expect(optimistic.trades[0]).toMatchObject({ note: saved.note, tags: saved.tags })
  expect(optimistic.trades[1]).toBe(server.trades[1])
  expect(withJournal(server, saved, true)).toStrictEqual(server)
  const empty = withJournal(server, { ...saved, tags: [], note: '' })
  expect(empty.trades[0].note).toBe('')
  expect(withJournal(empty, saved, true)).toStrictEqual(optimistic)
  expect(server.trades[0].note).toBe('entry')
})
