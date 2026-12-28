import { useEffect, useState } from 'react'
import { FloatingModal } from '../FloatingModal'
import { VenueBadge } from '../VenueBadge'
import { useI18n } from '../../i18n'
import type { ExchangeAdapterInfo } from '../../lib/types'

export interface RenamingExchangeTarget {
  seq: number
  adapter: ExchangeAdapterInfo
  accountId: string
  currentCustomLabel: string
  currentDisplayName: string
  formRevision: string | undefined
}

interface ExchangeRenameModalProps {
  target: RenamingExchangeTarget | null
  onClose: () => void
  onRenameExchange: (venueId: string, label: string, expectedRevision?: string) => Promise<void>
  flashOk: (msg: string, ms?: number) => void
  setErrorMsg: (msg: string) => void
}

export function ExchangeRenameModal({
  target,
  onClose,
  onRenameExchange,
  flashOk,
  setErrorMsg,
}: ExchangeRenameModalProps) {
  const { locale } = useI18n()
  const isZh = locale === 'zh-CN'

  const [label, setLabel] = useState('')
  const [saving, setSaving] = useState(false)
  const [localError, setLocalError] = useState('')

  useEffect(() => {
    if (target) {
      setLabel(target.currentCustomLabel)
      setLocalError('')
      setSaving(false)
    }
  }, [target])

  const adName = target
    ? locale === 'en'
      ? target.adapter.display_name
      : target.adapter.display_name_zh || target.adapter.display_name
    : ''

  const trimmed = label.trim()
  const previewName = (() => {
    if (!target) return ''
    if (!trimmed) {
      return isZh ? `恢复默认名称（${adName}）` : `Default (${adName})`
    }
    const low = trimmed.toLowerCase()
    const baseEn = target.adapter.display_name.toLowerCase()
    const baseZh = (target.adapter.display_name_zh || target.adapter.display_name).toLowerCase()
    if (low.startsWith(baseEn) || low.startsWith(baseZh)) return trimmed
    return `${adName} · ${trimmed}`
  })()

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!target || saving) return
    setSaving(true)
    setLocalError('')
    setErrorMsg('')
    try {
      await onRenameExchange(target.accountId, trimmed, target.formRevision)
      flashOk(
        trimmed
          ? isZh
            ? `已重命名为「${trimmed}」，全站页面显示已同步更新`
            : `Renamed to "${trimmed}" across all views`
          : isZh
            ? '已恢复默认账户名称，全站页面显示已同步更新'
            : 'Restored default account name across all views',
        3200,
      )
      onClose()
    } catch (err) {
      const msg =
        err instanceof Error ? err.message : isZh ? '修改名称失败，请重试' : 'Failed to rename account'
      setLocalError(msg)
      setErrorMsg(msg)
    } finally {
      setSaving(false)
    }
  }

  return (
    <FloatingModal
      open={Boolean(target)}
      onClose={() => {
        if (!saving) onClose()
      }}
      testId="rename-exchange-modal"
      maxWidthClass="max-w-[440px]"
      title={
        target ? (
          <span className="inline-flex items-center gap-2">
            <VenueBadge venueId={target.adapter.venue_id} name={adName} />
            <span>{isZh ? '修改账户名称' : 'Rename Account'}</span>
          </span>
        ) : (
          ''
        )
      }
      subtitle={
        target
          ? isZh
            ? `当前显示：${target.currentDisplayName}`
            : `Currently shown as: ${target.currentDisplayName}`
          : undefined
      }
    >
      <form onSubmit={e => void handleSubmit(e)} className="px-6 py-5 space-y-4">
        <label className="block space-y-1.5">
          <span className="block text-[13px] font-medium text-[var(--fg-2)]">
            {isZh ? '自定义名称（留空可恢复默认名）' : 'Custom Name (leave blank for default)'}
          </span>
          <input
            type="text"
            autoFocus
            maxLength={60}
            data-testid="rename-exchange-input"
            value={label}
            disabled={saving}
            onChange={e => setLabel(e.target.value)}
            placeholder={
              isZh ? '例如：主力号、趋势量化、子号 A' : 'e.g. Main, Quant Sub, Spot Vault'
            }
            className="otl-input h-9 w-full"
          />
        </label>

        <div className="rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-3 py-2 text-[12px] text-[var(--fg-2)] space-y-1">
          <div>
            <span className="text-[var(--fg-3)]">
              {isZh ? '全站展示预览：' : 'Preview across pages: '}
            </span>
            <span className="font-medium text-[var(--fg)]">{previewName}</span>
          </div>
          <div className="text-[var(--fg-3)]">
            {isZh
              ? '仅修改本机展示名称，无需重填 API 密钥，总览、成交、分析与扩展模块将同步更新。'
              : 'Updates display name locally without re-entering API keys. Overview, Trades, Analytics, and Extensions update immediately.'}
          </div>
        </div>

        {localError && (
          <div
            role="alert"
            className="pl-3 border-l-2 border-[var(--err)] text-[12px] text-[var(--err)]"
          >
            {localError}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-1">
          <button
            type="button"
            disabled={saving}
            onClick={onClose}
            className="otl-btn"
          >
            {isZh ? '取消' : 'Cancel'}
          </button>
          <button
            type="submit"
            data-testid="save-rename-exchange-btn"
            disabled={saving}
            className="otl-btn otl-btn-primary"
          >
            {saving
              ? isZh
                ? '保存中…'
                : 'Saving…'
              : isZh
                ? '保存名称'
                : 'Save Name'}
          </button>
        </div>
      </form>
    </FloatingModal>
  )
}
