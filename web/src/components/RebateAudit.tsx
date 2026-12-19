import { ChevronDown } from 'lucide-react'
import { useI18n } from '../i18n'
import type { DashboardData } from '../lib/types'

export function RebateAudit({ data }: { data: DashboardData }) {
  const { locale } = useI18n()
  const zh = locale !== 'en'
  const rows = data.rebate_audit
  if (!rows?.length) return null
  const headings = zh
    ? ['收款账户', '币种', '实际到账', '已关联平仓', '其他已关联', '非合约', '已分摊', '未归属']
    : ['Recipient', 'Unit', 'Received', 'Closed trades', 'Other linked fills', 'Other products', 'Allocated', 'Unassigned']
  const review = rows.some(row => row.review_count || row.incomplete || row.amounts.some(a => a.review))
  return (
    <details className="group border-b border-[var(--border)] px-5 py-4">
      <summary className="flex cursor-pointer list-none items-center gap-2 text-sm font-medium">
        {zh ? '返佣核对' : 'Rebate reconciliation'}
        <span className="text-xs font-normal text-[var(--fg-3)]">{zh ? '全部历史 · 按收款账户' : 'All history · By recipient'}</span>
        {review && <span className="text-xs">{zh ? '待核实' : 'Needs review'}</span>}
        <ChevronDown size={16} className="ml-auto group-open:rotate-180" aria-hidden="true" />
      </summary>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full whitespace-nowrap text-right text-xs tabular-nums">
          <thead><tr>{headings.map(h => <th key={h} className="px-2 py-2 font-medium text-[var(--fg-3)] first:text-left">{h}</th>)}</tr></thead>
          <tbody>
            {rows.map(row => {
              const exchange = data.exchanges.find(e => e.venue_id === row.venue_id)
              const name = (zh && exchange?.display_name_zh) || exchange?.display_name || '—'
              const status = row.incomplete || row.review_count > 0
              const account = <th scope="row" className="sensitive px-2 py-2 text-left font-medium">
                {name}{status && <div className="text-xs">{zh ? '待核实' : 'Needs review'} {row.review_count || ''}</div>}
              </th>
              if (!row.amounts.length) return <tr key={row.venue_id} className="border-t border-[var(--border)]">
                {account}<td colSpan={7} className="px-2 py-2 text-left text-[var(--fg-3)]">
                  {zh ? '暂无独立返佣到账记录' : 'No separate wallet rebate on record'}
                </td>
              </tr>
              return row.amounts.map(amount => (
                <tr key={row.venue_id + ':' + amount.currency} className="border-t border-[var(--border)]">
                  {account}
                  <td className="px-2 py-2">{amount.currency}</td>
                  {[amount.received, amount.linked, amount.outside_closed, amount.other_products, amount.allocated, amount.unassigned].map((value, i) =>
                    <td key={headings[i + 2]} className="sensitive px-2 py-2">{value}
                      {i === 5 && amount.review && <div>{amount.excess !== '0'
                        ? (zh ? '超额 ' : 'Excess ') + amount.excess : zh ? '待核实' : 'Needs review'}</div>}
                    </td>)}
                </tr>
              ))
            })}
          </tbody>
        </table>
      </div>
      <p className="mb-0 mt-2 text-xs leading-relaxed text-[var(--fg-3)]">{zh
        ? '按已同步的全部历史核对，不受日期和交易对筛选影响。到账金额已包含关联成交、非合约返佣、分摊和未归属部分。其他已关联包括尚未平仓的成交。未归属金额不补算到平仓。预估、负手续费和点卡抵扣单独处理。USD 为美元或折算值。'
        : 'Uses all synced dates and pairs. Receipts include linked fills, other products, allocations and unassigned cash. Unassigned cash is kept off closed trades. Estimates, negative fees and fee offsets are separate. USD includes converted values.'}</p>
    </details>
  )
}
