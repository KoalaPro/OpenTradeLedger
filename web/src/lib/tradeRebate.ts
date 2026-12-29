import { sumAmounts } from './positionEvents'
import type { ClosedTrade, Locale } from './types'

export function formatRebatePct(value: number) {
  return value.toFixed(1).replace(/\.0$/, '') + '%'
}

export function fmtLeverage(value?: number | null): string {
  if (value == null || !Number.isFinite(value) || value <= 0) return ''
  const rounded = Math.round(value * 100) / 100
  return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(1).replace(/\.0$/, '')}x`
}

export function roiPillTone(value: number): 'is-pos' | 'is-neg' | 'is-flat' {
  if (value > 0.0001) return 'is-pos'
  if (value < -0.0001) return 'is-neg'
  return 'is-flat'
}

export function tradePendingRebate(trade: ClosedTrade): number {
  if (trade.pending_rebate_usd != null) return Math.max(0, trade.pending_rebate_usd)
  if (!hasPendingRebate(trade)) return 0
  const settled = settledTradeRebate(trade) ?? 0
  return Math.max(0, sumAmounts([trade.total_rebate_usd, -settled]) ?? 0)
}

export function tradeNetFeeBps(trade: ClosedTrade): number | null {
  if (trade.total_fee_known === false) return null
  const entryNot = trade.entry_leg.notional_usd ?? 0
  const exitNot = trade.exit_leg.notional_usd ?? 0
  const totalNotional = entryNot + exitNot
  if (totalNotional <= 0) return null
  return (trade.net_fee_usd / totalNotional) * 10000
}

export function roiBasisHint(
  trade: ClosedTrade,
  locale: Locale,
  formatMoney: (usd: number) => string,
): string | null {
  if (trade.roi_pct == null || !trade.roi_basis) return null
  const venue = locale === 'en' ? trade.venue_name : trade.venue_name_zh || trade.venue_name
  const lev = fmtLeverage(trade.leverage)
  const margin = trade.roi_margin_usd != null && trade.roi_margin_usd > 0 ? formatMoney(trade.roi_margin_usd) : ''
  if (trade.roi_basis === 'exchange_reported') {
    return locale === 'en'
      ? `Reported directly by ${venue}${lev ? ` (${lev})` : ''}`
      : `直接读取 ${venue} 官方平仓收益率${lev ? ` (${lev})` : ''}`
  }
  if (trade.roi_basis === 'exchange_margin') {
    return locale === 'en'
      ? `Based on ${venue} position margin${margin ? ` ${margin}` : ''}${lev ? ` (${lev})` : ''}`
      : `按 ${venue} 官方仓位保证金${margin ? ` ${margin}` : ''}${lev ? ` (${lev})` : ''} 计算`
  }
  if (trade.roi_basis === 'observed_live_leverage') {
    return locale === 'en'
      ? `Based on live ${lev || 'captured'} leverage margin${margin ? ` (${margin})` : ''}`
      : `按持仓期间记录的 ${lev || ''} 杠杆初始保证金${margin ? ` ${margin}` : ''} 计算`
  }
  return locale === 'en'
    ? `Based on ${venue} ${lev || ''} initial margin${margin ? ` (${margin})` : ''}`.replace(/\s+/g, ' ')
    : `按 ${venue} ${lev ? `${lev} ` : ''}初始保证金${margin ? ` ${margin}` : ''} 计算`
}

export function rebateAmountLabel(basis: ClosedTrade['rebate_basis'], pending: boolean, total = false) {
  if (basis === 'fee_offset') return 'fee_offset'
  if (basis === 'estimate') return 'rebate_estimated'
  if (pending) return 'rebate_includes_estimate'
  if (basis === 'account_allocation') return 'rebate_allocation'
  return total ? 'rebate_total' : 'leg_rebate_disc'
}

export function hasPendingRebate(trade: ClosedTrade) {
  return trade.rebate_basis === 'estimate' || trade.rebate_status === 'PENDING' || (trade.pending_rebate_usd ?? 0) > 0
}

export function realizedTradeNet(trade: ClosedTrade) {
  if (trade.net_pnl_known === false) return null
  if (trade.realized_net_pnl_usd != null) return trade.realized_net_pnl_usd
  if (!hasPendingRebate(trade)) return trade.net_pnl_usd
  return trade.pending_rebate_usd == null ? null : sumAmounts([trade.net_pnl_usd, -trade.pending_rebate_usd])
}

export function settledTradeRebate(trade: ClosedTrade) {
  if (trade.settled_rebate_usd != null) return trade.settled_rebate_usd
  if (!hasPendingRebate(trade)) return trade.total_rebate_usd
  return trade.pending_rebate_usd == null ? null : sumAmounts([trade.total_rebate_usd, -trade.pending_rebate_usd])
}

export function realizedNetFee(trade: ClosedTrade) {
  if (trade.total_fee_known === false) return null
  if (!hasPendingRebate(trade)) return trade.net_fee_usd
  return sumAmounts([trade.net_fee_usd, trade.pending_rebate_usd])
}

export function realizedReliefPct(trade: ClosedTrade) {
  if (!hasPendingRebate(trade)) return trade.effective_relief_pct
  const settled = settledTradeRebate(trade)
  const gross = trade.total_fee_usd + trade.total_discount_saved_usd
  return settled != null && gross > 0 ? 100 * (settled + trade.total_discount_saved_usd) / gross : 0
}

export function tradeNetLabel(trade: ClosedTrade, stillHolding: boolean) {
  if (stillHolding) return 'lifecycle_current_net'
  if (hasPendingRebate(trade)) return 'trade_net'
  if (trade.rebate_basis === 'fee_offset') return 'detail_net_offset'
  if (trade.rebate_basis === 'account_allocation' || (trade.account_allocated_rebate_usd ?? 0) > 0) return 'detail_net_allocated'
  if (trade.total_rebate_usd > 0) {
    const records = trade.rebate_attributions
    return records?.length && records.every(row => row.source_basis !== 'unknown')
      ? 'detail_net_after_rebate' : 'detail_net_unverified'
  }
  return 'wf_final_net'
}
