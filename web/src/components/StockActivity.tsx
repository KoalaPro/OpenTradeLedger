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

export function StockActivityChange({ tx, showPrice = true }: { tx: Activity; showPrice?: boolean }) {
  const { locale } = useI18n()
  const { convertText, signedMoney } = useCurrency()
  const en = locale === 'en'
  const settlement = tx.settlement_detail || (tx.settlement_currency !== tx.quote_currency && tx.settlement_currency)
  const zeroFee = Boolean(tx.fee_detail && /^0(?:\.0+)?\s+/.test(tx.fee_detail.trim()))
  const rebateUsd = tx.rebate_usd ?? 0
  return <>
    {convertText(tx.change).split(' / ').map((leg, index) => (
      <Fragment key={index}>
        {index > 0 && ' / '}<span className="inline-block max-w-full">{leg}</span>
      </Fragment>
    ))}
    {showPrice && tx.price_detail && <div className="text-xs font-normal text-[var(--fg-2)]">
      {en ? 'Price' : '成交价'} {convertText(tx.price_detail)}
    </div>}
    {settlement && <div className="text-xs font-normal text-[var(--fg-2)]">
      {en ? 'Settlement' : '结算'} {settlement}
    </div>}
    {tx.fee_detail && <div className="text-xs font-normal text-[var(--fg-2)]">
      {en ? 'Fee' : '手续费'} {tx.fee_detail}
      {zeroFee && <> · {en ? 'Zero-fee' : '0 费率免佣'}</>}
    </div>}
    {tx.rebate_status === 'SETTLED' && rebateUsd > 0 && <div className="text-xs font-normal txt-pos">
      {en ? 'Rebate' : '返佣'} {signedMoney(rebateUsd, 6)}
      {tx.rebate_pct != null && <> ({tx.rebate_pct.toFixed(1)}%)</>}
    </div>}
    {tx.rebate_status === 'PENDING' && <div className="text-xs font-normal text-[var(--fg-3)]">
      {en ? 'Rebate pending' : '返佣待结算'}
    </div>}
  </>
}
