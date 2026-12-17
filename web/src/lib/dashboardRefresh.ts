import type { DashboardData } from './types'

// Only compare JSON from the API. A partial match on trade_id or timestamps
// would hide fee corrections, late exits and journal edits.
function sameJson(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false
  if (Array.isArray(a)) {
    return Array.isArray(b) && a.length === b.length && a.every((item, i) => sameJson(item, b[i]))
  }
  if (Array.isArray(b)) return false
  const keys = Object.keys(a)
  return keys.length === Object.keys(b).length && keys.every(key =>
    Object.prototype.hasOwnProperty.call(b, key) &&
    sameJson((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]),
  )
}

// Reuse unchanged rows only within the currently displayed scope. No external cache.
export function refreshDashboard(prev: DashboardData | null, next: DashboardData): DashboardData {
  if (!prev || prev.demo_mode !== next.demo_mode || prev.range_key !== next.range_key ||
      prev.venue_filter !== next.venue_filter || prev.symbol_filter !== next.symbol_filter) return next

  const byId = new Map(prev.trades.map(trade => [trade.trade_id, trade]))
  let unchanged = prev.trades.length === next.trades.length
  const trades = next.trades.map((trade, index) => {
    const before = byId.get(trade.trade_id)
    const row = before && sameJson(before, trade) ? before : trade
    if (prev.trades[index] !== row) unchanged = false
    return row
  })
  return {
    ...next,
    trades: unchanged ? prev.trades : trades,
    equity_curve: sameJson(prev.equity_curve, next.equity_curve) ? prev.equity_curve : next.equity_curve,
    calendar_days: sameJson(prev.calendar_days, next.calendar_days) ? prev.calendar_days : next.calendar_days,
    available_months: sameJson(prev.available_months, next.available_months) ? prev.available_months : next.available_months,
  }
}

export type SavedJournal = { tradeId: string; tags: string[]; note: string }

// The read after a save can return the prior empty journal. Preserve the local
// acknowledgement until a populated server response is available.
export function withJournal(data: DashboardData, saved: SavedJournal, onlyIfEmpty = false): DashboardData {
  const { tradeId, tags, note } = saved
  if (onlyIfEmpty && !note && !tags.length) return data
  const trades = data.trades.map(trade => {
    if (trade.trade_id !== tradeId || (onlyIfEmpty && (trade.note || trade.tags?.length))) return trade
    return { ...trade, tags, note }
  })
  return { ...data, trades }
}
