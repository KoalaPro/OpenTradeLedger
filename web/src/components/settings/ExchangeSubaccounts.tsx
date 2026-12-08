import { useState } from 'react'
import { ChevronDown, UsersRound } from 'lucide-react'
import { useI18n } from '../../i18n'
import { beijingDateTime } from '../../lib/format'
import type { ExchangeSubaccountStatus, ExchangeSubaccountView } from '../../lib/types'
import { FloatingModal } from '../FloatingModal'
import { formatWalletType } from '../SpotWalletTable'

const statusLabels = {
  discovery: {
    partial: ['子账户列表不完整', 'Subaccount list is incomplete'],
    stale: ['当前显示上次同步的子账户列表', 'Showing the last synced subaccount list'],
    unavailable: ['子账户列表暂不可用', 'Subaccount list unavailable'],
  },
  balances: {
    partial: ['仅取得部分钱包余额', 'Only some wallet balances are available'],
    stale: ['当前显示上次取得的余额', 'Showing previously synced balances'],
    unavailable: ['余额数据暂不可用', 'Balances unavailable'],
  },
  transfers: {
    partial: ['仅取得部分划转记录', 'Only some transfer records are available'],
    stale: ['当前显示上次取得的划转记录', 'Showing previously synced transfers'],
    unavailable: ['划转记录暂不可用', 'Transfer records unavailable'],
  },
} as const

function StatusNote({ field, status, isZh }: {
  field: keyof typeof statusLabels
  status?: ExchangeSubaccountStatus
  isZh: boolean
}) {
  if (!status || status === 'ok' || status === 'not_applicable') return null
  return <p className="m-0 text-[12px] text-[var(--warn)]">{statusLabels[field][status][isZh ? 0 : 1]}</p>
}

function walletName(type: string, isZh: boolean) {
  switch (type.toLowerCase()) {
    case 'spot, default perpetual market, vault equities': return isZh ? '现货、默认永续市场和金库' : type
    case 'all wallets (usdt equivalent); funding wallet asset quantities': return isZh ? '全钱包折算总额和资金账户逐币余额' : type
    case 'spot, margin, otc and point accounts': return isZh ? '现货、杠杆、场外和点卡账户' : type
    case 'usd total': return isZh ? '账户美元总额' : type
    case 'trading': case 'trade': return isZh ? '交易账户' : 'Trading account'
    case 'usd_m': case 'usdt-futures': return isZh ? 'U 本位合约' : 'USD-margined futures'
    case 'coin_m': case 'coin_futures': case 'coin-futures': return isZh ? '币本位合约' : 'Coin-margined futures'
    case 'coin_swap': return isZh ? '币本位永续' : 'Coin-margined swaps'
    case 'linear_cross': return isZh ? 'U 本位全仓合约' : 'Linear cross margin'
    case 'linear_isolated': return isZh ? 'U 本位逐仓合约' : 'Linear isolated margin'
    case 'perp': return isZh ? '永续合约' : 'Perpetuals'
    case 'vault': return isZh ? '金库' : 'Vault'
    case 'futures': return isZh ? '合约账户' : 'Futures account'
    case 'margin': return isZh ? '逐仓杠杆账户' : 'Isolated margin account'
    case 'cross_margin': return isZh ? '全仓杠杆账户' : 'Cross margin account'
    default: return formatWalletType(type, !isZh)
  }
}

export function ExchangeSubaccounts({ view, child, accountLabel, platform }: { view?: ExchangeSubaccountView; child?: ExchangeSubaccountView['accounts'][number]; accountLabel: string; platform: string }) {
  const { locale } = useI18n()
  const isZh = locale === 'zh-CN'
  const [open, setOpen] = useState(false)
  if (!view) return null
  const title = isZh ? '子账户与划转' : 'Subaccounts and transfers'
  const visibleChildren = child ? [child] : view.accounts
  const count = view.accounts.filter(row => row.discovered !== false).length
  const discoveryStatus = view.discovery_status ?? view.status
  return (
    <>
      <button type="button" onClick={() => setOpen(true)} aria-haspopup="dialog"
        className="otl-btn inline-flex items-center gap-1.5">
        <UsersRound size={13} aria-hidden="true" />
        {child ? (isZh ? '查看详情' : 'View details') : title}{!child && (discoveryStatus === 'ok' || count > 0) && ` (${count})`}
      </button>
      <FloatingModal open={open} onClose={() => setOpen(false)} title={title}
        subtitle={<span className="sensitive">{accountLabel}</span>}>
        <div className="space-y-3 px-4 py-4 sm:px-6">
          <div className="text-[12px] text-[var(--fg-3)]">
            {isZh ? `数据来自 ${platform} 主账户` : `Data from this ${platform} main account`}
            {view.updated_at_ms != null && <> · {isZh ? '最近同步' : 'Last sync'} {beijingDateTime(view.updated_at_ms)} (UTC+8)</>}
            {view.transfers_from_ms != null && <div>
              {isZh ? '划转查询起点' : 'Transfer history starts'} {beijingDateTime(view.transfers_from_ms)} (UTC+8)
            </div>}
          </div>
          <StatusNote field="discovery" status={discoveryStatus} isZh={isZh} />
          {!!view.unattributed_transfer_count && <p className="m-0 text-[12px] text-[var(--warn)]">
            {isZh ? `有 ${view.unattributed_transfer_count} 笔内部划转缺少对方账号，无法归到具体子账户。`
              : `${view.unattributed_transfer_count} internal transfers have no identifiable counterparty.`}
          </p>}
          {view.accounts.length === 0 && (
            <>
              {discoveryStatus === 'ok' && <p>{isZh ? '未发现子账户' : 'No subaccounts found'}</p>}
              <StatusNote field="transfers" status={view.transfers_status} isZh={isZh} />
            </>
          )}
          {visibleChildren.map((child, index) => (
            <details key={child.tree_key ?? `${child.masked_uid}-${index}`} open={view.accounts.length === 1 || index === 0}
              className="group overflow-hidden rounded-lg border border-[var(--border)]">
              <summary className="flex cursor-pointer list-none items-center gap-2 bg-[var(--surface-2)] px-3 py-2.5 [&::-webkit-details-marker]:hidden">
                <span className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 gap-y-1">
                  <strong className="sensitive break-all text-[13px]">{child.name || (isZh ? '子账户' : 'Subaccount')}</strong>
                  {child.masked_uid && <span className="sensitive font-mono text-[11px] text-[var(--fg-3)]">UID {child.masked_uid}</span>}
                  <span className="text-[12px] text-[var(--fg-2)]">{child.discovered === false
                    ? (isZh ? '仅历史划转' : 'Historical transfers only')
                    : child.connected ? (isZh ? '已单独接入' : 'Connected separately') : (isZh ? '由主账户读取' : 'Via main account')}</span>
                </span>
                <ChevronDown size={15} aria-hidden="true" className="shrink-0 group-open:rotate-180" />
              </summary>
              <div className="space-y-4 p-3 text-[12px]">
                {child.discovered !== false && <section className="space-y-1.5">
                  <h3 className="m-0 text-[13px] font-semibold">{isZh ? '钱包余额' : 'Wallet balances'}</h3>
                  {child.balance_scope?.length ? <p className="m-0 text-[var(--fg-3)]">
                    {isZh ? '已读取的钱包范围' : 'Wallet coverage'} · {Array.isArray(child.balance_scope)
                      ? child.balance_scope.map(v => walletName(v, isZh)).join(isZh ? '、' : ', ')
                      : walletName(child.balance_scope, isZh)}
                  </p> : null}
                  <StatusNote field="balances" status={child.balances_status} isZh={isZh} />
                  {child.balance_asof_ms != null && <p className="m-0 text-[var(--fg-3)]">
                    {isZh ? '余额快照' : 'Balance snapshot'} {beijingDateTime(child.balance_asof_ms)} (UTC+8)
                  </p>}
                  {child.equity_usd != null && <div className="flex flex-wrap justify-between gap-x-2">
                    <span>{isZh ? '已取得余额估值' : 'Value of reported balances'}</span>
                    <strong className="sensitive break-all">{child.equity_usd} USD</strong>
                  </div>}
                  <dl className="m-0 divide-y divide-[var(--border)]">
                    {child.balances.map((row, i) => (
                      <div key={`${row.account_type}-${row.currency}-${i}`} className="flex flex-wrap justify-between gap-x-3 py-1">
                        <dt className="text-[var(--fg-2)]">{walletName(row.account_type, isZh)}</dt>
                        <dd className="sensitive m-0 break-all font-mono">{row.amount} {row.currency}</dd>
                      </div>
                    ))}
                  </dl>
                  {child.balances.length === 0 && child.balances_status === 'ok' && (
                    <p className="m-0 text-[var(--fg-3)]">{isZh ? '没有逐币余额记录' : 'No itemized balances reported'}</p>
                  )}
                </section>}
                <section className="space-y-1.5">
                  <h3 className="m-0 text-[13px] font-semibold">{isZh ? '划转记录' : 'Transfer records'} <small className="font-normal text-[var(--fg-3)]">(UTC+8)</small></h3>
                  <StatusNote field="transfers" status={child.transfers_status} isZh={isZh} />
                  <ul className="m-0 list-none divide-y divide-[var(--border)] p-0">
                    {child.transfers.map(row => (
                      <li key={row.record_id} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 py-1.5">
                        <div className="flex flex-wrap items-baseline gap-x-2">
                          <time className="text-[var(--fg-3)]">{beijingDateTime(row.time_ms)}</time>
                          <span>{row.direction === 'to'
                            ? (isZh ? '主账户 → 子账户' : 'Main → subaccount')
                            : (isZh ? '子账户 → 主账户' : 'Subaccount → main')}</span>
                        </div>
                        <span className="sensitive break-all font-mono">{row.amount} {row.currency}</span>
                      </li>
                    ))}
                  </ul>
                  {!child.transfers.length && child.transfers_status === 'ok' && (
                    <p className="m-0 text-[var(--fg-3)]">{isZh ? '已同步区间内没有划转记录' : 'No transfers in the synced period'}</p>
                  )}
                </section>
              </div>
            </details>
          ))}
        </div>
      </FloatingModal>
    </>
  )
}
