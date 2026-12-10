import { useState } from 'react'
import { useI18n } from '../i18n'
import { beijingDateTime } from '../lib/format'
import type { CopyAccountActivity } from '../lib/types'

const pageSize = 20
const sourceLabels: Record<string, [string, string]> = {
  C2C_BUY: ['C2C 买入', 'C2C purchase'],
  C2C_SELL: ['C2C 卖出', 'C2C sale'],
  DEPOSIT: ['充值', 'Deposit'],
  WITHDRAW: ['提现', 'Withdrawal'],
  TRANSFER: ['合约划转', 'Futures transfer'],
  COMMISSION_REBATE: ['手续费返佣', 'Commission rebate'],
}

export function CopyAccountRecords({ name, activity }: { name: string; activity: CopyAccountActivity }) {
  const { locale } = useI18n()
  const en = locale === 'en'
  const [selection, setSelection] = useState<'funding' | 'receipts'>('funding')
  const [pageIndex, setPageIndex] = useState(0)
  const active = activity[selection].length ? selection : selection === 'funding' ? 'receipts' : 'funding'
  const rows = activity[active]
  const lastPage = Math.max(0, Math.ceil(rows.length / pageSize) - 1)
  const page = Math.min(lastPage, pageIndex)
  const titles = { funding: en ? 'Cash activity' : '资金流水', receipts: en ? 'Rebate receipts' : '返佣到账' }
  const heading = en ? 'Account records' : '逐笔明细'
  const totals = Object.entries(activity.receipt_totals).map(([currency, amount]) => `${amount} ${currency}`)
  return (
    <section className="py-5 space-y-3 border-b border-[var(--border)]">
      <h2 className="t-h2 px-5"><span className="sensitive">{name}</span> · {heading}</h2>
      <div className="flex flex-wrap gap-2 items-center px-5">
        {(['funding', 'receipts'] as const).map(kind => (
          <button type="button" className={`otl-btn ${active === kind ? 'text-[var(--accent)]' : ''}`} key={kind}
            aria-pressed={active === kind} disabled={!activity[kind].length} onClick={() => { setSelection(kind); setPageIndex(0) }}>
            {titles[kind]} ({activity[kind].length})
          </button>
        ))}
        {active === 'receipts' && <span className="sensitive text-sm">{totals.join(' · ')}</span>}
      </div>
      <p className="px-5 text-xs text-[var(--fg-2)]">{active === 'funding'
        ? (en ? 'Cash records around rebate dates. Binance reports the wallet movement. A copy portfolio is unconfirmed.'
          : '按返佣发生时段列出账户收支。类型和金额来自币安，跟单组合归属待核实。')
        : (en ? 'Credited receipts without a matched execution in this or a linked account.'
          : '以下返佣已到账，目前未匹配到本账户或关联账户的具体成交。')}</p>
      <div className="overflow-x-auto">
        <table className="otl-table" aria-label={`${name} · ${titles[active]}`}>
          <thead><tr>
            <th>{en ? 'Time' : '时间'} (UTC+8)</th><th>{en ? 'Source type' : '原始类型'}</th>
            {active === 'receipts' && <th>{en ? 'Symbol' : '交易对'}</th>}
            <th className="text-right">{en ? 'Wallet change' : '原币收支'}</th>
            <th>{en ? 'Record ID' : '流水或订单号'}</th>
            {active === 'receipts' && <th>{en ? 'Trade ID on receipt' : '回执成交编号'}</th>}
          </tr></thead>
          <tbody>{rows.slice(page * pageSize, (page + 1) * pageSize).map((row, i) => (
            <tr key={`${row.source_type}-${row.source_id}-${row.time_ms}-${i}`}>
              <td className="whitespace-nowrap">{beijingDateTime(row.time_ms)}</td>
              <td className="whitespace-nowrap">{sourceLabels[row.source_type]?.[en ? 1 : 0] ?? row.source_type}
                <div className="text-xs text-[var(--fg-3)]">{row.source_type}</div></td>
              {active === 'receipts' && <td>{row.symbol || '—'}</td>}
              <td className="text-right sensitive whitespace-nowrap">{/^[+-]/.test(row.amount) ? '' : '+'}{row.amount} {row.currency}</td>
              <td className="sensitive whitespace-nowrap">{row.source_id || '—'}</td>
              {active === 'receipts' && <td className="sensitive whitespace-nowrap">{row.trade_id || '—'}</td>}
            </tr>
          ))}</tbody>
        </table>
      </div>
      {lastPage > 0 && <div className="flex items-center justify-end gap-3 px-5">
        <button type="button" className="otl-btn" disabled={!page} onClick={() => setPageIndex(page - 1)}>{en ? 'Previous' : '上一页'}</button>
        <span>{page + 1} / {lastPage + 1}</span>
        <button type="button" className="otl-btn" disabled={page === lastPage} onClick={() => setPageIndex(page + 1)}>{en ? 'Next' : '下一页'}</button>
      </div>}
    </section>
  )
}
