import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import type { DashboardData, SpotHolding, SpotWalletBalance } from '../lib/types'
import { InstrumentMark, StockMark } from './InstrumentMark'
import { VenueBadge } from './VenueBadge'

export function formatWalletType(wallet: string, isEn: boolean): string {
  switch (wallet.toUpperCase()) {
    case 'UTA':
    case 'UNIFIED': return isEn ? 'Unified Account' : '统一账户'
    case 'SPOT': return isEn ? 'Spot Account' : '现货账户'
    case 'FUNDING': return isEn ? 'Funding Account' : '资金账户'
    case 'VAULT': return isEn ? 'Vault' : '金库'
    case 'LENDING': return isEn ? 'Lending' : '借贷账户'
    case 'STAKING': return isEn ? 'Staking' : '质押账户'
    case 'BORROW': return isEn ? 'Net debt' : '净负债'
    case 'DUAL_INVESTMENT': return isEn ? 'Dual Investment' : '双币投资'
    case 'EARN_VALUE': return isEn ? 'Other Earn · valuation only' : '其他理财 · 仅估值'
    case 'EARN':
    case 'SAVINGS':
    case 'FINANCE': return isEn ? 'Earn / Savings' : '理财账户'
    case 'MULTIPLE': return isEn ? 'Multiple wallets' : '多个账户'
    default: return wallet || '—'
  }
}

export function SpotWalletTable({ stocks, balances, spotTotal, selected }: {
  stocks: DashboardData['extensions']['stocks']['holdings']
  balances: SpotWalletBalance[]
  spotTotal: number
  selected: SpotHolding | null
}) {
  const cur = useCurrency()
  const { locale, t } = useI18n()
  const en = locale === 'en'
  const number = (qty: number) => qty.toLocaleString(en ? 'en-US' : 'zh-CN', { maximumSignificantDigits: 14 })
  const tokenByAsset = new Map(stocks.filter(h => h.underlying).map(h => [
    JSON.stringify([h.venue_id, h.symbol, h.spot_token_index]), h,
  ]))
  const walletMark = (balance: SpotWalletBalance) => {
    const { venue_id, asset, spot_token_index } = balance
    const token = tokenByAsset.get(JSON.stringify([venue_id, asset, spot_token_index]))
    return token ? <StockMark holding={token} /> : <InstrumentMark instrument={`${asset}_USDT`} exchange={venue_id.toUpperCase()} />
  }
  return (
    <section className="border-t border-[var(--border)] pt-3">
      <div className="pb-2.5 flex items-center justify-between gap-2 text-[12px]">
        <span className="text-[var(--fg-2)]">
          {en ? 'Portfolio allocation · Spot, Earn & Dust' : '账本归入现货、理财与尾仓的净值'}
        </span>
        <strong className="text-[13px] text-[var(--fg)] sensitive">{cur.money(spotTotal)}</strong>
      </div>
      {balances.length > 0 ? (
        <div className="overflow-auto max-h-72 border-t border-[var(--border)]">
          <table className="otl-table">
            <caption className="text-left px-5 pt-2.5 pb-1 text-[12px] text-[var(--fg-3)]">
              {en ? 'Synced wallet balances' : '交易所钱包余额'}
            </caption>
            <thead>
              <tr>
                <th>{en ? 'Asset' : '币种'}</th>
                <th>{t('th_venue')}</th>
                <th>{en ? 'Wallet' : '所在账户'}</th>
                <th className="text-right">{en ? 'Quantity' : '数量'}</th>
                <th className="text-right">{en ? 'Est. value' : '估值'}</th>
              </tr>
            </thead>
            <tbody>
              {balances.map(b => (
                <tr
                  key={`${b.venue_id}-${b.wallet_type}-${b.asset}-${b.spot_token_index ?? ''}`}
                  className={b.venue_id === selected?.venue_id && b.asset === selected.asset && b.spot_token_index === selected.spot_token_index ? 'selected' : undefined}
                >
                  <td>
                    <span className="inline-flex items-center gap-2 font-semibold">
                      {b.wallet_type === 'EARN_VALUE' ? '—' : <>{walletMark(b)}<span>{b.asset}</span></>}
                    </span>
                  </td>
                  <td>
                    <VenueBadge
                      venueId={b.venue_id}
                      name={en ? b.venue_name : b.venue_name_zh || b.venue_name}
                    />
                  </td>
                  <td className="text-[var(--fg-2)]">
                    {formatWalletType(b.wallet_type, en)}
                    {(b.supplied ?? 0) > 0 && <div className="sensitive text-xs">{en ? 'Supplied' : '出借'} {number(b.supplied!)}</div>}
                    {(b.borrowed ?? 0) > 0 && <div className="sensitive text-xs">{en ? 'Borrowed' : '借入'} {number(b.borrowed!)}</div>}
                  </td>
                  <td className="text-right sensitive">{b.wallet_type === 'EARN_VALUE' ? '—' : number(b.qty)}</td>
                  <td className="text-right font-medium sensitive">{b.market_value_usd == null ? '—' : cur.money(b.market_value_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="py-4 text-[12px] text-[var(--fg-3)]">
          {en ? 'This snapshot contains no itemized wallet balances.' : '当前快照没有逐币钱包余额。'}
        </p>
      )}
      {balances.some(b => b.wallet_type === 'UNIFIED' || b.wallet_type === 'UTA') && (
        <p className="pt-2.5 m-0 text-[12px] text-[var(--fg-3)]">
          {en ? 'Unified wallet balances can also back futures margin.' : '统一账户余额可能同时用于合约保证金。'}
        </p>
      )}
    </section>
  )
}
