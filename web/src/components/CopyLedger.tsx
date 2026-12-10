import { useRef, useState } from 'react'
import type { DashboardData } from '../lib/types'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { fmtSignedPct, pnlTone } from '../lib/format'
import { CopyAccountRecords, copyFlowLabels, type CopyRecordView } from './CopyAccountRecords'
import { KpiCard } from './KpiCard'
import { VenueBadge } from './VenueBadge'

type Ledger = DashboardData['extensions']['copy_trading']
type Platform = Ledger['platforms'][number]
type Amount = 'invested_usd' | 'equity_usd' | 'book_pnl_usd' | 'rebate_usd' | 'combined_pnl_usd'

export function CopyLedger({ copy }: { copy: Ledger }) {
  const { locale, t } = useI18n()
  const en = locale === 'en'
  const cur = useCurrency()
  const details = useRef<HTMLElement>(null)
  const [venue, setVenue] = useState('')
  const [page, setPage] = useState(0)
  const [view, setView] = useState<CopyRecordView>(() => {
    if (Object.keys(copy.estimated_rebate_totals || {}).length) return 'copy'
    if (copy.transfers.length || copy.platforms.some(p => p.account_activity?.funding.length)) return 'funding'
    return copy.rebates.length ? 'copy' : 'receipts'
  })
  const name = (p: {venue_name: string; venue_name_zh?: string}) => en ? p.venue_name : p.venue_name_zh || p.venue_name
  const choices = new Map([...copy.transfers, ...copy.rebates, ...copy.platforms].map(p => [p.venue_id, name(p)]))
  const selected = choices.has(venue) ? venue : ''
  const platforms = copy.platforms.filter(p => !selected || p.venue_id === selected)
  const current = selected ? platforms[0] : undefined
  const estimateLabel = en ? 'Estimated copy rebates' : '跟单返佣（推算）'
  const statement = en ? 'Account statements' : '分平台账目'
  const funding = en ? 'Cash activity' : '资金流水'
  const rebates = en ? 'Copy rebates' : '跟单返佣'
  const bookLabel = en ? 'PnL before rebates' : '返佣前盈亏'
  const netLabel = en ? 'PnL with rebates' : '含返佣盈亏'
  const estimated = (totals?: Record<string,string>) => Object.entries(totals || {}).map(([coin, n]) =>
    coin === 'USDT' ? cur.signedMoney(Number(n)) : `${n} ${coin}`).join(' · ')
  function amount(total: number | null, field: Amount) {
    if (selected) return { value: current?.[field] ?? null, coverage: null }
    if (total != null && (platforms.length || choices.size)) return { value: total, coverage: null }
    const known = platforms.filter(p => p[field] != null)
    if (!known.length) return { value: null, coverage: null }
    return { value: known.reduce((n, p) => n + p[field]!, 0), coverage:
      <span className="sensitive">{known.map(name).join(en ? ', ' : '、')} · {known.length}/{platforms.length} {en ? 'accounts' : '个账户'}</span> }
  }
  const principal = amount(copy.total_invested_usd, 'invested_usd')
  const equity = amount(copy.active_equity_usd, 'equity_usd')
  const rebate = amount(copy.rebate_total_usd, 'rebate_usd')
  const projection = estimated(selected ? current?.estimated_rebate_totals : copy.estimated_rebate_totals)
  const estimatedAccounts = platforms.filter(p => Object.keys(p.estimated_rebate_totals || {}).length)
  const estimateCoverage = !selected && estimatedAccounts.length > 0 && estimatedAccounts.length < platforms.length
    ? <span className="sensitive">{estimatedAccounts.map(name).join(en ? ', ' : '、')} · {estimatedAccounts.length}/{platforms.length} {en ? 'accounts' : '个账户'}</span> : null
  const useBook = selected ? current?.combined_pnl_usd == null : copy.combined_pnl_usd == null
  const pnl = useBook ? amount(copy.book_pnl_usd,'book_pnl_usd') : amount(copy.combined_pnl_usd,'combined_pnl_usd')
  function selectVenue(id: string) {
    const accounts = copy.platforms.filter(p => !id || p.venue_id === id)
    const hasFunding = copy.transfers.some(r => !id || r.venue_id === id) || accounts.some(p => p.account_activity?.funding.length)
    const hasCopy = copy.rebates.some(r => !id || r.venue_id === id) || accounts.some(p => p.account_activity?.receipts.some(r => r.copy_estimate_basis))
    const hasReceipts = hasCopy || accounts.some(p => p.account_activity?.receipts.length)
    if ((view === 'copy' && !hasCopy) || (view === 'funding' && !hasFunding) || (view === 'receipts' && !hasReceipts)) {
      setView(hasFunding ? 'funding' : hasCopy ? 'copy' : 'receipts')
    }
    setVenue(id)
    setPage(0)
  }
  function drill(id: string, next: CopyRecordView) {
    setVenue(id)
    setView(next)
    setPage(0)
    details.current?.scrollIntoView?.({block:'start'})
    details.current?.focus({preventScroll:true})
  }
  function sourceCash(p: Platform) {
    const posted = copy.transfers.filter(r => r.venue_id === p.venue_id).map(r => ({
      label: (en ? r.direction : r.direction_zh) || r.direction,
      value: r.native_amount != null ? `${r.native_amount} ${r.currency ?? ''}` : r.amount_usd == null ? '—' : cur.money(r.amount_usd),
    }))
    const nearby = (p.account_activity?.funding || []).map(r => ({
      label: copyFlowLabels[r.source_type || '']?.[en ? 1 : 0] || r.source_type || funding, value: `${/^[+-]/.test(r.amount) ? '' : '+'}${r.amount} ${r.currency}`,
    }))
    return [...posted, ...nearby]
  }
  const money = (v: number | null | undefined, signed = false) => v == null ? '—' : signed ? cur.signedMoney(v) : cur.money(v)
  return <div data-testid="copy-module-view" className="otl-panel-swap">
    <div className="flex items-center justify-between gap-3 px-5 py-3">
      <h2 className="t-h2">{en ? 'Copy ledger' : '跟单账本'}</h2>
      {choices.size > 0 && <select className="otl-input sensitive" aria-label={en ? 'Venue' : '平台'} value={selected}
        onChange={e => selectVenue(e.target.value)}>
        <option value="">{en ? 'All accounts' : '全部平台'}</option>
        {Array.from(choices, ([id,label]) => <option key={id} value={id}>{label}</option>)}
      </select>}
    </div>
    <section className="otl-ledger-strip otl-kpi-grid">
      <KpiCard label={t('cp_invested')} value={money(principal.value)} sub={principal.coverage}
        onClick={choices.size ? () => drill(selected,'funding') : undefined}/>
      <KpiCard label={en ? 'Copy wallet balance' : '跟单余额'} value={money(equity.value)}
        sub={<span data-testid="copy-book-pnl-sub" className="sensitive">{equity.coverage}</span>}/>
      <KpiCard label={rebate.value == null && projection ? estimateLabel : t('cp_rebates')}
        value={rebate.value == null ? projection || '—' : money(rebate.value,true)}
        sub={rebate.value != null && projection ? <span className="sensitive">{estimateLabel} {projection}</span> : rebate.coverage || estimateCoverage}
        onClick={choices.size ? () => drill(selected,'copy') : undefined}/>
      <KpiCard label={useBook ? bookLabel : netLabel} value={money(pnl.value,true)} valueClass={pnlTone(pnl.value ?? 0)}
        sub={pnl.coverage || (!selected && !useBook && copy.combined_roi_pct != null ? fmtSignedPct(copy.combined_roi_pct) : null)}/>
    </section>
    <section className="copy-statement-wrap">
      <table className="otl-table copy-statement" aria-label={statement}>
        <thead><tr><th>{en ? 'Account' : '平台'}</th><th>{en ? 'Cash movements' : '资金往来'}</th>
          <th>{en ? 'Balance' : '跟单余额'}</th><th>{bookLabel}</th><th>{rebates}</th><th>{netLabel}</th></tr></thead>
        <tbody>{platforms.map(p => {
          const acct = name(p)
          const flows = sourceCash(p)
          const est = estimated(p.estimated_rebate_totals)
          const approxNet = p.combined_pnl_usd == null && p.net_with_estimated_rebates_usd != null
          const state = p.status === 'SETTLED' ? (en ? 'Settled' : '已结清') : p.status === 'ACTIVE' ? (en ? 'Active' : '进行中')
            : p.status === 'WALLET_ONLY' ? (en ? 'Wallet and account records' : '钱包与账户流水')
            : p.status === 'FLOWS_ONLY' ? (en ? 'Cash records only' : '仅有资金流水') : ''
          const fundingLines = p.invested_usd != null || p.redeemed_usd != null
            ? [{label: en ? 'Invested' : '投入', value: money(p.invested_usd)}, {label:en ? 'Returned' : '转回', value:money(p.redeemed_usd)}]
            : flows.slice(0,3)
          const missing = p.status === 'WALLET_ONLY' || p.status === 'FLOWS_ONLY'
          return <tr key={p.venue_id}>
            <th scope="row"><span className="sensitive"><VenueBadge venueId={p.venue_id} name={acct}/></span>
              {state && <small>{state}</small>}</th>
            <td className="copy-cash" data-label={funding}>
              <button className="copy-evidence" aria-label={`${acct} · ${funding}`} disabled={!flows.length}
                onClick={() => drill(p.venue_id,'funding')}>
                {fundingLines.length ? fundingLines.map((r,i) => <span key={i}>{r.label} <b className="sensitive">{r.value}</b></span>) : '—'}
                {p.invested_usd == null && flows.length > 3 && <small>{en ? 'All records' : '全部流水'} ({flows.length})</small>}
              </button>
            </td>
            <td data-label={en ? 'Balance' : '跟单余额'}><span className="sensitive">{money(p.equity_usd)}</span></td>
            <td data-label={bookLabel}><span className={`sensitive ${pnlTone(p.book_pnl_usd ?? 0)}`}>{money(p.book_pnl_usd,true)}</span>
              {missing && p.book_pnl_usd == null && <small>{en ? 'No settlement statement' : '缺少跟单结算单'}</small>}</td>
            <td data-label={rebates}><button className="copy-evidence" aria-label={`${acct} · ${rebates}`} onClick={() => drill(p.venue_id,'copy')}>
              {p.rebate_usd != null && <span className="sensitive">{money(p.rebate_usd,true)}</span>}
              {est ? <span><b className="sensitive">{est}</b> · {en ? 'estimated' : '推算'}</span> : p.rebate_usd == null && '—'}
            </button></td>
            <td data-label={netLabel}><span className={`sensitive ${pnlTone(p.combined_pnl_usd ?? p.net_with_estimated_rebates_usd ?? 0)}`}>
              {money(p.combined_pnl_usd ?? p.net_with_estimated_rebates_usd,true)}</span>
              {approxNet && <small>{en ? 'Includes estimated rebate' : '含推算返佣'}</small>}</td>
          </tr>
        })}{!platforms.length && <tr><td colSpan={6}>{en ? 'No account settlement data' : '暂无平台结算数据'}</td></tr>}</tbody>
      </table>
    </section>
    <section ref={details} tabIndex={-1} aria-label={en ? 'Ledger records' : '账本流水'}>
      <CopyAccountRecords copy={copy} selected={selected} kind={view} setKind={next => { setView(next); setPage(0) }}
        pageIndex={page} setPageIndex={setPage}/>
    </section>
  </div>
}
