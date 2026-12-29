import { useDialogFocus } from './useDialogFocus'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowUpRight, ChevronDown, X } from 'lucide-react'
import { useI18n } from '../i18n'
import { api } from '../lib/api'
import { useCurrency } from '../lib/currency'
import { sumAmounts } from '../lib/positionEvents'
import { executionModeLabel, formatExecutionFee } from '../lib/executionFee'
import { fmtContractQty, fmtLegRate, fmtDuration, fmtPositionRoi, fmtPrice, fmtSignedPct, pnlTone } from '../lib/format'
import type { ClosedTrade, OpenPosition, TradeLegFee } from '../lib/types'
import { AnimatedCollapse } from './AnimatedCollapse'
import { InstrumentMark } from './InstrumentMark'
import { isScaleOutTrade, PartialSettlement, PositionTimeline } from './PositionTimeline'
import { VenueBadge } from './VenueBadge'
import { fmtLeverage, formatRebatePct, hasPendingRebate, realizedNetFee, realizedTradeNet, rebateAmountLabel, roiBasisHint, roiPillTone, settledTradeRebate, tradeNetLabel } from '../lib/tradeRebate'
import { SettlementRebateRows, TradeRebateDetails } from './TradeRebateDetails'

interface TradeDrilldownDrawerProps {
  venueId: string
  venueName?: string
  symbol: string
  rangeKey: string
  open: boolean
  onClose: () => void
  onOpenInTrades: (venueId: string, symbol: string, effectiveRangeKey?: string) => void
}

function CompactLegRow({
  title,
  netLabel,
  rebateBasis,
  leg,
}: {
  title: string
  netLabel: string
  rebateBasis?: ClosedTrade['rebate_basis']
  leg: TradeLegFee
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const feeUnknown = leg.fee_known === false
  return (
    <div className="py-2.5 border-t border-[var(--border)] space-y-1.5 text-[12px]">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-[var(--fg-2)]">{title}</span>
          <span className="text-[var(--fg)] truncate">
            · {feeUnknown ? t('leg_fee_unknown') : `${executionModeLabel(leg.mode_code, t)} · ${fmtLegRate(leg.fee_bps, locale)}`}
          </span>
        </div>
        <span className="text-[var(--fg-3)] whitespace-nowrap">
          {leg.time_str}
          {leg.avg_price > 0 && (
            <>
              {' · '}
              <span className="sensitive">{fmtPrice(leg.avg_price)}</span>
            </>
          )}
        </span>
      </div>
      <div className="otl-leg-fee-columns">
        <div>
          <div className="text-[var(--fg-3)]">{t('leg_gross_fee')}</div>
          <div className={`font-semibold sensitive ${feeUnknown ? 'text-[var(--fg-3)]' : ''}`}>
            {feeUnknown ? t('leg_fee_unknown') : formatExecutionFee(cur, -leg.gross_fee_usd, 3)}
          </div>
        </div>
        {!feeUnknown && (leg.rebate_usd > 0 || leg.discount_saved_usd > 0) && (
          <div>
            {leg.rebate_usd > 0 && <>
              <div className="text-[var(--fg-3)]">{t(rebateAmountLabel(rebateBasis, leg.rebate_status === 'PENDING'))}</div>
              <div className="font-semibold sensitive txt-pos">
                {formatExecutionFee(cur, leg.rebate_usd, 3)}{leg.gross_fee_usd > 0 && ` (${formatRebatePct(leg.rebate_pct)})`}
              </div>
            </>}
            {leg.discount_saved_usd > 0 && (
              <div className="txt-pos mt-0.5 sensitive">
                {locale === 'en'
                  ? `Pre-disc ${formatExecutionFee(cur, leg.discount_saved_usd, 3)}`
                  : `抵扣已省 ${formatExecutionFee(cur, leg.discount_saved_usd, 3)}`}
              </div>
            )}
          </div>
        )}
        <div className="text-right">
          <div className="text-[var(--fg-3)]">{leg.rebate_usd > 0 && (leg.rebate_status === 'PENDING' || rebateBasis === 'estimate') && (locale === 'en' ? 'Est. ' : '预计')}{netLabel}</div>
          <div className={`font-semibold sensitive ${feeUnknown ? 'text-[var(--fg-3)]' : ''}`}>
            {feeUnknown ? '—' : formatExecutionFee(cur, -leg.net_fee_usd, 3)}
          </div>
        </div>
      </div>
    </div>
  )
}

export function TradeDrilldownDrawer({
  venueId,
  venueName,
  symbol,
  rangeKey,
  open,
  onClose,
  onOpenInTrades,
}: TradeDrilldownDrawerProps) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const [rendered, setRendered] = useState(open)
  const [closing, setClosing] = useState(false)
  const closeTimerRef = useRef<number | null>(null)

  const [loading, setLoading] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [trades, setTrades] = useState<ClosedTrade[]>([])
  const [livePos, setLivePos] = useState<OpenPosition | null>(null)
  const [expandedId, setExpandedId] = useState<string>('')
  const [fellBackToAll, setFellBackToAll] = useState(false)

  useEffect(() => {
    if (open) {
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current)
        closeTimerRef.current = null
      }
      setClosing(false)
      setRendered(true)
    } else if (rendered) {
      const reduced =
        typeof window !== 'undefined' &&
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches
      if (reduced) {
        setRendered(false)
        setClosing(false)
        return
      }
      setClosing(true)
      closeTimerRef.current = window.setTimeout(() => {
        setRendered(false)
        setClosing(false)
        closeTimerRef.current = null
      }, 180)
    }
  }, [open, rendered])

  useEffect(() => {
    return () => {
      if (closeTimerRef.current !== null) window.clearTimeout(closeTimerRef.current)
    }
  }, [])

  const dialogRef = useDialogFocus(open, onClose)

  useEffect(() => {
    if (!open || !symbol) return
    let alive = true
    setLoading(true)
    setLoadFailed(false)
    setFellBackToAll(false)
    setTrades([])
    setLivePos(null)
    api
      .getDashboard(rangeKey, venueId, symbol)
      .then(async dash => {
        if (!alive) return
        const matchedPos =
          (dash.open_positions || []).find(
            p =>
              p.venue_id.toLowerCase() === venueId.toLowerCase() &&
              p.symbol.toUpperCase() === symbol.toUpperCase(),
          ) || null
        setLivePos(matchedPos)
        if (dash.trades.length === 0 && rangeKey !== 'all') {
          const allDash = await api.getDashboard('all', venueId, symbol)
          if (!alive) return
          setTrades(allDash.trades)
          setFellBackToAll(allDash.trades.length > 0)
          setExpandedId(allDash.trades[0]?.trade_id ?? '')
          return
        }
        setTrades(dash.trades)
        setExpandedId(dash.trades[0]?.trade_id ?? '')
      })
      .catch(() => {
        if (alive) {
          setLoadFailed(true)
        }
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [open, venueId, symbol, rangeKey, attempt])

  const shouldRender = open || rendered
  if (!shouldRender) return null

  const isClosingVisual = !open || closing
  const realized = trades.map(realizedTradeNet)
  const totalNet = sumAmounts(realized)
  const feesKnown = trades.every(tr => tr.total_fee_known !== false)
  const totalFee = trades.reduce((sum, tr) => sum + tr.total_fee_usd, 0)
  const includesEstimates = trades.some(hasPendingRebate)
  const estimatedNet = sumAmounts(trades.map(tr => tr.net_pnl_known === false ? null : tr.net_pnl_usd))
  const totalRelief = sumAmounts(trades.flatMap(tr => [settledTradeRebate(tr), tr.total_discount_saved_usd]))
  const wins = realized.filter(net => net != null && net > 0).length
  const winRate = trades.length ? (wins / trades.length) * 100 : 0

  const drawerNode = (
    <div
      data-testid="trade-drilldown-drawer"
      ref={dialogRef}
      inert={!open}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-label={`${symbol} · ${venueName || venueId.toUpperCase()}`}
      onClick={e => {
        if (e.target === e.currentTarget) onClose()
      }}
      className={`otl-drawer-backdrop fixed inset-0 z-50 flex justify-end ${
        isClosingVisual ? 'closing' : ''
      }`}
    >
      <div className="otl-drawer-panel w-full max-w-[520px] h-full flex flex-col overflow-hidden">
        <div className="px-6 py-4 border-b border-[var(--border)] flex items-center justify-between gap-3 shrink-0">
          <div className="min-w-0">
            <div className="t-h2 inline-flex items-center gap-2.5 flex-wrap">
              <InstrumentMark instrument={symbol} exchange={venueId.toUpperCase()} />
              <span>{symbol}</span>
              <VenueBadge venueId={venueId} name={venueName || venueId.toUpperCase()} />
            </div>
            {trades.length > 0 && (
              <div className="text-[12px] text-[var(--fg-3)] mt-0.5 truncate">
                {trades.length} {locale === 'en' ? 'trades' : '笔交割'} · {t('kpi_winrate')}{' '}
                {totalNet != null ? `${winRate.toFixed(1)}%` : t('lifecycle_unknown')}
              </div>
            )}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            {trades.length > 0 && (
              <button
                type="button"
                onClick={() => onOpenInTrades(venueId, symbol, fellBackToAll ? 'all' : undefined)}
                className="otl-btn h-7 px-2.5"
              >
                <span>{locale === 'en' ? 'Open in Trades' : '去合约页查看'}</span>
                <ArrowUpRight size={12} />
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              aria-label={locale === 'en' ? 'Close' : '关闭'}
              title={locale === 'en' ? 'Close' : '关闭'}
              className="otl-btn h-7 w-7 px-0 text-[var(--fg-2)] hover:text-[var(--fg)]"
            >
              <X size={14} />
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto">
          {fellBackToAll && trades.length > 0 && (
            <div
              data-testid="drilldown-fallback-banner"
              className="otl-status-warn mx-6 mt-3 px-3 py-2 rounded-md text-[12px] font-medium"
            >
              {locale === 'en'
                ? 'No closed trades in the selected period · showing all-time history instead'
                : '当前所选周期无交割记录，已为您展示全部历史记录'}
            </div>
          )}

          {livePos && (
            <div className="px-6 py-3 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
              <div className="flex items-center gap-2">
                <span className={`font-semibold ${livePos.side === 'LONG' ? 'txt-pos' : 'txt-neg'}`}>
                  {livePos.side === 'LONG' ? t('side_long') : t('side_short')} {livePos.leverage}x
                </span>
                <span className="text-[var(--fg-2)] sensitive">
                  {fmtPrice(livePos.entry_price)} → {fmtPrice(livePos.mark_price)}
                </span>
              </div>
              <div className="flex items-center gap-3">
                <span className="text-[var(--fg-3)] sensitive">
                  {(livePos.contract_count != null || livePos.qty != null) && `${fmtContractQty(livePos, locale)} · `}
                  {livePos.notional_usd == null ? '—' : cur.money(livePos.notional_usd, 0)}
                </span>
                <span className={`font-semibold sensitive ${pnlTone(livePos.unrealized_pnl_usd)}`}>
                  {cur.signedMoney(livePos.unrealized_pnl_usd)}{fmtPositionRoi(livePos.unrealized_roi_pct)}
                </span>
              </div>
            </div>
          )}

          {trades.length > 0 && (
            <div className="px-6 py-3.5 border-b border-[var(--border)] bg-[var(--surface-2)] grid grid-cols-3 gap-3 text-[12px]">
              <div>
                <div className="text-[var(--fg-3)]">{t('trade_net')}</div>
                <div className={`text-[15px] font-semibold mt-0.5 sensitive ${pnlTone(totalNet ?? 0)}`}>
                  {totalNet != null ? cur.signedMoney(totalNet) : t('lifecycle_unknown')}
                </div>
                {includesEstimates && <div className="mt-1 text-[var(--fg-3)]">
                  {t('detail_net_pending')}{' '}<span className="sensitive">{estimatedNet != null ? cur.signedMoney(estimatedNet) : t('lifecycle_unknown')}</span>
                </div>}
              </div>
              <div>
                <div className="text-[var(--fg-3)]">{t('wf_total_fee')}</div>
                <div className="text-[14px] font-semibold mt-0.5 sensitive text-[var(--fg)]">
                  {feesKnown ? cur.signedMoney(-totalFee) : t('lifecycle_unknown')}
                </div>
              </div>
              <div className="text-right">
                <div className="text-[var(--fg-3)]">{t('wf_total_rebate')}</div>
                <div className="text-[14px] font-semibold mt-0.5 sensitive txt-pos">
                  {feesKnown && totalRelief != null ? formatExecutionFee(cur, totalRelief, 2) : t('lifecycle_unknown')}
                </div>
              </div>
            </div>
          )}

          <div className="divide-y divide-[var(--border)]">
            {loading ? (
              <div className="p-6 space-y-3">
                <div className="text-center text-[12.5px] text-[var(--fg-3)]">
                  {locale === 'en' ? 'Loading…' : '正在加载明细…'}
                </div>
                {[0, 1, 2].map(idx => (
                  <div
                    key={idx}
                    className="h-14 rounded-md border border-[var(--border)] bg-[var(--surface-2)] animate-pulse"
                  />
                ))}
              </div>
            ) : loadFailed ? (
              <div role="alert" className="py-10 text-center space-y-3">
                <p>{locale === 'en' ? 'Could not load trade details.' : '交易明细加载失败'}</p>
                <button type="button" className="otl-btn" onClick={() => setAttempt(n => n + 1)}>
                  {locale === 'en' ? 'Retry' : '重试'}
                </button>
              </div>
            ) : trades.length === 0 ? (
              <div className="py-12 text-center text-[13px] text-[var(--fg-3)]">{t('empty_trades')}</div>
            ) : (
              trades.map(tr => {
                const net = realizedTradeNet(tr)
                const netFee = realizedNetFee(tr)
                const isExp = expandedId === tr.trade_id
                const levLabel = fmtLeverage(tr.leverage)
                const roiHint = roiBasisHint(tr, locale, v => cur.money(v))
                return (
                  <div key={tr.trade_id}>
                    <button
                      type="button"
                      data-no-press="true"
                      onClick={() => setExpandedId(isExp ? '' : tr.trade_id)}
                      className="w-full px-6 py-3.5 flex items-center justify-between gap-3 text-left hover:bg-[var(--surface-hover)] cursor-pointer"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 text-[13px] flex-wrap">
                          <span className={`font-semibold ${tr.side === 'LONG' ? 'txt-pos' : 'txt-neg'}`}>
                            {tr.side === 'LONG' ? t('side_long') : t('side_short')}
                          </span>
                          {levLabel && (
                            <span className="otl-lev-pill sensitive">{levLabel}</span>
                          )}
                          <span className="font-medium text-[var(--fg)] whitespace-nowrap">
                            {tr.close_time_str}
                          </span>
                          <span className="text-[12px] text-[var(--fg-3)] whitespace-nowrap">
                            {tr.exit_batches && tr.exit_batches.length > 1
                              ? `· ${locale === 'en' ? `${tr.exit_batches.length} Exits` : `分 ${tr.exit_batches.length} 笔`} `
                              : ''}
                            · {fmtDuration(tr.holding_sec, locale)}
                            {(tr.contract_count != null || tr.qty != null) && (
                              <span className="sensitive"> · {fmtContractQty(tr, locale)}</span>
                            )}
                          </span>
                        </div>
                        <div className="text-[12px] text-[var(--fg-3)] mt-0.5 sensitive">
                          {t('fee_entry_short')} {tr.entry_leg.fee_known === false ? t('leg_fee_unknown') : cur.signedPlainMoney(-tr.entry_leg.gross_fee_usd, 2)} ·{' '}
                          {t('fee_exit_short')} {tr.exit_leg.fee_known === false ? t('leg_fee_unknown') : cur.signedPlainMoney(-tr.exit_leg.gross_fee_usd, 2)} ·{' '}
                          {t('fee_net_short')} {netFee == null ? t('lifecycle_unknown') : cur.signedMoney(-netFee, 2)}
                        </div>
                      </div>

                      <div className="flex items-center gap-2.5 max-w-[50%] min-w-0">
                        <div className="text-right">
                          {tr.total_rebate_usd > 0 && (
                            <div className="text-[12px] text-[var(--fg-3)]">{t(tradeNetLabel(tr, Boolean(tr.position_events?.length && tr.position_events.at(-1)?.action !== 'CLOSE')))}</div>
                          )}
                          <div className="flex items-center justify-end gap-1.5">
                            <span className={`text-[13px] font-semibold sensitive ${pnlTone(net ?? 0)}`}>
                              {net == null ? t('lifecycle_unknown') : cur.signedMoney(net)}
                            </span>
                            {tr.roi_pct != null && (
                              <span
                                className={`otl-roi-pill sensitive ${roiPillTone(tr.roi_pct)}`}
                                title={roiHint ?? undefined}
                              >
                                {fmtSignedPct(tr.roi_pct)}
                              </span>
                            )}
                          </div>
                          {hasPendingRebate(tr) ? (
                            <div className="text-[12px] text-[var(--fg-3)]">
                              {locale === 'en' ? 'Est. ' : '预计 '}<span className="sensitive">{tr.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedPlainMoney(tr.net_pnl_usd)}</span>
                            </div>
                          ) : (tr.total_rebate_usd > 0 || tr.net_pnl_known === false) && (
                            <div className="text-[12px] text-[var(--fg-3)] sensitive">
                              {t(tr.rebate_basis === 'fee_offset' ? 'pre_offset' : 'pre_rebate')}{' '}
                              {tr.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedPlainMoney(tr.book_pnl_usd)}
                            </div>
                          )}
                        </div>
                        <ChevronDown
                          size={15}
                          className={`text-[var(--fg-3)] transition-transform duration-150 ${
                            isExp ? 'rotate-180' : ''
                          }`}
                        />
                      </div>
                    </button>

                    <AnimatedCollapse
                      open={isExp}
                      className="grid-cols-[minmax(0,1fr)]"
                      innerClassName="px-6 pb-4 bg-[var(--surface-2)]"
                    >
                      <CompactLegRow
                        title={t('leg_entry')}
                        netLabel={t('leg_entry_net')}
                        rebateBasis={tr.rebate_basis}
                        leg={tr.entry_leg}
                      />
                      <CompactLegRow
                        title={t('leg_exit')}
                        netLabel={t('leg_exit_net')}
                        rebateBasis={tr.rebate_basis}
                        leg={tr.exit_leg}
                      />
                      {isScaleOutTrade(tr) && <PositionTimeline trade={tr} />}
                      <TradeRebateDetails trade={tr} />
                      <div className="pt-2.5 border-t border-[var(--border)] space-y-1 text-[12px] tabular-nums">
                        <div className="flex justify-between">
                          <span className="text-[var(--fg-2)]">{t('wf_gross_pnl')}</span>
                          <span className={`font-medium sensitive ${pnlTone(tr.gross_pnl_usd)}`}>
                            {cur.signedMoney(
                              tr.gross_pnl_usd,
                              tr.exit_batches && tr.exit_batches.length > 1 ? 4 : 2,
                            )}
                          </span>
                        </div>
                        {Math.abs(tr.funding_pnl_usd) > 0.0001 && (
                          <div className="flex justify-between">
                            <span className="text-[var(--fg-2)]">{t('wf_funding')}</span>
                            <span className="sensitive">
                              {cur.signedMoney(
                                tr.funding_pnl_usd,
                                tr.exit_batches && tr.exit_batches.length > 1 ? 4 : 2,
                              )}
                            </span>
                          </div>
                        )}
                        <div className="flex justify-between">
                          <span className="text-[var(--fg-2)]">{t('wf_total_fee')}</span>
                          <span className="sensitive">
                            {tr.total_fee_known === false ? t('lifecycle_unknown') : formatExecutionFee(cur, -tr.total_fee_usd, tr.exit_batches && tr.exit_batches.length > 1 ? 4 : 3)}
                          </span>
                        </div>
                        <SettlementRebateRows trade={tr} decimals={tr.exit_batches && tr.exit_batches.length > 1 ? 4 : 3} />
                        {Boolean(tr.settlement_adjustment_usd) && (
                          <div className="flex justify-between">
                            <span>{locale === 'en' ? 'Unattributed settlement adjustment' : '未归因结算差额'}</span>
                            <span className="sensitive">{formatExecutionFee(cur, tr.settlement_adjustment_usd!, 2)}</span>
                          </div>
                        )}
                        <PartialSettlement trade={tr} />
                        {tr.total_fee_known !== false && tr.total_discount_saved_usd > 0 && (
                          <div className="flex justify-between text-[var(--fg-3)]">
                            <span>
                              {locale === 'en' ? 'Pre-deduction discount saved' : '扣费前平台币抵扣已省'}
                            </span>
                            <span className="txt-pos sensitive">
                              {formatExecutionFee(cur, tr.total_discount_saved_usd, 3)}
                            </span>
                          </div>
                        )}
                      </div>
                    </AnimatedCollapse>
                  </div>
                )
              })
            )}
          </div>
        </div>
      </div>
    </div>
  )

  return typeof document !== 'undefined' ? createPortal(drawerNode, document.body) : drawerNode
}
