import { memo, useEffect, useState } from 'react'
import { EquityChart } from './EquityChart'
import { GoalProgressBar } from './GoalProgressBar'
import { VenueBadge } from './VenueBadge'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { pnlTone } from '../lib/format'
import type { DashboardData, ExtensionSubTab, NavPage } from '../lib/types'

const BAR_COLORS: Record<string, string> = {
  binance: 'var(--dot-binance)',
  okx: 'var(--dot-okx)',
  bybit: 'var(--dot-bybit)',
  gate: 'var(--dot-gate)',
  bitget: 'var(--dot-bitget)',
  mexc: 'var(--dot-mexc)',
  easicoin: 'var(--dot-easicoin)',
  hyperliquid: 'var(--dot-hyperliquid)',
  kucoin: 'var(--dot-kucoin)',
  bingx: 'var(--dot-bingx)',
  htx: 'var(--dot-htx)',
}

export const OverviewAllocation = memo(function OverviewAllocation({
  data, totalExEquity, totalAvailableMargin, enableWatcherTab, onNavigate,
}: {
  data: DashboardData
  totalExEquity: number
  totalAvailableMargin: number
  enableWatcherTab: boolean
  onNavigate: (page: NavPage, extTab?: ExtensionSubTab) => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const [barsReady, setBarsReady] = useState(false)

  useEffect(() => {
    const reduced =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    if (reduced || typeof window === 'undefined' || typeof window.requestAnimationFrame !== 'function') {
      setBarsReady(true)
      return
    }
    const id = window.requestAnimationFrame(() => setBarsReady(true))
    return () => window.cancelAnimationFrame(id)
  }, [])

  const s = data.summary
  const curveHeadlinePnl =
    data.equity_curve.length > 0
      ? data.equity_curve[data.equity_curve.length - 1].cum_net_usd
      : s.whole_net_pnl_usd

  return (
    <>
      {data.goal && data.goal.enabled && (
        <div
          onClick={() => onNavigate('analytics')}
          className="py-3.5 px-5 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3 text-[12.5px] cursor-pointer hover:bg-[var(--surface-hover)] transition-colors"
        >
          <div className="flex flex-wrap items-baseline gap-2.5">
            <span className="font-semibold text-[var(--fg)]">{data.goal.label || t('an_goal_default')}</span>
            <span className="text-[var(--fg-2)] sensitive">
              {cur.plainMoney(data.goal.current_equity_usd)} / {cur.money(data.goal.target_usd)} (
              {((Math.round((Number(data.goal.progress_pct) + Number.EPSILON) * 10) / 10)).toFixed(1)}%)
            </span>
            {data.goal.is_reached ? (
              <span className="text-[11.5px] font-semibold text-[var(--ok)]">
                {locale === 'en' ? '· Goal Reached' : '· 已达成目标'}
              </span>
            ) : (
              <span className="text-[11.5px] text-[var(--fg-3)] hidden md:inline">
                · {t('an_goal_remaining')}{' '}
                <span className="text-[var(--fg-2)] sensitive">{cur.money(data.goal.remaining_usd)}</span>
              </span>
            )}
          </div>
          <div className="w-full sm:w-64">
            <GoalProgressBar
              progressPct={data.goal.progress_pct}
              ready={barsReady}
              reached={data.goal.is_reached}
            />
          </div>
        </div>
      )}

      {/* 7:5 Hairline Split: Cumulative Net Equity Curve × Venue Asset Allocation */}
      <section className="grid grid-cols-1 lg:grid-cols-12 border-b border-[var(--border)]">
        <div className="lg:col-span-7 py-6 px-5 lg:pl-5 lg:pr-8 lg:border-r border-[var(--border)] flex flex-col justify-between gap-4">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div>
              <h2 className="t-h2">{t('ov_curve_title')}</h2>
              <p className="m-0 text-[12px] text-[var(--fg-3)] mt-0.5">{t('ov_curve_sub')}</p>
            </div>
            <span className={`t-h1 sensitive whitespace-nowrap ${pnlTone(curveHeadlinePnl)}`}>
              {cur.signedMoney(curveHeadlinePnl)}
            </span>
          </div>
          <EquityChart points={data.equity_curve} height={214} />
        </div>

        <div className="lg:col-span-5 py-6 px-5 lg:pl-8 lg:pr-5 border-t lg:border-t-0 border-[var(--border)] flex flex-col justify-between gap-4">
          <div className="space-y-3">
            <div className="flex items-baseline justify-between gap-2">
              <h2 className="t-h2">{t('ov_alloc_title')}</h2>
              <div className="flex items-center gap-4 text-[12px]">
                {enableWatcherTab && (
                  <button
                    type="button"
                    data-testid="overview-open-watcher-btn"
                    onClick={() => onNavigate('extensions', 'watcher')}
                    className="text-[var(--fg-2)] hover:text-[var(--fg)] hover:underline cursor-pointer whitespace-nowrap"
                  >
                    {locale === 'en' ? 'Public Radar' : '公开盯盘'}
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => onNavigate('settings')}
                  className="font-medium text-[var(--accent)] hover:underline cursor-pointer whitespace-nowrap"
                >
                  {t('ov_manage_accounts')} →
                </button>
              </div>
            </div>

            <div className="h-1.5 rounded-full overflow-hidden flex gap-0.5 bg-[var(--track)]">
              {data.exchanges.map(ex => {
                const pct = Math.max(0, (ex.equity_usd / totalExEquity) * 100)
                if (pct < 0.3) return null
                return (
                  <div
                    key={ex.venue_id}
                    className="otl-bar-fill h-full"
                    style={{
                      width: `${barsReady ? pct : 0}%`,
                      background: BAR_COLORS[ex.color_token] || 'var(--accent)',
                    }}
                  />
                )
              })}
            </div>
          </div>

          <div className="divide-y divide-[var(--border)]">
            {data.exchanges.map(ex => {
              const pct = (Math.max(0, ex.equity_usd) / totalExEquity) * 100
              return (
                <div key={ex.venue_id} className="py-2.5 flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <VenueBadge
                      venueId={ex.venue_id}
                      name={locale === 'en' ? ex.display_name : ex.display_name_zh || ex.display_name}
                    />
                    <span className="text-[12px] text-[var(--fg-3)] whitespace-nowrap">{pct.toFixed(1)}%</span>
                    {ex.health_status === 'archived' && (
                      <span
                        data-testid={`overview-archived-badge-${ex.venue_id}`}
                        title={
                          locale === 'en'
                            ? 'API unbound · local historical ledger archived'
                            : 'API 已解绑 · 本地历史账单封存保留'
                        }
                        className="text-[12px] text-[var(--fg-3)] whitespace-nowrap"
                      >
                        · {locale === 'en' ? 'Archived' : '已封存'}
                      </span>
                    )}
                    {ex.health_status === 'error' && (
                      <button
                        type="button"
                        title={locale === 'en' ? ex.error_reason : ex.error_reason_zh || ex.error_reason}
                        onClick={() => onNavigate('settings')}
                        className="text-[12px] font-medium text-[var(--err)] hover:underline cursor-pointer whitespace-nowrap"
                      >
                        · {locale === 'en' ? 'API Error' : '连接报错'}
                      </button>
                    )}
                  </div>
                  <div className="flex items-center gap-3.5 whitespace-nowrap">
                    <span className={`text-[12.5px] sensitive ${pnlTone(ex.net_pnl_usd)}`}>
                      {ex.net_principal_incomplete ? '—' : cur.signedPlainMoney(ex.net_pnl_usd)}
                    </span>
                    <strong className="font-semibold sensitive text-[var(--fg)]">{cur.money(ex.equity_usd)}</strong>
                  </div>
                </div>
              )
            })}
            {data.exchanges.length > 0 && (
              <div className="pt-3 flex items-center justify-between text-[12px] text-[var(--fg-2)]">
                <span>{locale === 'en' ? 'Total Available Margin' : '可用保证金合计'}</span>
                <span className="font-semibold text-[var(--fg)] sensitive">{cur.money(totalAvailableMargin)}</span>
              </div>
            )}
          </div>
        </div>
      </section>

    </>
  )
})
