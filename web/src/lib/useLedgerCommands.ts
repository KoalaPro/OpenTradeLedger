import { useCallback, useState } from 'react'
import { type ManualSyncResult } from '../components/Sidebar'
import { api } from './api'
import { withJournal, type SavedJournal } from './dashboardRefresh'
import type { DashboardData, Locale } from './types'

import type { RefObject } from 'react'

export function useLedgerCommands({
  ledgerEpoch, allowed, loadAll, loadDashboardOnly, setError, handlePossibleAuthError,
  locale, rangeKey, demoMode, setData,
}: {
  ledgerEpoch: RefObject<number>
  allowed: RefObject<boolean>
  loadAll: () => Promise<boolean>
  loadDashboardOnly: (saved?: SavedJournal) => Promise<boolean>
  setError: (message: string) => void
  handlePossibleAuthError: (error: unknown) => boolean
  locale: Locale
  rangeKey: string
  demoMode?: boolean
  setData: React.Dispatch<React.SetStateAction<DashboardData | null>>
}) {
  const [manualSyncing, setManualSyncing] = useState(false)
  const [lastSyncResult, setLastSyncResult] = useState<ManualSyncResult>()
  const [generatingAi, setGeneratingAi] = useState(false)
  const resetCommands = useCallback(() => {
    setLastSyncResult(undefined)
    setManualSyncing(false)
    setGeneratingAi(false)
  }, [])

  const handleSync = async () => {
    const epoch = ledgerEpoch.current
    setManualSyncing(true)
    setError('')
    try {
      const syncRes = await api.triggerSync()
      await loadAll()
      if (epoch !== ledgerEpoch.current) return
      const failedEntries = Object.entries(syncRes.venues || {}).filter(([, v]) => !v.ok)
      if (failedEntries.length > 0) {
        setLastSyncResult('failed')
        const isZh = locale === 'zh-CN'
        const details = failedEntries
          .map(([vid, v]) => `${vid.toUpperCase()}: ${(isZh ? v.error_zh : v.error) || v.error || 'Error'}`)
          .join(' ； ')
        setError(
          isZh
            ? `部分交易所同步异常 — ${details}`
            : `Exchange sync errors — ${details}`,
        )
      } else if (syncRes.demo_mode) {
        setLastSyncResult('demo')
      } else if (syncRes.status === 'no_accounts' || !Object.keys(syncRes.venues ?? {}).length) {
        setLastSyncResult('no_accounts')
      } else {
        setLastSyncResult('synced')
      }
    } catch (e) {
      if (epoch !== ledgerEpoch.current) return
      setLastSyncResult('failed')
      if (handlePossibleAuthError(e)) return
      setError(e instanceof Error ? e.message : 'Sync failed')
    } finally {
      if (epoch === ledgerEpoch.current) setManualSyncing(false)
    }
  }

  const handleSaveJournal = useCallback(async (tradeId: string, tags: string[], note: string) => {
    const saved = { tradeId, tags: [...tags], note }
    const epoch = ledgerEpoch.current
    await api.saveJournal(tradeId, tags, note, demoMode)
    if (epoch !== ledgerEpoch.current || !allowed.current) return
    setData(prev => prev && withJournal(prev, saved))
    void loadDashboardOnly(saved)
  }, [allowed, demoMode, loadDashboardOnly])

  const handleGenerateAi = useCallback(async (mode: 'auto' | 'ai' | 'local_rules' = 'auto') => {
    const epoch = ledgerEpoch.current
    setGeneratingAi(true)
    setError('')
    try {
      await api.generateAiReview(rangeKey, mode, demoMode)
      await loadAll()
    } catch (e) {
      if (epoch !== ledgerEpoch.current || handlePossibleAuthError(e)) return
      setError(e instanceof Error ? e.message : 'AI review generation failed')
    } finally {
      if (epoch === ledgerEpoch.current) setGeneratingAi(false)
    }
  }, [rangeKey, demoMode, loadAll, handlePossibleAuthError])

  return { manualSyncing, lastSyncResult, generatingAi, handleSync, handleSaveJournal, handleGenerateAi, resetCommands }
}
