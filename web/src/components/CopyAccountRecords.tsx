import { useState } from 'react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { beijingDateTime } from '../lib/format'
import type { DashboardData } from '../lib/types'
import { VenueBadge } from './VenueBadge'

type CopyLedger = DashboardData['extensions']['copy_trading']
type Kind = 'funding' | 'receipts'
type View = Kind | 'copy'
interface Row {
  venue: string
  name: string
  time: string
  timeMs?: number
  kind: Kind
  label: string
  source?: string
  scope: string
  copyRebate?: boolean
  basis?: string
  amount: string
  id?: string
  tradeId?: string
  symbol?: string
  fee?: string
}

const pageSize = 20
const labels: Record<string, [string, string]> = {
  C2C_BUY: ['C2C 买入', 'C2C purchase'], C2C_SELL: ['C2C 卖出', 'C2C sale'],
  DEPOSIT: ['充值', 'Deposit'], WITHDRAW: ['提现', 'Withdrawal'], TRANSFER: ['合约划转', 'Futures transfer'],
}
const native = (amount: string, currency?: string) => `${/^[+-]/.test(amount) ? '' : '+'}${amount} ${currency ?? ''}`.trim()

export function CopyAccountRecords({ copy }: { copy: CopyLedger }) {
  const { locale } = useI18n()
  const en = locale === 'en'
  const cur = useCurrency()
  const [venue, setVenue] = useState('')
  const [kind, setKind] = useState<View>(Object.keys(copy.estimated_rebate_totals || {}).length ? 'copy' : 'funding')
  const [pageIndex, setPageIndex] = useState(0)
  const title = en ? 'Transaction details' : '逐笔明细'
  const kindLabels = { copy: en ? 'Copy rebates' : '跟单返佣', funding: en ? 'Cash activity' : '资金流水', receipts: en ? 'Rebate receipts' : '返佣到账' }
  const name = (v: { venue_name: string; venue_name_zh?: string }) => en ? v.venue_name : v.venue_name_zh || v.venue_name
  const copyScope = en ? 'Copy trading' : '跟单'
  const accountScope = en ? 'Account statement' : '账户账单'
  const rows: Row[] = []
  for (const r of copy.transfers) {
    rows.push({ venue: r.venue_id, name: name(r), time: r.time_ms ? beijingDateTime(r.time_ms) : r.time_str, timeMs: r.time_ms,
      kind: 'funding', label: (en ? r.direction : r.direction_zh) || r.direction, source: r.source_type,
      scope: copyScope, id: r.source_id, amount: r.native_amount != null ? native(r.native_amount, r.currency)
        : r.amount_usd != null ? cur.money(r.amount_usd) : '—' })
  }
  for (const r of copy.rebates) {
    rows.push({ venue: r.venue_id, name: name(r), time: r.time_ms ? beijingDateTime(r.time_ms) : r.time_str, timeMs: r.time_ms,
      kind: 'receipts', label: (en ? r.destination : r.destination_zh) || r.destination,
      source: r.source_type, scope: copyScope, copyRebate: true, id: r.source_id, amount: cur.signedMoney(r.rebate_usd, 4),
      fee: r.est_gross_fee_usd != null ? cur.money(r.est_gross_fee_usd, 3) : undefined })
  }
  for (const p of copy.platforms) {
    const activity = p.account_activity
    if (!activity) continue
    for (const k of ['funding', 'receipts'] as const) {
      for (const r of activity[k]) {
        const label = k === 'funding' ? (labels[r.source_type || '']?.[en ? 1 : 0] || kindLabels.funding)
          : (en ? 'Account rebate' : '账户返佣')
        rows.push({ venue: p.venue_id, name: name(p), time: beijingDateTime(r.time_ms), timeMs: r.time_ms, kind: k,
          label, source: r.source_type, scope: r.copy_estimate_basis ? (en ? 'Copy trading (estimated)' : '跟单（推算）') : accountScope,
          copyRebate: Boolean(r.copy_estimate_basis),
          basis: r.copy_estimate_basis === 'gate_pool_period'
            ? (en ? 'Own futures commission during copy funding period' : '跟单资金在场期间的本账户合约返佣')
            : r.copy_estimate_basis === 'binance_funding_period'
              ? (en ? 'Unmatched receipt between funding and transfer' : '入金至划转期间，回执未匹配普通成交') : undefined,
          amount: native(r.amount, r.currency),
          id: r.source_id, tradeId: r.trade_id, symbol: r.symbol })
      }
    }
  }
  const venues = new Map(rows.map(r => [r.venue, r.name]))
  const selected = venues.has(venue) ? venue : ''
  const scoped = selected ? rows.filter(r => r.venue === selected) : rows
  const counts = { copy: scoped.filter(r => r.copyRebate).length, funding: 0, receipts: 0 }
  for (const r of scoped) counts[r.kind]++
  const active = kind === 'copy' || counts[kind] || !scoped.length ? kind : kind === 'funding' ? 'receipts' : 'funding'
  const list = scoped.filter(r => active === 'copy' ? r.copyRebate : r.kind === active).sort((a, b) =>
    a.timeMs && b.timeMs ? b.timeMs - a.timeMs : b.time.localeCompare(a.time))
  const last = Math.max(0, Math.ceil(list.length / pageSize) - 1)
  const page = Math.min(last, pageIndex)
  const totalLines = copy.platforms.filter(p => !selected || selected === p.venue_id).flatMap(p =>
    Object.entries((active === 'copy' ? p.estimated_rebate_totals : p.account_activity?.receipt_totals) || {}).map(([coin, amount]) => `${name(p)} ${amount} ${coin}`))
  return (
    <section className="py-5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 px-5">
        <h2 className="t-h2">{title}</h2>
        {venues.size > 1 && <select className="otl-input sensitive" aria-label={en ? 'Venue' : '平台'}
          value={selected} onChange={e => { setVenue(e.target.value); setPageIndex(0) }}>
          <option value="">{en ? 'All venues' : '全部平台'}</option>
          {Array.from(venues, ([id, text]) => <option key={id} value={id}>{text}</option>)}
        </select>}
      </div>
      <div className="flex flex-wrap items-center gap-2 px-5">
        {(['copy', 'funding', 'receipts'] as const).map(k =>
          <button type="button" key={k} className="otl-btn" aria-pressed={active === k} disabled={k !== 'copy' && !counts[k]}
            onClick={() => { setKind(k); setPageIndex(0) }}>{kindLabels[k]} ({counts[k]})</button>)}
      </div>
      {active !== 'funding' && totalLines.length > 0 && <p className="px-5 text-xs text-[var(--fg-2)]">
        {active === 'copy' ? (en ? 'Estimated attribution' : '按到账回执推算') : (en ? 'Account receipts shown' : '表内账户返佣小计')} · <span className="sensitive">{totalLines.join(' · ')}</span>
      </p>}
      <div className="overflow-x-auto">
        <table className="otl-table" aria-label={title}>
          <thead><tr>
            <th>{en ? 'Venue' : '平台'}</th><th>{en ? 'Time' : '时间'} (UTC+8)</th>
            <th className="text-right">{en ? 'Amount' : '金额'}</th><th>{en ? 'Transaction' : '流水类型'}</th>
            <th>{en ? 'Statement scope' : '账单归属'}</th>{active !== 'funding' && <th>{en ? 'Symbol' : '交易对'}</th>}
            <th>{en ? 'Record ID' : '流水或订单号'}</th>{active !== 'funding' && <th>{en ? 'Trade ID' : '回执成交编号'}</th>}
          </tr></thead>
          <tbody>{!list.length && <tr><td colSpan={active === 'funding' ? 6 : 8}>{active === 'copy' ? (en ? 'No receipt links a rebate to copy trading for this selection.' : '所选账户的回执没有提供可归入跟单的返佣记录。') : (en ? 'No records' : '暂无流水')}</td></tr>}
            {list.slice(page * pageSize, (page + 1) * pageSize).map((r, i) => <tr key={i}>
              <td className="sensitive whitespace-nowrap"><VenueBadge venueId={r.venue} name={r.name} /></td>
              <td className="whitespace-nowrap">{r.time}</td>
              <td className="text-right sensitive whitespace-nowrap">{r.amount}
                {r.fee && <div className="text-xs">{en ? 'Estimated fee' : '估算扣费'} {r.fee}</div>}</td>
              <td>{r.label}{r.source && <div className="text-xs text-[var(--fg-3)]">{r.source}</div>}</td>
              <td>{r.scope}{r.basis && <div className="text-xs text-[var(--fg-3)]">{r.basis}</div>}</td>{active !== 'funding' && <td>{r.symbol || '—'}</td>}
              <td className="sensitive">{r.id || '—'}</td>
              {active !== 'funding' && <td className="sensitive">{r.tradeId || '—'}</td>}
            </tr>)}
          </tbody>
        </table>
      </div>
      {last > 0 && <div className="flex items-center justify-end gap-3 px-5">
        <button type="button" className="otl-btn" disabled={!page} onClick={() => setPageIndex(page - 1)}>{en ? 'Previous' : '上一页'}</button>
        <span>{page + 1} / {last + 1}</span>
        <button type="button" className="otl-btn" disabled={page === last} onClick={() => setPageIndex(page + 1)}>{en ? 'Next' : '下一页'}</button>
      </div>}
    </section>
  )
}
