import { Fragment } from 'react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import type { DashboardData } from '../lib/types'

type Activity = DashboardData['extensions']['stocks']['cash_ledger'][number]

export function StockActivityTime({ tx }: { tx: Activity }) {
  const { locale } = useI18n()
  return <>{tx.time_str}{tx.time_basis === 'order_done' && (
    <small className="block">{locale === 'en' ? 'Order completion time' : '订单完成时间'}</small>
  )}</>
}

export function StockActivityChange({ tx }: { tx: Activity }) {
  const { locale } = useI18n()
  const { convertText } = useCurrency()
  const settlement = tx.settlement_detail || (tx.settlement_currency !== tx.quote_currency && tx.settlement_currency)
  return <>
    {convertText(tx.change).split(' / ').map((leg, index) => (
      <Fragment key={index}>
        {index > 0 && ' / '}<span className="inline-block max-w-full">{leg}</span>
      </Fragment>
    ))}
    {settlement && <div className="text-xs font-normal text-[var(--fg-2)]">
      {locale === 'en' ? 'Settlement' : '结算'} {settlement}
    </div>}
    {tx.fee_detail && <div className="text-xs font-normal text-[var(--fg-2)]">
      {locale === 'en' ? 'Fee' : '手续费'} {tx.fee_detail}
    </div>}
  </>
}
