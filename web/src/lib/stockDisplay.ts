import { fmtPrice, fmtSignedPct } from './format'
import type { DashboardData } from './types'

type Holding = DashboardData['extensions']['stocks']['holdings'][number]
type VenueRate = DashboardData['extensions']['stocks']['venue_fee_rates'][number]
type Activity = DashboardData['extensions']['stocks']['cash_ledger'][number]

export function marketLabel(market: string | undefined, locale: string): string {
  if (!market) return ''
  if (locale === 'en') return market
  return ({ HK: '港股', KR: '韩股', JP: '日股', US: '美股' } as Record<string, string>)[market] || market
}

export function feeRateApplies(rate: VenueRate, h: Holding): boolean {
  return rate.venue_id.toLowerCase() === h.venue_id.toLowerCase() &&
    (!rate.holding_channels || rate.holding_channels.includes(h.channel))
}

export function holdingKey(h: Holding): string {
  return JSON.stringify([h.venue_id, h.stock_market, h.symbol, h.channel, h.spot_token_index])
}

export function belongsToHolding(tx: Activity, h: Holding, holdings: Holding[]): boolean {
  if (tx.venue_id.toLowerCase() !== h.venue_id.toLowerCase()) return false
  if (tx.stock_market && h.stock_market && tx.stock_market !== h.stock_market) return false
  if (tx.symbol === 'USDT' || !tx.symbol) return true
  if (tx.symbol !== h.symbol) return false
  return Boolean(tx.stock_market) || !holdings.some(other =>
    other.venue_id === h.venue_id && other.symbol === h.symbol && other.stock_market !== h.stock_market,
  )
}

function nativeAmount(value: number | null | undefined, currency: string | null | undefined, signed = false): string {
  if (value == null || !Number.isFinite(value) || !currency) return '—'
  const amount = value.toLocaleString('en-US', {
    maximumFractionDigits: 6, signDisplay: signed ? 'exceptZero' : 'auto',
  })
  return `${amount} ${currency}`
}

export function stockPrice(h: Holding, field: 'avg_cost' | 'current_price', usd: (value: number) => string = fmtPrice): string {
  const native = field === 'avg_cost' ? h.avg_cost_native : h.current_price_native
  if (h.quote_currency && native != null) return nativeAmount(native, h.quote_currency)
  const price = field === 'avg_cost' ? h.avg_cost_usd : h.current_price_usd
  return price == null ? '—' : usd(price)
}

export function stockValue(h: Holding, money: (value: number) => string): string {
  return h.market_value_usd == null ? nativeAmount(h.market_value_native, h.quote_currency) : money(h.market_value_usd)
}

export function stockPnl(h: Holding, signedMoney: (value: number) => string): string {
  const amount = h.pnl_usd == null ? nativeAmount(h.pnl_native, h.quote_currency, true) : signedMoney(h.pnl_usd)
  return h.pnl_pct == null ? amount : `${amount} (${fmtSignedPct(h.pnl_pct)})`
}
