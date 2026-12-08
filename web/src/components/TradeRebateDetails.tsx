import { useI18n } from '../i18n'
import type { ClosedTrade } from '../lib/types'
import { formatExecutionFee } from '../lib/executionFee'
import { useCurrency } from '../lib/currency'
import { rebateRecipientLabel } from '../lib/format'

export function TradeRebateDetails({ trade }: { trade: ClosedTrade }) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const records = trade.rebate_attributions ?? []
  const pending = trade.rebate_status === 'PENDING' || (trade.pending_rebate_usd ?? 0) > 0
  if (!records.length && !pending && !trade.total_rebate_usd) {
    return <p className="my-2 text-[12px] text-[var(--fg-3)]">{t('rebate_no_record')}</p>
  }
  return (
    <section aria-label={t('rebate_details')} className="border-b border-[var(--border)] py-3 space-y-1.5 text-[12px]">
      <h3 className="m-0 font-semibold text-[var(--fg-2)]">{t('rebate_details')}</h3>
      {records.length > 0 ? (
        <ul className="m-0 p-0 list-none space-y-2">
          {records.map((row, i) => {
            const account = rebateRecipientLabel(row, locale)
            const basis = row.source_basis === 'receipt' ? 'rebate_source_receipt'
              : row.source_basis === 'matched' ? 'rebate_source_matched' : 'rebate_source_unknown'
            const amountLabel = row.valuation === 'usd_equivalent' ? 'rebate_credit_usd_equivalent'
              : account && row.source_basis !== 'unknown' ? 'rebate_credit_amount' : 'rebate_trade_amount'
            return (
              <li key={i}>
                <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                  <div className="min-w-0 break-words">
                    {account ? <>{t('rebate_recipient')} · <strong className="sensitive">{account}</strong></> : t('rebate_recipient_unknown')}
                  </div>
                  <div className="min-w-0">
                    <span className="mr-1 text-[var(--fg-3)]">
                      {t(amountLabel)}
                    </span>
                    <span className="sensitive tabular-nums break-all">{row.amount} {row.currency}</span>
                  </div>
                </div>
                <p className="m-0 text-[var(--fg-3)]">{t(basis)}</p>
              </li>
            )
          })}
        </ul>
      ) : (
        <div>
          <div>{t('rebate_recipient_unknown')}</div>
          {!pending && <p className="m-0 text-[var(--fg-3)]">{t('rebate_source_unknown')}</p>}
        </div>
      )}
      {pending && (
        <p className="m-0 text-[var(--fg-2)]">
          {t('rebate_estimate_hint')}
          {(trade.pending_rebate_usd ?? 0) > 0 && (
            <span className="ml-1 sensitive tabular-nums">{formatExecutionFee(cur, trade.pending_rebate_usd!)}</span>
          )}
        </p>
      )}
    </section>
  )
}
