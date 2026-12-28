import { useState } from 'react'
import { useI18n } from '../../i18n'
import type { BarkAlertKind, BarkNotificationPolicy } from '../../lib/types'

const options: [BarkAlertKind, string, string][] = [
  ['watch_slot', '跟单空位响铃', 'Copy slot alarm'],
  ['watch_open', '带单员开仓或加仓', 'Trader opens or adds'],
  ['watch_reduce', '带单员首次减仓', 'First reduction'],
  ['watch_close', '带单员全部平仓', 'Full close summary'],
  ['watch_one_way', '带单员方向未明的买卖', 'Trades with unknown position action'],
  ['account_close', '我的账户减仓或平仓入账', 'My booked reductions and closes'],
  ['sync_error', '我的账户同步异常', 'My account sync errors'],
]

interface Props {
  policy?: BarkNotificationPolicy
  standalone?: boolean
  onSave: (value: BarkNotificationPolicy) => Promise<void | boolean>
  onSaved: () => void
  onError: (message: string) => void
}

export function BarkNotificationRules({ policy, standalone = false, onSave, onSaved, onError }: Props) {
  const zh = useI18n().locale === 'zh-CN'
  const [draft, setDraft] = useState<BarkNotificationPolicy>(policy ?? {
    limit_hours: false, start: '08:00', end: '22:00', kinds: options.map(([kind]) => kind),
  })
  const [saving, setSaving] = useState(false)
  const invalid = draft.limit_hours && (!draft.start || !draft.end || draft.start === draft.end)
  const toggleKind = (kind: BarkAlertKind) => setDraft(prev => ({
    ...prev, kinds: prev.kinds.includes(kind) ? prev.kinds.filter(k => k !== kind) : [...prev.kinds, kind],
  }))
  return (
    <div className={standalone ? 'space-y-3' : 'border-t border-[var(--border)] pt-4 space-y-3'}>
      {standalone ? (
        <div>
          <h3 className="t-h2">{zh ? 'Bark 通知时段与类型' : 'Bark Notification Hours & Types'}</h3>
          <p className="m-0 text-[12px] text-[var(--fg-3)] mt-0.5">
            {zh
              ? '按北京时间控制静默时段并勾选需要推送的事件类型。'
              : 'Control quiet hours (UTC+8) and choose which alert types are pushed.'}
          </p>
        </div>
      ) : (
        <div className="text-[13px] font-semibold text-[var(--fg)]">
          {zh ? 'Bark 通知时段与类型' : 'Bark notification hours & types'}
        </div>
      )}
      <fieldset disabled={saving} className="border-0 p-0 m-0 min-w-0 space-y-3">
        <legend className="sr-only">
          {zh ? 'Bark 通知时段与类型' : 'Bark notification hours & types'}
        </legend>
        <label className="flex items-center gap-2 text-[13px]">
          <input type="checkbox" checked={draft.limit_hours} onChange={e => setDraft({
            ...draft, limit_hours: e.target.checked, start: draft.start || '08:00', end: draft.end || '22:00',
          })} />
          {zh ? '仅在指定时段通知（北京时间）' : 'Only notify during these hours (UTC+8)'}
        </label>
        {draft.limit_hours && <div className="flex flex-wrap gap-3 items-center text-[13px]">
          {(['start', 'end'] as const).map(field => (
            <label key={field} className="inline-flex items-center gap-2">
              {field === 'start' ? (zh ? '开始' : 'From') : (zh ? '结束' : 'Until')}
              <input type="time" required value={draft[field]} className="otl-input"
                onChange={e => setDraft({ ...draft, [field]: e.target.value })} />
            </label>
          ))}
          {draft.start > draft.end && <span>{zh ? '次日结束' : 'Ends the next day'}</span>}
          {invalid && <span role="alert">{zh ? '请填写两个不同的时间' : 'Choose two different times'}</span>}
        </div>}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {options.map(([kind, cn, en]) => {
            const active = draft.kinds.includes(kind)
            return (
              <label
                key={kind}
                className={`flex items-center gap-2.5 px-3 py-2 rounded-md border text-[12.5px] cursor-pointer transition-colors ${
                  active
                    ? 'border-[var(--accent)]/45 bg-[var(--accent-soft)] text-[var(--fg)]'
                    : 'border-[var(--border)] bg-transparent text-[var(--fg-2)] hover:bg-[var(--surface-hover)]'
                }`}
              >
                <input
                  type="checkbox"
                  checked={active}
                  onChange={() => toggleKind(kind)}
                  className="accent-[var(--accent)] shrink-0"
                />
                <span className="leading-snug">{zh ? cn : en}</span>
              </label>
            )
          })}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
          <p className="m-0 text-[12px] text-[var(--fg-3)] flex-1 min-w-[200px]">{zh
            ? '只推送勾选的类型。时段外的自动提醒会跳过，早上不会集中补发。手动测试可随时发送。'
            : 'Only selected alerts are sent. Alerts skipped outside the window are not queued. Manual tests work at any time.'}</p>
          <button type="button" disabled={invalid || saving} className="otl-btn otl-btn-primary shrink-0" onClick={async () => {
            setSaving(true)
            try {
              if (await onSave(draft) !== false) onSaved()
            } catch (err) {
              onError(err instanceof Error ? err.message : (zh ? '保存失败' : 'Save failed'))
            } finally {
              setSaving(false)
            }
          }}>{zh ? '保存通知规则' : 'Save notification rules'}</button>
        </div>
      </fieldset>
    </div>
  )
}
