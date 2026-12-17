import { memo, useEffect, useMemo, useState } from 'react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import type { DashboardData, ExchangeSummary } from '../lib/types'
import { VenueBadge } from './VenueBadge'
import { pnlTone } from '../lib/format'

interface CalendarProps {
  days: DashboardData['calendar_days']
  accounts?: Pick<ExchangeSummary, 'venue_id' | 'display_name' | 'display_name_zh'>[]
  availableMonths: string[]
  selectedMonth: string
  onSelectMonth: (month: string) => void
}

export const MonthlyCalendar = memo(function MonthlyCalendar({
  days,
  accounts = [],
  availableMonths,
  selectedMonth,
  onSelectMonth,
}: CalendarProps) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const [selectedDay, setSelectedDay] = useState<number | null>(null)

  const months = useMemo(() => {
    const s = new Set<string>(availableMonths)
    days.forEach(d => {
      if (/^\d{4}-\d{2}/.test(d.date)) s.add(d.date.slice(0, 7))
    })
    const arr = Array.from(s).sort().reverse()
    if (!arr.length) {
      const now = new Date()
      arr.push(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`)
    }
    return arr
  }, [availableMonths, days])

  const activeMonth = /^\d{4}-\d{2}$/.test(selectedMonth) && months.includes(selectedMonth) ? selectedMonth : months[0]
  const [yStr, mStr] = activeMonth.split('-')
  const year = Number(yStr)
  const mon = Number(mStr)
  const daysInMonth = new Date(year, mon, 0).getDate()
  const firstOffset = (new Date(year, mon - 1, 1).getDay() + 6) % 7

  useEffect(() => {
    setSelectedDay(prev => (prev !== null && prev > daysInMonth ? null : null))
  }, [activeMonth, daysInMonth])

  const map = useMemo(() => {
    const m = new Map<string, DashboardData['calendar_days'][number]>()
    days.forEach(d => m.set(d.date, d))
    return m
  }, [days])

  let winDays = 0
  let lossDays = 0
  let monthSum = 0
  const cells: Array<{ day: number | null; pnl?: number; tradeCount?: number }> = []
  for (let i = 0; i < firstOffset; i++) cells.push({ day: null })
  for (let d = 1; d <= daysInMonth; d++) {
    const key = `${activeMonth}-${String(d).padStart(2, '0')}`
    const item = map.get(key)
    if (item) {
      monthSum += item.net_pnl_usd
      const isPassiveSubDollar = (item.trade_count ?? 0) === 0 && Math.abs(item.net_pnl_usd) < 0.5
      if (!isPassiveSubDollar) {
        if (item.net_pnl_usd >= 0.005) winDays++
        else if (item.net_pnl_usd <= -0.005) lossDays++
      }
    }
    cells.push({ day: d, pnl: item?.net_pnl_usd, tradeCount: item?.trade_count })
  }

  const weekdays = locale === 'en' ? ['M', 'T', 'W', 'T', 'F', 'S', 'S'] : ['一', '二', '三', '四', '五', '六', '日']
  const effectiveSelectedDay =
    selectedDay !== null && selectedDay >= 1 && selectedDay <= daysInMonth ? selectedDay : null
  const selectedKey = effectiveSelectedDay
    ? `${activeMonth}-${String(effectiveSelectedDay).padStart(2, '0')}`
    : ''
  const selectedItem = selectedKey ? map.get(selectedKey) : undefined
  const tradeActivity = selectedItem?.trade_activity ?? []
  const accountNames = new Map(accounts.map(account => [
    account.venue_id,
    locale === 'en' ? account.display_name : account.display_name_zh || account.display_name,
  ]))

  return (
    <div className="flex flex-col gap-3.5 h-full">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-baseline gap-2">
            <h2 className="t-h2 whitespace-nowrap">{t('an_cal_title')}</h2>
          </div>
          <div className="text-[12px] text-[var(--fg-3)] whitespace-nowrap mt-0.5">
            {winDays} {t('an_cal_win_days')} · {lossDays} {t('an_cal_loss_days')} · {t('an_cal_month_sum')}{' '}
            <b className={`sensitive ${pnlTone(monthSum)}`}>{cur.signedMoney(monthSum, 2)}</b>
          </div>
        </div>
        <select
          aria-label={t('an_cal_title')}
          value={/^\d{4}-\d{2}$/.test(selectedMonth) ? selectedMonth : months[0]}
          onChange={e => {
            setSelectedDay(null)
            onSelectMonth(e.target.value)
          }}
          className="otl-select h-8 px-2.5 text-[12px] cursor-pointer"
        >
          {months.map(m => (
            <option key={m} value={m}>
              {m}
            </option>
          ))}
        </select>
      </div>

      <div
        key={activeMonth}
        className="otl-panel-swap grid grid-cols-7 border-t border-l border-[var(--border)] rounded-md overflow-hidden"
      >
        {weekdays.map((w, i) => (
          <div
            key={i}
            className="py-1.5 text-center text-[12px] text-[var(--fg-3)] border-r border-b border-[var(--border)]"
          >
            {w}
          </div>
        ))}
        {cells.map((c, idx) => {
          if (c.day === null) {
            return (
              <div
                key={`e-${idx}`}
                className="h-[50px] border-r border-b border-[var(--border)] bg-[var(--surface-2)]/30"
              />
            )
          }
          const has = typeof c.pnl === 'number'
          const rawPnl = c.pnl ?? 0
          const isZeroNoise = has && Math.abs(rawPnl) < 0.005
          const isPassiveDust = has && !isZeroNoise && (c.tradeCount ?? 0) === 0 && Math.abs(rawPnl) < 0.5
          const isSignificant = has && !isZeroNoise && !isPassiveDust
          const isPos = rawPnl > 0
          const convertedAbs = Math.abs(rawPnl * cur.rate)
          const cellDecimals = convertedAbs > 0 && convertedAbs < 1 ? 2 : 0
          const roundedZero = cellDecimals === 0 && Math.round(convertedAbs) === 0
          const displayStr =
            has && !isZeroNoise
              ? cur.signedPlainMoney(rawPnl, roundedZero ? 2 : cellDecimals)
              : '—'
          const activeRing =
            effectiveSelectedDay === c.day ? 'inset 0 0 0 1.5px var(--accent)' : undefined

          return (
            <button
              key={c.day}
              type="button"
              data-no-press="true"
              onClick={() => setSelectedDay(prev => (prev === c.day ? null : c.day))}
              className="h-[50px] p-1.5 flex flex-col justify-between text-left border-0 border-r border-b border-[var(--border)] cursor-pointer text-[12px]"
              style={{
                background: isSignificant
                  ? isPos
                    ? 'var(--pos-soft)'
                    : 'var(--neg-soft)'
                  : 'transparent',
                boxShadow: activeRing,
              }}
            >
              <span className="text-[11.5px] text-[var(--fg-3)] leading-none">{c.day}</span>
              {has && !isZeroNoise ? (
                <span
                  className={`sensitive leading-none whitespace-nowrap font-medium ${
                    isSignificant ? pnlTone(rawPnl) : 'text-[var(--fg-3)]'
                  }`}
                >
                  {displayStr}
                </span>
              ) : (
                <span className="text-[var(--fg-3)] opacity-45 leading-none">—</span>
              )}
            </button>
          )
        })}
      </div>

      {effectiveSelectedDay !== null && (
        <div className="space-y-2">
          <div className="otl-panel-swap flex items-center justify-between text-[12px] text-[var(--fg-2)]">
            <span>
              {selectedKey}{' '}
              {locale === 'en' ? 'Daily Portfolio Net Change' : '单日全账户净值变动'}
            </span>
            <strong className={`sensitive ${pnlTone(selectedItem?.net_pnl_usd ?? 0)}`}>
              {cur.signedMoney(selectedItem?.net_pnl_usd ?? 0)}
            </strong>
          </div>
          {tradeActivity.length > 0 && <>
            <h3 className="m-0 pt-2 border-t border-[var(--border)] text-[12px] font-medium text-[var(--fg-2)]">{t('lifecycle_day')}</h3>
            <ul aria-label={t('lifecycle_day')} className="m-0 p-0 space-y-2">
              {tradeActivity.map(row => (
                <li key={`${row.venue_id}-${row.trade_id}`} className="flex flex-wrap items-baseline justify-between gap-2 text-[12px]">
                  <span className="flex flex-wrap items-center gap-2">
                    <VenueBadge venueId={row.venue_id} name={accountNames.get(row.venue_id)} />
                    <b>{row.symbol}</b>
                    <span className="text-[var(--fg-3)]">
                      {row.side === 'LONG' ? t('side_long') : t('side_short')} · {row.exit_count > 0 ? `${row.exit_count} ${t('lifecycle_daily_exits')}` : t('lifecycle_daily_fees')}
                    </span>
                  </span>
                  <strong className={`sensitive tabular-nums ${pnlTone(row.amount_usd ?? 0)}`}>
                    {row.amount_usd == null ? t('lifecycle_unknown') : cur.signedMoney(row.amount_usd)}
                  </strong>
                </li>
              ))}
            </ul>
          </>}
        </div>
      )}
    </div>
  )
})
