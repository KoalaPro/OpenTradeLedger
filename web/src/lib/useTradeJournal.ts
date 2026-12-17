import { useEffect, useMemo, useRef, useState } from 'react'
import { useI18n } from '../i18n'
import type { ClosedTrade } from './types'

type Draft = { tags: string[]; note: string }

function tagsEqual(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((v, idx) => v === b[idx])
}

export function useTradeJournal(
  selected: ClosedTrade | null,
  canSaveJournal: boolean,
  onSaveJournal: (tradeId: string, tags: string[], note: string) => Promise<void>,
) {
  const { locale } = useI18n()
  const [draftMap, setDraftMap] = useState<Record<string, Draft>>({})
  const draftMapRef = useRef(draftMap)
  // A save can finish after another edit or after the selection changes.
  function updateDrafts(next: Record<string, Draft>) {
    draftMapRef.current = next
    setDraftMap(next)
  }
  const [committedMap, setCommittedMap] = useState<
    Record<
      string,
      { tags: string[]; note: string; prevServerTags: string[]; prevServerNote: string }
    >
  >({})
  const [savingCountById, setSavingCountById] = useState<Record<string, number>>({})
  const [savedAckById, setSavedAckById] = useState<Record<string, boolean>>({})
  const [saveErrorById, setSaveErrorById] = useState<Record<string, string>>({})
  const savedTimersRef = useRef<Record<string, number>>({})

  const clearSavedIndicatorsFor = (tradeId: string) => {
    if (!tradeId) return
    const timer = savedTimersRef.current[tradeId]
    if (timer !== undefined) {
      window.clearTimeout(timer)
      delete savedTimersRef.current[tradeId]
    }
    setSavedAckById(prev => (prev[tradeId] ? { ...prev, [tradeId]: false } : prev))
    setSaveErrorById(prev => (prev[tradeId] ? { ...prev, [tradeId]: '' } : prev))
  }

  useEffect(() => {
    const timers = savedTimersRef.current
    return () => {
      for (const timer of Object.values(timers)) {
        window.clearTimeout(timer)
      }
    }
  }, [])

  const activeTradeId = selected?.trade_id ?? ''
  const currentDraft = activeTradeId ? draftMap[activeTradeId] : undefined
  const committedForSelected = useMemo(() => {
    if (!selected) return undefined
    const c = committedMap[selected.trade_id]
    if (!c) return undefined
    const serverUnchanged =
      (selected.note ?? '') === c.prevServerNote && tagsEqual(selected.tags ?? [], c.prevServerTags)
    return serverUnchanged ? c : undefined
  }, [selected, committedMap])
  const draft = currentDraft ?? committedForSelected ?? selected
  const draftTags = draft?.tags ?? []
  const draftNote = draft?.note ?? ''
  const saving = activeTradeId ? (savingCountById[activeTradeId] ?? 0) > 0 : false
  const savedAck = activeTradeId ? Boolean(savedAckById[activeTradeId]) : false
  const saveError = activeTradeId ? (saveErrorById[activeTradeId] ?? '') : ''

  function editDraft(change: (base: Draft) => Draft) {
    if (!activeTradeId) return
    clearSavedIndicatorsFor(activeTradeId)
    const base = draftMapRef.current[activeTradeId] ?? { tags: draftTags, note: draftNote }
    const entry = change(base)
    updateDrafts({ ...draftMapRef.current, [activeTradeId]: entry })
  }

  function toggleTag(tag: string) {
    editDraft(({ tags, note }) => ({
      tags: tags.includes(tag) ? tags.filter(x => x !== tag) : [...tags, tag],
      note,
    }))
  }

  function editNote(note: string) {
    editDraft(base => ({ ...base, note }))
  }

  const handleSave = async () => {
    if (!selected || !canSaveJournal) return
    const targetId = selected.trade_id
    const sentTags = [...draftTags]
    const sentNote = draftNote
    const origServerTags = [...(selected.tags ?? [])]
    const origServerNote = selected.note ?? ''

    clearSavedIndicatorsFor(targetId)
    setSavingCountById(prev => ({ ...prev, [targetId]: (prev[targetId] ?? 0) + 1 }))

    try {
      await onSaveJournal(targetId, sentTags, sentNote)
      setCommittedMap(prev => ({
        ...prev,
        [targetId]: {
          tags: sentTags,
          note: sentNote,
          prevServerTags: origServerTags,
          prevServerNote: origServerNote,
        },
      }))

      const latestDraft = draftMapRef.current[targetId]
      const unchanged =
        !latestDraft || (latestDraft.note === sentNote && tagsEqual(latestDraft.tags, sentTags))

      if (unchanged) {
        if (latestDraft) {
          const next = { ...draftMapRef.current }
          delete next[targetId]
          updateDrafts(next)
        }
        setSavedAckById(prev => ({ ...prev, [targetId]: true }))
        const prevTimer = savedTimersRef.current[targetId]
        if (prevTimer !== undefined) window.clearTimeout(prevTimer)
        savedTimersRef.current[targetId] = window.setTimeout(() => {
          setSavedAckById(prev => (prev[targetId] ? { ...prev, [targetId]: false } : prev))
          delete savedTimersRef.current[targetId]
        }, 2000)
      }
    } catch (err) {
      const msg =
        err instanceof Error
          ? err.message
          : locale === 'en'
            ? 'Failed to save journal note'
            : '保存复盘笔记失败，请稍后重试'
      setSaveErrorById(prev => ({ ...prev, [targetId]: msg }))
    } finally {
      setSavingCountById(prev => {
        const nextCount = Math.max(0, (prev[targetId] ?? 1) - 1)
        if (nextCount === 0) {
          if (!(targetId in prev)) return prev
          const next = { ...prev }
          delete next[targetId]
          return next
        }
        return { ...prev, [targetId]: nextCount }
      })
    }
  }

  return { draftTags, draftNote, saving, savedAck, saveError, handleSave, toggleTag, editNote }
}
