import { ChevronDown } from 'lucide-react'
import { useI18n } from '../i18n'
import type { ClosedTrade, RebateAttribution } from '../lib/types'
import { formatRebatePct, hasPendingRebate, rebateAmountLabel, roiPillTone, settledTradeRebate, tradeNetFeeBps, tradePendingRebate } from '../lib/tradeRebate'
import { formatExecutionFee } from '../lib/executionFee'
import { useCurrency } from '../lib/currency'
import { beijingDateTime, fmtSignedPct, rebateRecipientLabel } from '../lib/format'

const basisLabels = {
  receipt: 'rebate_source_receipt',
  matched: 'rebate_source_matched',
  order_matched: 'rebate_source_order_matched',
  position_window: 'rebate_source_position_window',
  unknown: 'rebate_source_unknown',
} as const

// Receipt amounts are fixed-point decimal strings in their original currency.
function sumReceiptAmounts(rows: RebateAttribution[]) {
  if (rows.length === 1) return rows[0].amount
  const amounts = rows.map(row => row.amount.split('.'))
  if (!rows.every(row => /^\d+(\.\d+)?$/.test(row.amount))) return '—'
  const scale = amounts.reduce((max, [, fraction]) => Math.max(max, fraction?.length ?? 0), 0)
  const total = amounts.reduce((sum, [whole, fraction = '']) => sum + BigInt(whole + fraction.padEnd(scale, '0')), 0n)
  const digits = total.toString().padStart(scale + 1, '0')
  if (!scale) return digits
  const fraction = digits.slice(-scale).replace(/0+$/, '')
  return digits.slice(0, -scale) + (fraction ? '.' + fraction : '')
}

function groupReceipts(records: RebateAttribution[]) {
  const groups = new Map<string, RebateAttribution[]>()
  for (const row of records) {
    const key = JSON.stringify([row.recipient_account_id || row.recipient_label || row.recipient_label_en,
      row.currency, row.valuation, row.fill_fee, row.source_basis === 'unknown'])
    const group = groups.get(key)
    if (group) group.push(row)
    else groups.set(key, [row])
  }
  return groups
}

function ReceiptGroup({ rows }: { rows: RebateAttribution[] }) {
  const { locale, t } = useI18n()
  const first = rows[0]
  const account = rebateRecipientLabel(first, locale)
  const bases = [...new Set(rows.map(row => row.source_basis))]
  const amountLabel = first.source_basis === 'unknown' ? 'rebate_trade_amount'
    : first.valuation === 'usd_equivalent' ? 'rebate_credit_usd_equivalent' : 'rebate_applied_credit'
  const expandable = rows.length > 1 || Boolean(first.time_ms || first.leg || first.order_id)
  return (
    <li className="min-w-0">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
        <span className="min-w-0 [overflow-wrap:anywhere]">
          {account ? <>{t('rebate_recipient')} · <strong className="sensitive">{account}</strong></> : t('rebate_recipient_unknown')}
        </span>
        <span className="min-w-0 [overflow-wrap:anywhere]">
          <span className="mr-1 text-[var(--fg-3)]">{t(amountLabel)}</span>
          <strong className="sensitive tabular-nums">{sumReceiptAmounts(rows)} {first.currency}</strong>
        </span>
      </div>
      {bases.map(basis => <p key={basis} className="m-0 text-[var(--fg-3)]">
        <span className="font-medium text-[var(--fg-2)]">
          {first.fill_fee || first.valuation === 'usd_equivalent' ? (locale === 'en' ? 'Execution fee credit' : '成交手续费返还')
            : basis === 'receipt' ? (locale === 'en' ? 'Exact match' : '精确匹配')
            : basis === 'unknown' ? (locale === 'en' ? 'Needs review' : '待核实')
            : (locale === 'en' ? 'Inferred match' : '关联匹配')}
        </span> · <span>{t(basisLabels[basis])}</span>
      </p>)}
      {expandable && (
        <details className="otl-position-fills">
          <summary>{locale === 'en'
            ? `${rows.length} ${rows.length === 1 ? 'entry' : 'entries'}`
            : `${rows.length} 条明细`}<ChevronDown size={12} aria-hidden="true" /></summary>
          <ol className="otl-position-fill-list m-0 list-none divide-y divide-[var(--border)]">
            {rows.map((row, i) => (
              <li key={i} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 py-1">
                <span className="min-w-0 text-[var(--fg-3)] [overflow-wrap:anywhere]">
                  {row.leg ? t(row.leg === 'entry' ? 'rebate_entry' : 'rebate_exit') : `#${i + 1}`}
                  {row.time_ms != null && row.time_ms > 0 && <> · {t('rebate_credit_time')} <time>{beijingDateTime(row.time_ms)} (UTC+8)</time></>}
                  {row.match_method === 'split_order' && (locale === 'en'
                    ? ' · Same order and payout batch, corroborated by an earlier fee rate'
                    : ' · 同订单分笔成交，同批到账且有历史费率佐证')}
                  {row.order_id && <> · {t('rebate_order')} <span className="sensitive">{row.order_id}</span></>}
                  {bases.length > 1 && <> · {t(row.source_basis === 'order_matched' ? 'rebate_order_match'
                    : row.source_basis === 'matched' ? 'rebate_time_match'
                    : row.source_basis === 'position_window' ? 'rebate_window_match' : 'rebate_exchange_link')}</>}
                </span>
                <span className="sensitive min-w-0 tabular-nums [overflow-wrap:anywhere]">{row.amount} {row.currency}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </li>
  )
}

export function TradeRebateDetails({ trade }: { trade: ClosedTrade }) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const basis = trade.rebate_basis
  const records = (trade.rebate_attributions ?? []).filter(row => !basis || row.source_basis !== 'unknown')
  const pending = hasPendingRebate(trade)
  const allocated = trade.account_allocated_rebate_usd ?? (basis === 'account_allocation' ? settledTradeRebate(trade) : null)
  const account = (locale === 'zh-CN' && trade.venue_name_zh) || trade.venue_name
  const title = basis ? rebateAmountLabel(basis, false) : 'rebate_details'
  if (!records.length && !pending && !trade.total_rebate_usd) {
    return <p className="my-2 text-[12px] text-[var(--fg-3)]">{t('rebate_no_record')}</p>
  }
  return (
    <section aria-label={t(title)} className="border-b border-[var(--border)] py-3 space-y-1.5 text-[12px]">
      <h3 className="m-0 font-semibold text-[var(--fg-2)]">{t(title)}</h3>
      {trade.rebate_review === 'leg_gap' && (
        <p className="m-0 text-[var(--fg-2)]">{locale === 'en'
          ? 'Needs review · Entry and exit rates differ sharply. No missing payment was assumed.'
          : '待核实 · 进出场返佣比例相差较大，未按比例补算。'}</p>
      )}
      {basis === 'fee_offset' && <p className="m-0 text-[var(--fg-2)]">{t('fee_offset_hint')}</p>}
      {(basis === 'account_allocation' || (allocated ?? 0) > 0) && <p className="m-0 text-[var(--fg-2)]">
        <strong className="sensitive">{account}</strong>{t('rebate_allocation_hint')}
        {allocated != null && allocated > 0 && (
          <span className="ml-1 sensitive tabular-nums">{formatExecutionFee(cur, allocated, 4, true)}</span>
        )}
      </p>}
      {records.length ? (
        <ul className="m-0 p-0 list-none space-y-2">
          {[...groupReceipts(records)].map(([key, rows]) => <ReceiptGroup key={key} rows={rows} />)}
        </ul>
      ) : !basis && (
        <div>
          <div>{trade.rebate_review === 'unverified' && (locale === 'en' ? 'Needs review · ' : '待核实 · ')}{t('rebate_recipient_unknown')}</div>
          {!pending && <p className="m-0 text-[var(--fg-3)]">{t('rebate_source_unknown')}</p>}
        </div>
      )}
      {pending && (
        <p className="m-0 text-[var(--fg-2)]">
          {t('rebate_estimate_hint')}
          {(trade.pending_rebate_usd ?? 0) > 0 && (
            <span className="ml-1 sensitive tabular-nums">{formatExecutionFee(cur, trade.pending_rebate_usd!, 4, true)}</span>
          )}
        </p>
      )}
    </section>
  )
}


export function SettlementRebateRows({ trade, decimals }: { trade: ClosedTrade; decimals: number }) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const settled = settledTradeRebate(trade)
  const pending = hasPendingRebate(trade)
  const pendingAmt = tradePendingRebate(trade)
  const hasSettled = settled != null && settled > 0
  const hasAnyRebate = hasSettled || pendingAmt > 0
  const feeKnown = trade.total_fee_known !== false
  const netFeeBps = tradeNetFeeBps(trade)
  const settledPct = hasSettled && feeKnown && trade.total_fee_usd > 0 ? (settled / trade.total_fee_usd) * 100 : null
  const pendingPct = pendingAmt > 0 && feeKnown && trade.total_fee_usd > 0 ? (pendingAmt / trade.total_fee_usd) * 100 : null
  return <>
    {hasSettled && <div className="flex justify-between gap-2">
      <span className="text-[var(--fg-2)]">
        {t(rebateAmountLabel(trade.rebate_basis, false, true))}
        {settledPct != null && <span className="text-[var(--fg-3)] ml-1">({formatRebatePct(settledPct)})</span>}
      </span>
      <span className="txt-pos sensitive">{formatExecutionFee(cur, settled, decimals, trade.rebate_basis === 'account_allocation')}</span>
    </div>}
    {pending && pendingAmt > 0 && <div data-testid="settlement-pending-rebate-row" className="flex justify-between gap-2">
      <span className="text-[var(--fg-2)]">
        {locale === 'en' ? 'Pending est. rebate' : '待结算预估返佣'}
        {pendingPct != null && <span className="text-[var(--fg-3)] ml-1">({formatRebatePct(pendingPct)})</span>}
      </span>
      <span className="txt-pos sensitive">{formatExecutionFee(cur, pendingAmt, decimals, true)}</span>
    </div>}
    {feeKnown && trade.total_fee_usd > 0 && hasAnyRebate && <div
      data-testid="settlement-net-fee-row"
      className="flex items-center justify-between gap-2 py-1.5 px-2 rounded-[5px] bg-[var(--surface-2)]/70 border border-[var(--border)]"
    >
      <span className="font-medium text-[var(--fg)]">
        {pending
          ? (locale === 'en' ? 'Est. net fee after rebate' : '返佣后预计实际手续费')
          : (locale === 'en' ? 'Actual net fee after rebate' : '返佣后实际手续费花费')}
      </span>
      <span className="font-semibold text-[var(--fg)] sensitive">
        {formatExecutionFee(cur, -trade.net_fee_usd, decimals, pending || trade.rebate_basis === 'account_allocation')}
        {netFeeBps != null && (
          <span className="font-normal text-[11.5px] text-[var(--fg-3)] ml-1">
            ({locale === 'en' ? `${netFeeBps.toFixed(2)} bps avg` : `双边均 ${netFeeBps.toFixed(2)} bps`})
          </span>
        )}
      </span>
    </div>}
    {pending && <div className="flex items-center justify-between gap-2">
      <span className="text-[var(--fg-2)]">{t('detail_net_pending')}</span>
      <span className="inline-flex items-center gap-1.5">
        <span className="sensitive">{trade.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedMoney(trade.net_pnl_usd)}</span>
        {trade.net_pnl_known !== false && trade.net_roi_pct != null && (
          <span className={`otl-roi-pill sensitive ${roiPillTone(trade.net_roi_pct)}`}>
            {fmtSignedPct(trade.net_roi_pct)}
          </span>
        )}
      </span>
    </div>}
  </>
}
