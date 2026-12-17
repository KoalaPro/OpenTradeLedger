import { memo } from 'react'
import { ChevronDown } from 'lucide-react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { beijingDateTime, fmtPrice, fmtSignedPct, pnlTone } from '../lib/format'
import type { CopyWatcherInferredPosition, CopyWatcherTargetItem } from '../lib/types'
import { AnimatedCollapse } from './AnimatedCollapse'
import { InstrumentMark } from './InstrumentMark'
import { WatcherClosedPositions } from './WatcherClosedPositions'

type WatcherPosition = { symbol: string; position_side: string; inferred?: CopyWatcherInferredPosition } & Partial<
  Pick<NonNullable<CopyWatcherTargetItem['public_position_leverages']>[number], 'leverage' | 'basis'>
>

function positionLeverage(pos: WatcherPosition) {
  const value = pos.leverage ?? pos.inferred?.leverage_estimate?.value
  return value != null && Number.isFinite(value) && value > 0 ? value : undefined
}

function WatcherLeverage({ pos, isZh }: { pos: WatcherPosition; isZh: boolean }) {
  const value = positionLeverage(pos)
  if (value == null) return <>{isZh ? '杠杆未公开 · 暂无同合约参考' : 'Leverage undisclosed · No contract reference'}</>
  if (pos.leverage != null && !pos.basis) {
    return (
      <>
        {isZh ? '公开杠杆' : 'Disclosed leverage'} <span className="sensitive">{value}×</span>
      </>
    )
  }
  const history = pos.inferred?.leverage_estimate
  let source = isZh ? '按该仓位初始保证金' : 'From position initial margin'
  if (pos.leverage == null && history) {
    const date = beijingDateTime(history.closed_at_ms).slice(0, 16)
    const side = history.side === 'LONG' ? (isZh ? '平多' : 'long close') : isZh ? '平空' : 'short close'
    source = isZh ? `参考 ${date} ${side}（北京时间）` : `Based on ${date} ${side} (UTC+8)`
  }
  return (
    <>
      {isZh ? '推算杠杆' : 'Estimated leverage'} <b className="sensitive">≈{value}×</b> <small>{source}</small>
    </>
  )
}

function WatcherPnl({ pos, isZh }: { pos: WatcherPosition; isZh: boolean }) {
  const cur = useCurrency()
  const p = pos.inferred
  if (!p || !(p.mark_price > 0) || !Number.isFinite(p.unrealized_pnl_usd)) return null
  const leverage = positionLeverage(pos)
  const notionalReturn = (p.unrealized_pnl_usd / p.notional_usd) * 100
  return (
    <b className={`sensitive ${pnlTone(p.unrealized_pnl_usd)}`}>
      {isZh ? '推算浮盈亏' : 'Estimated PnL'} {cur.signedMoney(p.unrealized_pnl_usd)}
      {p.notional_usd > 0 &&
        Number.isFinite(notionalReturn) &&
        (leverage == null ? (
          <>
            {' '}
            · {isZh ? '名义仓位收益率' : 'Return on entry notional'} {fmtSignedPct(notionalReturn)}
          </>
        ) : (
          <span
            title={
              isZh
                ? '浮盈亏除以估算的开仓保证金，开仓保证金按开仓名义价值除以本行杠杆计算。'
                : 'PnL divided by estimated entry margin (entry notional divided by the leverage shown).'
            }
          >
            {' · '}
            {isZh ? '保证金收益率' : 'Return on margin'} ≈{fmtSignedPct(notionalReturn * leverage)}
          </span>
        ))}
    </b>
  )
}

function LivePositions({ rows, item, isZh }: { rows: WatcherPosition[]; item: CopyWatcherTargetItem; isZh: boolean }) {
  const cur = useCurrency()
  const known = rows.flatMap(({ inferred: p }) =>
    p &&
    p.mark_price > 0 &&
    p.notional_usd > 0 &&
    Number.isFinite(p.unrealized_pnl_usd) &&
    Number.isFinite(p.notional_usd)
      ? [p]
      : [],
  )
  const complete = known.length === rows.length && !item.uncertain_symbols?.length
  const total = known.reduce((sum, p) => sum + p.unrealized_pnl_usd, 0)
  const capital = known.reduce((sum, p) => sum + p.notional_usd, 0)
  const closed = item.close_summary?.pnl_usd
  const entryLabel = isZh ? '持仓均价' : 'Avg. entry'
  return (
    <div className="lead-positions">
      <div className="ext-stats">
        <div>
          {isZh ? '持仓浮盈亏（推算）' : 'Estimated open PnL'}
          <b className={'sensitive ' + (complete ? pnlTone(total) : '')}>{complete ? cur.signedMoney(total) : '—'}</b>
        </div>
        <div>
          {isZh ? '整体名义收益率' : 'Total notional return'}
          <b className={'sensitive ' + (complete ? pnlTone(total) : '')}>
            {complete && capital > 0 ? fmtSignedPct((total / capital) * 100) : '—'}
          </b>
        </div>
        <div>
          {isZh ? '近 14 天平仓盈亏' : '14D settled PnL'}
          <b className={'sensitive ' + pnlTone(closed ?? 0)}>{closed == null ? '—' : cur.signedMoney(closed)}</b>
        </div>
      </div>
      {!complete && (
        <small>
          {isZh ? '部分持仓或价格未知，暂不汇总。' : 'Totals unavailable due to missing positions or prices.'}
        </small>
      )}
      <div className="lead-row lead-labels">
        <span>{isZh ? '合约 / 方向' : 'Symbol / Side'}</span>
        <span className="lead-leverage">{isZh ? '杠杆' : 'Leverage'}</span>
        <span className="lead-entry">{entryLabel}</span>
        <span className="lead-notional">{isZh ? '开仓名义价值' : 'Entry notional'}</span>
        <span>{isZh ? '推算浮盈亏' : 'Est. PnL'}</span>
        <span>{isZh ? '名义收益率' : 'Return'}</span>
        <span />
      </div>
      {rows.map((pos) => {
        const p = pos.inferred
        const lev = positionLeverage(pos)
        const pnl = p && p.mark_price > 0 && Number.isFinite(p.unrealized_pnl_usd) ? p.unrealized_pnl_usd : null
        const long = pos.position_side === 'LONG'
        return (
          <details key={pos.symbol + pos.position_side}>
            <summary className="lead-row">
              <span className="lead-symbol">
                <InstrumentMark instrument={pos.symbol} exchange="BINANCE" />
                <b>{pos.symbol}</b>
                <em className={long ? 'txt-pos' : 'txt-neg'}>{isZh ? (long ? '多' : '空') : pos.position_side}</em>
              </span>
              <span className="lead-leverage sensitive">{lev ? (pos.leverage && !pos.basis ? '' : '≈') + lev + '×' : '—'}</span>
              <span className="lead-entry">
                <small>{entryLabel}</small>
                <span className="sensitive">{p && p.avg_entry_price > 0 ? fmtPrice(p.avg_entry_price) : '—'}</span>
              </span>
              <span className="lead-notional sensitive">{p ? cur.plainMoney(p.notional_usd, 0) : '—'}</span>
              <b className={'sensitive ' + pnlTone(pnl ?? 0)}>{pnl == null ? '—' : cur.signedPlainMoney(pnl)}</b>
              <b className={'sensitive ' + pnlTone(pnl ?? 0)}>
                {pnl != null && p && p.notional_usd > 0 ? fmtSignedPct((pnl / p.notional_usd) * 100) : '—'}
              </b>
              <ChevronDown size={14} />
            </summary>
            <div className="ext-extra">
              {p && (
                <>
                  <span>
                    {isZh ? '推算数量' : 'Inferred quantity'}{' '}
                    <b className="sensitive">{p.qty.toLocaleString('en-US', { maximumFractionDigits: 12 })}</b>
                  </span>
                  <span>
                    {isZh ? '开仓名义价值' : 'Entry notional'} <b className="sensitive">{cur.money(p.notional_usd)}</b>
                  </span>
                  {p.mark_price > 0 && (
                    <span>
                      {isZh ? '标记价格' : 'Mark price'} <b className="sensitive">{fmtPrice(p.mark_price)}</b>
                    </span>
                  )}
                </>
              )}
              <WatcherPnl pos={pos} isZh={isZh} />
              <span className="basis-full">
                <WatcherLeverage pos={pos} isZh={isZh} />
              </span>
            </div>
          </details>
        )
      })}
    </div>
  )
}

export const WatcherActivity = memo(function WatcherActivity({ item, showOrders, onToggleOrders }: {
  item: CopyWatcherTargetItem
  showOrders: boolean
  onToggleOrders: () => void
}) {
  const { locale } = useI18n()
  const cur = useCurrency()
  const isZh = locale !== 'en'
  const positions = new Map<string, WatcherPosition>()
  for (const p of item.inferred_positions) {
    positions.set(`${p.symbol}:${p.position_side}`, {
      symbol: p.symbol,
      position_side: p.position_side,
      inferred: p,
    })
  }
  for (const p of item.public_position_leverages ?? []) {
    const key = `${p.symbol}:${p.position_side}`
    positions.set(key, { ...positions.get(key), ...p })
  }

  return (
    <>
      <section className="ext-card space-y-3">
        {(item.probe_error || item.probe_error_zh) && (
          <div className="pl-3 border-l-2 border-[var(--err)] text-[13px] text-[var(--err)]">
            {isZh ? item.probe_error_zh || item.probe_error : item.probe_error}
            {item.slot_updated_at_ms
              ? (isZh ? ' · 上次名额数据 ' : ' · Last slot data ') +
                new Date(item.slot_updated_at_ms).toLocaleString(locale)
              : ''}
          </div>
        )}

        {item.leverage_lookup_failed && (
          <div className="text-[13px] text-[var(--warn)]">
            {isZh
              ? '公开仓位读取失败，杠杆待刷新。'
              : 'Public positions are unavailable. Leverage will be refreshed.'}
          </div>
        )}
        {item.trade_stale && (
          <div className="pl-3 border-l-2 border-[var(--err)] text-[13px] text-[var(--err)]">
            {(isZh ? item.trade_error_zh || item.trade_error : item.trade_error) ||
              (isZh ? '公开成交数据暂不可用。' : 'Public trade data unavailable.')}{' '}
            {item.trade_updated_at_ms
              ? (isZh ? '上次成功读取于 ' : 'Last updated ') +
                new Date(item.trade_updated_at_ms).toLocaleString(locale)
              : isZh
                ? '尚无可核实的更新时间。'
                : 'Last update time is unknown.'}
          </div>
        )}
        {Boolean(item.pending_alert_count) && (
          <div className="text-[13px] text-[var(--warn)]">
            {isZh
              ? `${item.pending_alert_count} 条手机提醒待重试`
              : `${item.pending_alert_count} mobile alerts awaiting retry`}
          </div>
        )}

        <div className="space-y-3">
          <div>
            <div className="ext-head">
              <h3>
                {item.trade_stale || !item.enabled
                  ? isZh
                    ? '上次持仓快照'
                    : 'Last position snapshot'
                  : isZh
                    ? '当前持仓'
                    : 'Current positions'}
              </h3>
              <small>
                {positions.size} {isZh ? '个仓位 · 推算数据' : 'positions · estimated'} · {cur.code}
              </small>
            </div>
            {positions.size > 0 ? (
              <LivePositions rows={Array.from(positions.values())} item={item} isZh={isZh} />
            ) : (
              <span className="inline-flex items-center gap-2 flex-wrap text-[var(--fg-3)]">
                <span>{isZh ? '暂无可展示的推算持仓' : 'No inferred positions to display'}</span>
                {item.recent_orders[0] && (
                  <>
                    <span>· {isZh ? '最近动作：' : 'Last: '}</span>
                    <InstrumentMark instrument={item.recent_orders[0].symbol} exchange="BINANCE" />
                    <span>
                      {`${item.recent_orders[0].time_bj} ${item.recent_orders[0].symbol} ${
                        isZh
                          ? item.recent_orders[0].action_zh
                          : item.recent_orders[0].action_en || item.recent_orders[0].action_zh
                      } `}
                      <span className="sensitive">
                        {`${item.recent_orders[0].executed_qty} @ ${fmtPrice(item.recent_orders[0].avg_price)}`}
                      </span>
                    </span>
                  </>
                )}
              </span>
            )}
          </div>

          {Boolean(item.uncertain_symbols?.length) && (
            <span className="text-[13px] text-[var(--fg-2)]">
              {item.uncertain_symbols?.join('、')}
              {isZh
                ? ' 的单向成交缺少持仓基线，无法确认净持仓。'
                : ' one-way fills lack a position baseline. Net exposure is unknown.'}
            </span>
          )}
        </div>
      </section>
      <WatcherClosedPositions item={item} isZh={isZh} />
      {item.recent_orders.length > 0 && (
        <section className="ext-card">
          <button
            type="button"
            data-no-press="true"
            onClick={onToggleOrders}
            className="inline-flex items-center gap-1 text-[13px] text-[var(--fg-2)] hover:text-[var(--fg)] hover:underline bg-transparent border-0 p-0 cursor-pointer"
          >
            <span>
              {showOrders
                ? isZh
                  ? '收起公开成交记录'
                  : 'Hide Recent Orders'
                : isZh
                  ? `查看最近公开成交 (${item.recent_orders.length} 笔)`
                  : `Recent Public Orders (${item.recent_orders.length})`}
            </span>
            <ChevronDown
              size={13}
              className={`transition-transform duration-150 ${showOrders ? 'rotate-180' : ''}`}
            />
          </button>

          {/* Expandable Recent Public Orders Table */}
          <AnimatedCollapse open={showOrders && item.recent_orders.length > 0}>
            <div className="overflow-x-auto border-t border-[var(--border)] mt-1">
              <table className="otl-table">
                <thead>
                  <tr>
                    <th>{isZh ? '成交时间 (北京)' : 'Time (UTC+8)'}</th>
                    <th>{isZh ? '合约标的' : 'Symbol'}</th>
                    <th>{isZh ? '开平动作' : 'Action'}</th>
                    <th className="text-right">{isZh ? '成交数量' : 'Qty'}</th>
                    <th className="text-right">{isZh ? '成交均价' : 'Avg Price'}</th>
                    <th className="text-right">{isZh ? '已实现盈亏' : 'Realized PnL'}</th>
                  </tr>
                </thead>
                <tbody>
                  {item.recent_orders.map((ord, idx) => (
                    <tr key={`${ord.order_time_ms}-${ord.symbol}-${idx}`}>
                      <td className="whitespace-nowrap text-[var(--fg-2)]">{ord.time_bj}</td>
                      <td className="whitespace-nowrap">
                        <span className="inline-flex items-center gap-2">
                          <InstrumentMark instrument={ord.symbol} exchange="BINANCE" />
                          <b>{ord.symbol}</b>
                          <span className="text-[13px] text-[var(--fg-3)]">
                            {ord.order_type === 'MARKET'
                              ? isZh
                                ? '市价'
                                : 'Market'
                              : isZh
                                ? '限价'
                                : 'Limit'}
                          </span>
                        </span>
                      </td>
                      <td className="whitespace-nowrap font-medium">
                        {isZh ? ord.action_zh : ord.action_en || ord.action_zh}
                      </td>
                      <td className="text-right whitespace-nowrap sensitive">{ord.executed_qty}</td>
                      <td className="text-right whitespace-nowrap">{fmtPrice(ord.avg_price)}</td>
                      <td
                        className={`text-right font-semibold whitespace-nowrap sensitive ${
                          Math.abs(ord.realized_pnl) > 0.005
                            ? pnlTone(ord.realized_pnl)
                            : 'text-[var(--fg-3)]'
                        }`}
                      >
                        {Math.abs(ord.realized_pnl) > 0.005 ? cur.signedMoney(ord.realized_pnl) : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </AnimatedCollapse>
        </section>
      )}
    </>
  )
})
