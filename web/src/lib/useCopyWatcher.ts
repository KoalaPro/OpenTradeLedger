import { useCallback, useEffect, useRef, useState } from 'react'
import { useI18n } from '../i18n'
import { api, ApiError } from './api'
import type { CopyWatcherStatusPayload, CopyWatcherTargetItem } from './types'

export function useCopyWatcher() {
  const { locale } = useI18n()
  const isZh = locale !== 'en'

  const [status, setStatus] = useState<CopyWatcherStatusPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [rawInput, setRawInput] = useState('')
  const [newSlotAlert, setNewSlotAlert] = useState(true)
  const [newTradeAlert, setNewTradeAlert] = useState(true)
  const [adding, setAdding] = useState(false)
  const [guideOpen, setGuideOpen] = useState(true)
  const userToggledGuide = useRef(false)
  const activeRead = useRef<number | null>(null)
  const [configOpen, setConfigOpen] = useState(false)
  const [slotIntervalInput, setSlotIntervalInput] = useState('10')
  const [tradeIntervalInput, setTradeIntervalInput] = useState('30')
  const [cooldownInput, setCooldownInput] = useState('180')
  const [savingConfig, setSavingConfig] = useState(false)
  const [testingId, setTestingId] = useState<string>('')
  const [copiedId, setCopiedId] = useState<string>('')
  const [feedback, setFeedback] = useState<{ kind: 'ok' | 'err'; text: string; shareUrl?: string } | null>(null)

  const flash = (kind: 'ok' | 'err', text: string) => {
    setFeedback({ kind, text })
    if (kind === 'ok') {
      window.setTimeout(() => {
        setFeedback((prev) => (prev?.text === text ? null : prev))
      }, 3200)
    }
  }

  // A read started before a successful edit must not replace its newer switches.
  const readGeneration = useRef(0)
  const [busyTargets, setBusyTargets] = useState<Set<string>>(new Set())
  const markTarget = (id: string, busy: boolean) =>
    setBusyTargets((previous) => {
      const next = new Set(previous)
      if (busy) next.add(id)
      else next.delete(id)
      return next
    })

  const fetchStatus = useCallback(
    async (forceRefresh = false, background = false) => {
      if (background && (activeRead.current !== null || document.visibilityState === 'hidden')) return
      const generation = ++readGeneration.current
      activeRead.current = generation
      if (forceRefresh) setRefreshing(true)
      try {
        const res = await api.getCopyWatcher(forceRefresh)
        if (generation !== readGeneration.current) return
        setStatus(res)
        if (background) return
        setSlotIntervalInput(String(res.interval_sec ?? 10))
        setTradeIntervalInput(String(res.trade_poll_sec ?? 30))
        setCooldownInput(String(res.cooldown_sec ?? 180))
        if (!userToggledGuide.current) {
          setGuideOpen((res.items || []).length === 0)
        }
      } catch (err) {
        if (!background && generation === readGeneration.current)
          flash('err', err instanceof Error ? err.message : 'Failed to load radar status')
      } finally {
        if (activeRead.current === generation) {
          activeRead.current = null
          setLoading(false)
          setRefreshing(false)
        }
      }
    },
    [],
  )

  useEffect(() => {
    const poll = () => void fetchStatus(false, true)
    void fetchStatus(false)
    const timer = window.setInterval(poll, 10000)
    document.addEventListener('visibilitychange', poll)
    return () => {
      ++readGeneration.current
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', poll)
    }
  }, [fetchStatus])

  const hasBark = Boolean(status?.channels?.bark)

  const handleAdd = async (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    if (!rawInput.trim() || adding) return
    const existingIds = new Set((status?.items || []).map((x) => x.portfolio_id))
    setAdding(true)
    setFeedback(null)
    try {
      const res = await api.addCopyWatcherTargets(rawInput.trim(), hasBark && newSlotAlert, hasBark && newTradeAlert)
      const inputIds =
        res.added_portfolio_ids ?? Array.from(rawInput.matchAll(/(?:^|\D)(\d{15,22})(?!\d)/g), (m) => m[1])
      const allAlreadyExisted = inputIds.length > 0 && inputIds.every((id) => existingIds.has(id))
      ++readGeneration.current
      setStatus((current) => {
        if (!current || current === status || current.demo_mode !== res.demo_mode) return res
        const additions = res.items.filter(
          (item) =>
            inputIds.includes(item.portfolio_id) &&
            !existingIds.has(item.portfolio_id) &&
            !current.items.some((existing) => existing.portfolio_id === item.portfolio_id),
        )
        return { ...current, items: [...current.items, ...additions] }
      })
      setRawInput('')
      if (inputIds.length) setSelected(inputIds[0])
      setShowAdd(false)
      if (!userToggledGuide.current) setGuideOpen(false)
      const slotSec = res.interval_sec ?? status?.interval_sec ?? 10
      const tradeSec = res.trade_poll_sec ?? status?.trade_poll_sec ?? 30
      const historyUnavailable = res.items.some((item) => inputIds.includes(item.portfolio_id) && item.trade_stale)
      if (historyUnavailable) {
        flash(
          'err',
          isZh
            ? '目标已保存。公开成交数据暂不可用，稍后将自动重试。'
            : 'Target saved. Public trade history is unavailable and will be retried.',
        )
      } else if (allAlreadyExisted) {
        flash(
          'ok',
          isZh
            ? '盯盘目标已保存：已刷新最新快照，并完整保留你原有的监控、响铃与推送开关设置'
            : 'Watch target saved: refreshed snapshot and preserved your existing alert & monitoring toggles',
        )
      } else {
        flash(
          'ok',
          isZh
            ? `盯盘目标已保存！已接入后台 ${slotSec} 秒空位扫描与 ${tradeSec} 秒持仓推算雷达`
            : `Watch target saved · Active on ${slotSec}s slot & ${tradeSec}s position radar`,
        )
      }
    } catch (err) {
      const link = err instanceof ApiError ? err.shareUrl : undefined
      const shareUrl =
        link && /^https:\/\/(?:www\.)?binance\.com\/(?:[a-z]{2}(?:-[a-z]{2,4})?\/)?qr\/dplk[a-z0-9]+$/i.test(link)
          ? link
          : undefined
      setFeedback({ kind: 'err', text: err instanceof Error ? err.message : 'Failed to add lead trader', shareUrl })
    } finally {
      setAdding(false)
    }
  }

  const handlePatch = async (
    item: CopyWatcherTargetItem,
    patch: { enabled?: boolean; slot_alert?: boolean; trade_alert?: boolean },
  ) => {
    markTarget(item.portfolio_id, true)
    try {
      const res = await api.patchCopyWatcherTarget(item.portfolio_id, patch)
      ++readGeneration.current
      const updated = res.items.find((target) => target.portfolio_id === item.portfolio_id)
      if (updated)
        setStatus(
          (current) =>
            current && {
              ...current,
              items: current.items.map((target) => (target.portfolio_id === updated.portfolio_id ? updated : target)),
            },
        )
      if (typeof patch.slot_alert === 'boolean') {
        flash(
          'ok',
          isZh
            ? `已${patch.slot_alert ? '开启' : '关闭'}「${item.nickname}」空位秒抢响铃`
            : `${patch.slot_alert ? 'Enabled' : 'Disabled'} slot alarm for ${item.nickname}`,
        )
      } else if (typeof patch.trade_alert === 'boolean') {
        flash(
          'ok',
          isZh
            ? `已${patch.trade_alert ? '开启' : '关闭'}「${item.nickname}」开平仓信号推送`
            : `${patch.trade_alert ? 'Enabled' : 'Disabled'} trade alerts for ${item.nickname}`,
        )
      } else if (typeof patch.enabled === 'boolean') {
        flash(
          'ok',
          isZh
            ? `已${patch.enabled ? '恢复' : '暂停'}「${item.nickname}」后台盯盘`
            : `${patch.enabled ? 'Resumed' : 'Paused'} radar for ${item.nickname}`,
        )
      }
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to update target settings')
    } finally {
      markTarget(item.portfolio_id, false)
    }
  }

  const handleDelete = async (portfolioId: string, nickname: string) => {
    markTarget(portfolioId, true)
    try {
      await api.deleteCopyWatcherTarget(portfolioId)
      ++readGeneration.current
      setStatus(
        (current) =>
          current && { ...current, items: current.items.filter((item) => item.portfolio_id !== portfolioId) },
      )
      flash('ok', isZh ? `已停止盯盘并移除：${nickname}` : `Removed ${nickname}`)
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to remove target')
    } finally {
      markTarget(portfolioId, false)
    }
  }

  const handleSaveConfig = async () => {
    if (savingConfig) return
    const slotSec = Number(slotIntervalInput)
    const tradeSec = Number(tradeIntervalInput)
    const coolSec = Number(cooldownInput)
    setSavingConfig(true)
    setFeedback(null)
    try {
      const res = await api.updateCopyWatcherConfig({
        interval_sec: slotSec,
        trade_interval_sec: tradeSec,
        cooldown_sec: coolSec,
      })
      ++readGeneration.current
      setStatus(
        (current) =>
          current && {
            ...current,
            interval_sec: res.interval_sec,
            trade_poll_sec: res.trade_poll_sec,
            cooldown_sec: res.cooldown_sec,
          },
      )
      setSlotIntervalInput(String(res.interval_sec))
      setTradeIntervalInput(String(res.trade_poll_sec))
      setCooldownInput(String(res.cooldown_sec))
      setConfigOpen(false)
      flash(
        'ok',
        isZh
          ? `盯盘频率已生效：名额每 ${res.interval_sec}s 扫描 · 持仓每 ${res.trade_poll_sec}s 推算 · 响铃冷却 ${res.cooldown_sec}s`
          : `Polling updated: Slots ${res.interval_sec}s · Positions ${res.trade_poll_sec}s · Cooldown ${res.cooldown_sec}s`,
      )
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to save polling intervals')
    } finally {
      setSavingConfig(false)
    }
  }

  const handleTestRing = async (portfolioId: string) => {
    setTestingId(portfolioId)
    setFeedback(null)
    try {
      await api.testNotify({ portfolio_id: portfolioId })
      flash(
        'ok',
        isZh
          ? 'Bark 已接收测试提醒。只有实际空位提醒会打开币安。'
          : 'Bark accepted the test alert. Only an available-slot alert opens Binance.',
      )
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Test push failed')
    } finally {
      setTestingId('')
    }
  }

  const copyLinkSafe = async (id: string, url: string) => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(url)
      } else {
        const ta = document.createElement('textarea')
        ta.value = url
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        document.execCommand('copy')
        document.body.removeChild(ta)
      }
      setCopiedId(id)
      window.setTimeout(() => setCopiedId((prev) => (prev === id ? '' : prev)), 1800)
    } catch {
      // ignore clipboard restrictions
    }
  }

  const items = status?.items || []
  const [selected, setSelected] = useState('')
  const [showAdd, setShowAdd] = useState(false)
  const current = items.find((i) => i.portfolio_id === selected) ?? items[0]

  return {
    isZh, status, loading, refreshing, rawInput, setRawInput, newSlotAlert, setNewSlotAlert,
    newTradeAlert, setNewTradeAlert, adding, guideOpen, setGuideOpen, userToggledGuide,
    configOpen, setConfigOpen, slotIntervalInput, setSlotIntervalInput, tradeIntervalInput,
    setTradeIntervalInput, cooldownInput, setCooldownInput, savingConfig, testingId,
    copiedId, feedback, setFeedback, busyTargets, fetchStatus, hasBark, handleAdd, handlePatch,
    handleDelete, handleSaveConfig, handleTestRing, copyLinkSafe, items, setSelected,
    showAdd, setShowAdd, current,
  }
}
