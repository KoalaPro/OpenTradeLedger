import type { MessageKey } from '../i18n/zh-CN'
import type { CurrencyCode } from './types'

const modeKeys: Record<string, MessageKey> = {
  LIMIT_MAKER: 'mode_LIMIT_MAKER',
  MARKET_TAKER: 'mode_MARKET_TAKER',
  STOP_MARKET: 'mode_STOP_MARKET',
  TP_MARKET: 'mode_TP_MARKET',
  REVERSE_MARKET: 'mode_REVERSE_MARKET',
  MIXED: 'mode_MIXED',
  UNKNOWN: 'mode_UNKNOWN',
}

export function executionModeLabel(code: string, t: (key: MessageKey) => string): string {
  const key = Object.hasOwn(modeKeys, code) ? modeKeys[code] : undefined
  return key ? t(key) : code
}

/** Keep exchange fill precision, including when the display currency is converted. */
export function formatExecutionFee(
  currency: { code: CurrencyCode; symbol: string; rate: number },
  usd: number,
  minimumDecimals = 4,
  allocated = false,
) {
  const converted = usd * currency.rate
  if (!Number.isFinite(converted)) return '—'
  // Leave original USD amounts intact. FX multiplication can introduce binary rounding noise.
  const amount = currency.rate === 1 ? usd : Number(converted.toPrecision(15))
  const magnitude = Math.abs(amount)
  const displayMagnitude = allocated && magnitude > 0
    ? Number(magnitude.toFixed(Math.min(18, Math.max(4, 2 - Math.floor(Math.log10(magnitude))))))
    : magnitude
  const number = magnitude && magnitude < 1e-20
    ? magnitude.toExponential()
    : (displayMagnitude || magnitude).toLocaleString('en-US', { minimumFractionDigits: minimumDecimals, maximumFractionDigits: 20 })
  const sign = amount > 0 ? '+' : amount < 0 ? '-' : ''
  return `${sign}${currency.symbol}${number}${currency.code === 'USDT' ? ' U' : ''}`
}
