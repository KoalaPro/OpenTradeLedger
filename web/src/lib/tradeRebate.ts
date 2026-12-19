import { sumAmounts } from './positionEvents'
import type { ClosedTrade } from './types'

export function formatRebatePct(value: number) {
  return value.toFixed(1).replace(/\.0$/, '') + '%'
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
