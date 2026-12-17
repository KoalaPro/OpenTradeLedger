import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { useCurrency } from '../lib/currency'
import { beijingDateTime, pnlTone } from '../lib/format'
import type { CopyWatcherTargetItem } from '../lib/types'

function beijingTime(ms: number) {
  return beijingDateTime(ms).slice(5)
}

const quantity = new Intl.NumberFormat('en-US', { maximumFractionDigits: 12 })
const formatNumber = (n: number | null) => (n == null ? '—' : quantity.format(n))

export function WatcherClosedPositions({ item, isZh }: { item: CopyWatcherTargetItem; isZh: boolean }) {
  const [showAll, setShowAll] = useState(false)
  const currency = useCurrency()
  const summary = item.close_summary
  const positions = summary?.positions ?? []
  const pnl = (value: number | null) => (
    <span className={`sensitive tabular-nums font-semibold ${value == null ? '' : pnlTone(value)}`}>
      {value == null ? (isZh ? '未知' : 'Unknown') : currency.signedMoney(value)}
    </span>
  )
  return (
    <details
      aria-labelledby={`closed-title-${item.portfolio_id}`}
      className="min-w-0 self-start rounded-lg border border-[var(--border)]"
    >
      <summary className="cursor-pointer flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-t-lg bg-[var(--surface-2)] px-3 py-2">
        <div>
          <h4 id={`closed-title-${item.portfolio_id}`} className="text-[14px] font-semibold">
            {isZh ? '近 14 天平仓记录' : 'Closed positions over 14 days'}
          </h4>
          {summary && (
            <span className="text-[11px] text-[var(--fg-3)]">
              {isZh ? `${positions.length} 个已平仓仓位 · 北京时间` : `${positions.length} closed positions · UTC+8`}
            </span>
          )}
        </div>
        {summary && (
          <div className="text-right">
            <span className="block text-[11px] text-[var(--fg-3)]">{isZh ? '平仓总收益' : 'Settled PnL'}</span>
            {pnl(summary.pnl_usd)}
          </div>
        )}
        <ChevronDown size={14} />
      </summary>
      {summary && (!item.enabled || item.trade_stale || item.probe_error) && (
        <p className="px-3 py-2 text-[12px] text-[var(--fg-3)]">
          {isZh ? '上次平仓快照' : 'Last close snapshot'}{' '}
          {item.trade_updated_at_ms ? beijingTime(item.trade_updated_at_ms) : ''}
        </p>
      )}
      {positions.length === 0 && (
        <p className="px-3 py-3 text-[12px] text-[var(--fg-3)]">
          {summary
            ? isZh
              ? '这段时间没有已平仓仓位'
              : 'No settled positions in this period'
            : isZh
              ? '尚未取得平仓历史'
              : 'Close history unavailable'}
        </p>
      )}
      {(showAll ? positions : positions.slice(0, 2)).map((position) => (
        <details key={`${position.symbol}:${position.id}`} className="group border-t border-[var(--border)]">
          <summary className="flex cursor-pointer items-center justify-between gap-2 px-3 py-2 list-none hover:bg-[var(--surface-2)] [&::-webkit-details-marker]:hidden">
            <span className="min-w-0">
              <b className="text-[13px]">{position.symbol}</b>{' '}
              <span className="text-[12px] text-[var(--fg-2)]">
                {position.side === 'LONG'
                  ? isZh
                    ? '平多'
                    : 'Close long'
                  : position.side === 'SHORT'
                    ? isZh
                      ? '平空'
                      : 'Close short'
                    : isZh
                      ? '已平仓'
                      : 'Closed'}
                {position.leverage != null && (
                  <span className="sensitive">
                    {' '}
                    · {isZh ? '杠杆' : 'Leverage'} {position.leverage}×
                  </span>
                )}
              </span>
              <span className="block text-[11px] text-[var(--fg-3)]">
                {beijingTime(position.closed_at_ms)} ·{' '}
                {isZh ? `${position.orders.length} 笔订单` : `${position.orders.length} orders`}
                {!position.orders_complete && (isZh ? ' · 明细未齐' : ' · Partial details')}
              </span>
            </span>
            <span className="inline-flex items-center gap-2 whitespace-nowrap text-[13px]">
              {pnl(position.pnl_usd)} <ChevronDown size={14} className="group-open:rotate-180" aria-hidden />
            </span>
          </summary>
          <div className="px-3 pb-2">
            <p className="text-[12px] text-[var(--fg-2)]">
              {isZh ? '平仓数量' : 'Closed quantity'} <span className="sensitive">{formatNumber(position.qty)}</span> ·{' '}
              {isZh ? '平仓均价' : 'Average close price'}{' '}
              <span className="sensitive">{formatNumber(position.avg_close_price)}</span>
            </p>
            {position.orders.length > 0 ? (
              <div
                className="max-h-72 overflow-auto"
                tabIndex={0}
                aria-label={isZh ? '平仓订单明细' : 'Exit order details'}
              >
                <table className="otl-table text-[12px]">
                  <thead>
                    <tr>
                      <th>{isZh ? '成交时间（北京）' : 'Filled (UTC+8)'}</th>
                      <th className="text-right">{isZh ? '数量' : 'Quantity'}</th>
                      <th className="text-right">{isZh ? '平仓价' : 'Close price'}</th>
                      <th className="text-right">{isZh ? '订单盈亏' : 'Order PnL'}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {position.orders.map((order, index) => (
                      <tr key={`${order.at_ms}:${index}`}>
                        <td className="whitespace-nowrap">{beijingTime(order.at_ms)}</td>
                        <td className="text-right sensitive">{formatNumber(order.qty)}</td>
                        <td className="text-right sensitive">{formatNumber(order.price)}</td>
                        <td className="text-right whitespace-nowrap">{pnl(order.pnl_usd)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="text-[12px] text-[var(--fg-3)]">
                {isZh ? '暂无可归属的公开平仓订单' : 'No attributable public exit orders'}
              </p>
            )}
          </div>
        </details>
      ))}
      {positions.length > 2 && (
        <button
          type="button"
          aria-expanded={showAll}
          onClick={() => setShowAll((previous) => !previous)}
          className="w-full border-t border-[var(--border)] py-2 text-[12px] text-[var(--accent)]"
        >
          {showAll
            ? isZh
              ? '收起其余仓位'
              : 'Show fewer positions'
            : isZh
              ? `查看其余 ${positions.length - 2} 个仓位`
              : `Show ${positions.length - 2} more positions`}
        </button>
      )}
    </details>
  )
}
