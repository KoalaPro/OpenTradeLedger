import { useEffect, useState } from 'react'
import { api } from './api'
import type { LeadPerformance } from './types'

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

export function usePerformance(id: string, days: number, demo: boolean, readChart?: ReturnType<typeof createChartReader>) {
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
