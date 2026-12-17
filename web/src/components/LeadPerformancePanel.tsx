import { memo, useEffect, useId, useState } from 'react'
import { Area, AreaChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api } from '../lib/api'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { beijingDateTime, fmtSignedPct, pnlTone } from '../lib/format'
import type { CopyWatcherTargetItem, LeadPerformance } from '../lib/types'

function sample(id: string, days: number): LeadPerformance {
  const end = Date.now()
  const points: [number, number, number][] = Array.from({ length: days }, (_, i) => {
    const t = (i + 1) / days
    const roi = (id.endsWith('1') ? 18 : -6) * t - 5 * Math.sin(11 * t) + 1.2 * Math.sin(t * 37)
    return [end - 86400000 * (days - i - 1), roi, roi * 100]
  })
  const [, roi, pnl] = points[days - 1]
  let peak = 100,
    mdd = 0
  for (const [, value] of points) {
    peak = Math.max(peak, 100 + value)
    mdd = Math.max(mdd, ((peak - 100 - value) * 100) / peak)
  }
  return { roi, pnl, mdd, points, fetched_at_ms: end, stale: false }
}

// Keep fast switches local to one mounted watcher. A new session gets a fresh map.
export function createChartReader() {
  const charts = new Map<string, { expires: number; request: Promise<LeadPerformance> }>()
  return (id: string, days: number) => {
    const key = id + '/' + days
    const hit = charts.get(key)
    if (hit && hit.expires > Date.now()) return hit.request
    const request = api.getLeadPerformance(id, days, false)
    charts.delete(key)
    if (charts.size >= 24) charts.delete(charts.keys().next().value!)
    const entry = { expires: Infinity, request }
    charts.set(key, entry)
    request.then(
      (result) => {
        // A short reuse window for round trips between traders. Never extend stale responses.
        entry.expires = result?.stale || !result?.points?.length ? 0 : Date.now() + 60000
      },
      () => {
        entry.expires = 0
      },
    )
    return request
  }
}

function usePerformance(id: string, days: number, demo: boolean, readChart?: ReturnType<typeof createChartReader>) {
  const key = [demo, id, days].join('/')
  const [state, setState] = useState<{ key: string; result: LeadPerformance | null }>()
  useEffect(() => {
    let gone = false
    let timer: number
    let pending = false
    let due = 0
    async function refresh() {
      if (gone || document.visibilityState === 'hidden' || pending || Date.now() < due) return
      pending = true
      window.clearTimeout(timer)
      let delay = 600000
      try {
        const result = demo
          ? sample(id, days)
          : await (readChart ? readChart(id, days) : api.getLeadPerformance(id, days, true))
        if (!Number.isFinite(result.roi) || (readChart && !result.points?.length)) throw new Error()
        if (result.stale) delay = 60000
        else if (result.fetched_at_ms)
          delay = Math.max(60000, Math.min(delay, result.fetched_at_ms + delay - Date.now()))
        if (!gone) setState({ key, result })
      } catch {
        delay = 60000
        if (!gone)
          setState((prev) => ({
            key,
            result: prev?.key === key && prev.result ? { ...prev.result, stale: true } : null,
          }))
      }
      pending = false
      due = Date.now() + delay
      if (!gone)
        timer = window.setTimeout(() => {
          due = 0
          void refresh()
        }, delay)
    }
    document.addEventListener('visibilitychange', refresh)
    void refresh()
    return () => {
      gone = true
      document.removeEventListener('visibilitychange', refresh)
      window.clearTimeout(timer)
    }
  }, [key, id, days, demo, readChart])
  return state?.key === key ? state.result : undefined
}

export function LeadSelector({
  item,
  demo,
  active,
  onClick,
}: {
  item: CopyWatcherTargetItem
  demo: boolean
  active: boolean
  onClick: () => void
}) {
  const zh = useI18n().locale !== 'en'
  const perf = usePerformance(item.portfolio_id, 30, demo)
  const label = !item.enabled
    ? zh
      ? '已暂停'
      : 'Paused'
    : item.probe_error || !item.max_copy_count
      ? zh
        ? '待更新'
        : 'Pending'
      : item.has_open_slot
        ? (zh ? '空位 ' : 'Slots ') + item.available_slots
        : zh
          ? '满员'
          : 'Full'
  return (
    <button type="button" className="lead-choice" title={item.nickname} onClick={onClick} aria-pressed={active}>
      <span>
        <b>{item.nickname}</b>
        <small className={item.has_open_slot ? 'text-[var(--warn)]' : ''}>{label}</small>
      </span>
      <span>
        <small>
          {zh ? '30 天收益率' : '30D ROI'}
          {perf?.stale && (zh ? ' · 旧' : ' · stale')}
        </small>
        <b className={'sensitive ' + pnlTone(perf?.roi ?? 0)}>{perf ? fmtSignedPct(perf.roi) : '—'}</b>
      </span>
    </button>
  )
}

export const LeadChart = memo(function LeadChart({
  readChart,
  id,
  demo,
  days,
  setDays,
  money,
  setMoney,
}: {
  readChart: ReturnType<typeof createChartReader>
  id: string
  demo: boolean
  days: number
  setDays: (d: number) => void
  money: boolean
  setMoney: (b: boolean) => void
}) {
  const { locale } = useI18n()
  const zh = locale !== 'en'
  const cur = useCurrency()
  const uid = useId().replace(/[^a-zA-Z0-9]/g, '')
  const perf = usePerformance(id, days, demo, readChart)
  const points = perf?.points ?? []
  const rows = points.map(([time, roi, pnl]) => ({ time, roi, pnl, value: money ? pnl * cur.rate : roi }))
  const max = Math.max(0, ...rows.map((r) => r.value))
  const min = Math.min(0, ...rows.map((r) => r.value))
  const split = max === min ? 1 : max / (max - min)
  const end = rows.at(-1)
  const axis = new Intl.NumberFormat(locale, { notation: 'compact', maximumFractionDigits: 2 })
  return (
    <section className="ext-card lead-chart">
      <div className="ext-head">
        <h3>
          {zh ? '带单员历史收益' : 'Lead portfolio performance'}
          {demo && (zh ? ' · 演示' : ' · Demo')}
        </h3>
        <div className="ext-switch">
          {[7, 30, 90, 180].map((d) => (
            <button type="button" key={d} aria-pressed={d === days} onClick={() => setDays(d)}>
              {d}
              {zh ? ' 天' : 'D'}
            </button>
          ))}
        </div>
      </div>
      {perf && end ? (
        <>
          <div className="ext-stats">
            <div>
              {zh ? '区间收益率' : 'ROI'}
              <b className={'sensitive ' + pnlTone(perf.roi)}>{fmtSignedPct(perf.roi)}</b>
            </div>
            <div>
              {zh ? '区间盈亏' : 'PnL'} ({cur.code})
              <b className={'sensitive ' + pnlTone(perf.pnl)}>{cur.signedPlainMoney(perf.pnl)}</b>
            </div>
            <div>
              {zh ? '最大回撤' : 'Max drawdown'}
              <b className="sensitive">{perf.mdd.toFixed(2)}%</b>
            </div>
          </div>
          <div className="ext-head">
            <div className="ext-switch">
              <button type="button" aria-pressed={!money} onClick={() => setMoney(false)}>
                {zh ? '收益率' : 'ROI'}
              </button>
              <button type="button" aria-pressed={money} onClick={() => setMoney(true)}>
                {zh ? '盈亏金额' : 'PnL'}
              </button>
            </div>
            <small className="flex gap-3">
              <span className="txt-pos">{zh ? '盈利' : 'Profit'}</span>
              <span className="txt-neg">{zh ? '亏损' : 'Loss'}</span>
            </small>
          </div>
          <div className="sensitive">
            <ResponsiveContainer width="100%" height={198}>
              <AreaChart data={rows} margin={{ top: 12, right: 12, left: 0, bottom: 0 }}>
                <defs>
                  {['stroke', 'fill'].map((type) => (
                    <linearGradient key={type} id={uid + type} x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0" stopColor="var(--pos)" stopOpacity={type === 'fill' ? 0.27 : 1} />
                      <stop offset={split} stopColor="var(--pos)" stopOpacity={type === 'fill' ? 0.03 : 1} />
                      <stop offset={split} stopColor="var(--neg)" stopOpacity={type === 'fill' ? 0.03 : 1} />
                      <stop offset="1" stopColor="var(--neg)" stopOpacity={type === 'fill' ? 0.27 : 1} />
                    </linearGradient>
                  ))}
                </defs>
                <CartesianGrid vertical={false} stroke="var(--border)" />
                <XAxis
                  dataKey="time"
                  type="number"
                  scale="time"
                  domain={['dataMin', 'dataMax']}
                  tickFormatter={(t) => beijingDateTime(t).slice(5, 10)}
                  minTickGap={26}
                  tickLine={false}
                  axisLine={false}
                  fontSize={11}
                  stroke="var(--fg-2)"
                />
                <YAxis
                  domain={min === max ? [-1, 1] : [min, max]}
                  tickFormatter={(v) => axis.format(v) + (money ? '' : '%')}
                  width={62}
                  axisLine={false}
                  tickLine={false}
                  fontSize={11}
                  stroke="var(--fg-2)"
                />
                <ReferenceLine y={0} stroke="var(--fg-3)" strokeDasharray="4 4" />
                <Tooltip
                  content={({ payload }) => {
                    const p = payload?.[0]?.payload as typeof end | undefined
                    return p ? (
                      <div className="ext-tip">
                        {beijingDateTime(p.time).slice(0, 16)} (UTC+8)
                        <div className={pnlTone(p.roi)}>ROI　{fmtSignedPct(p.roi)}</div>
                        <div className={pnlTone(p.pnl)}>PnL　{cur.signedMoney(p.pnl)}</div>
                      </div>
                    ) : null
                  }}
                />
                <Area
                  type="linear"
                  baseValue={0}
                  dataKey="value"
                  fill={`url(#${uid}fill)`}
                  stroke={min === 0 ? 'var(--pos)' : max === 0 ? 'var(--neg)' : `url(#${uid}stroke)`}
                  fillOpacity={1}
                  isAnimationActive={false}
                  strokeWidth={2.2}
                  dot={rows.length === 1}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          <small className={perf.stale ? 'text-[var(--warn)]' : ''}>
            {perf.stale && (zh ? '更新失败 · 上次快照　' : 'Stale snapshot · ')}
            {demo ? 'Demo' : 'Binance'} · {beijingDateTime(end.time).slice(0, 16)} (UTC+8)
          </small>
        </>
      ) : (
        <p role="status">
          {perf === null
            ? zh
              ? '暂时无法取得带单组合收益'
              : 'Performance unavailable'
            : zh
              ? '正在读取历史收益…'
              : 'Loading performance…'}
        </p>
      )}
    </section>
  )
})
