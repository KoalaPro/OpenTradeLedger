import { memo } from 'react'
import { InstrumentMark } from './InstrumentMark'
import { lifecycleStatus } from './PositionTimeline'
import { VenueBadge } from './VenueBadge'
import { fmtLeverage, formatRebatePct, hasPendingRebate, realizedNetFee, realizedReliefPct, realizedTradeNet, rebateAmountLabel, roiBasisHint, roiPillTone } from '../lib/tradeRebate'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { executionModeLabel, formatExecutionFee } from '../lib/executionFee'
import { fmtLegRate, fmtDuration, fmtPrice, fmtSignedPct, pnlTone } from '../lib/format'
import type { ClosedTrade, TradeLegFee } from '../lib/types'

export function LegFeeCard({
  title,
  subtitleBadge,
  rebateBasis,
  netLabel,
  leg,
  feeDecimals = 3,
  testId,
  padClass = '',
}: {
  title: string
  subtitleBadge?: string
  rebateBasis?: ClosedTrade['rebate_basis']
  netLabel: string
  leg: TradeLegFee
  feeDecimals?: number
  testId: string
  padClass?: string
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const feeUnknown = leg.fee_known === false
  return (
    <div data-testid={testId} className={`min-w-0 space-y-2 ${padClass}`}>
      <div>
        <div className="font-semibold text-[13px] text-[var(--fg)] flex items-center gap-1.5 flex-wrap">
          <span>{title}</span>
          {subtitleBadge && (
            <span className="font-normal text-[12px] text-[var(--fg-3)]">· {subtitleBadge}</span>
          )}
        </div>
        <div className="text-[12px] text-[var(--fg-2)] truncate">
          {feeUnknown ? t('leg_fee_unknown') : `${executionModeLabel(leg.mode_code, t)} · ${fmtLegRate(leg.fee_bps, locale)}`}
        </div>
        <div className="text-[12px] text-[var(--fg-3)] whitespace-nowrap">
          {leg.time_str}
          {leg.avg_price > 0 && (
            <>
              {' · '}
              <span className="sensitive">{fmtPrice(leg.avg_price)}</span>
            </>
          )}
        </div>
      </div>

      <div className="otl-leg-fee-lines pt-2 border-t border-[var(--border)] space-y-1 text-[12px] tabular-nums">
        <div>
          <span className="text-[var(--fg-3)]">{t('leg_gross_fee')}</span>
          <span className={`sensitive ${feeUnknown ? 'text-[var(--fg-3)]' : ''}`}>
            {feeUnknown ? t('leg_fee_unknown') : formatExecutionFee(cur, -leg.gross_fee_usd, feeDecimals)}
          </span>
        </div>
        {!feeUnknown && leg.rebate_usd > 0 && (
          <div>
            <span className="text-[var(--fg-3)]">{t(rebateAmountLabel(rebateBasis, leg.rebate_status === 'PENDING'))}</span>
            <span className="sensitive txt-pos">
              {formatExecutionFee(cur, leg.rebate_usd, feeDecimals, rebateBasis === 'estimate' || rebateBasis === 'account_allocation')}{leg.gross_fee_usd > 0 && ` (${formatRebatePct(leg.rebate_pct)})`}
            </span>
          </div>
        )}
        {!feeUnknown && leg.discount_saved_usd > 0 && (
          <div>
            <span className="text-[var(--fg-3)]">
              {locale === 'en' ? 'Pre-discount' : '抵扣已省'}
            </span>
            <span className="txt-pos sensitive">
              {formatExecutionFee(cur, leg.discount_saved_usd, feeDecimals)}
            </span>
          </div>
        )}
        <div className="font-semibold pt-1">
          <span className="text-[var(--fg-2)]">{leg.rebate_usd > 0 && (leg.rebate_status === 'PENDING' || rebateBasis === 'estimate') && (locale === 'en' ? 'Est. ' : '预计')}{netLabel}</span>
          <span className={`sensitive ${feeUnknown ? 'text-[var(--fg-3)]' : ''}`}>
            {feeUnknown ? '—' : formatExecutionFee(cur, -leg.net_fee_usd, feeDecimals, rebateBasis === 'estimate' || rebateBasis === 'account_allocation')}
          </span>
        </div>
      </div>
    </div>
  )
}

export const TradeRow = memo(function TradeRow({
  tr, idx, active, detailed, gliderVisible, rowRefs, selectTradeAt,
}: {
  tr: ClosedTrade
  idx: number
  active: boolean
  detailed: boolean
  gliderVisible: boolean
  rowRefs: { current: Record<string, HTMLTableRowElement | null> }
  selectTradeAt: (id: string, index: number) => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const net = realizedTradeNet(tr)
  const netFee = realizedNetFee(tr)
  const relief = realizedReliefPct(tr)
  const batches = tr.exit_batches && tr.exit_batches.length > 1 ? tr.exit_batches : []
  const hasBatches = batches.length > 1
  const rowStillHolding = Boolean(tr.position_events?.length && tr.position_events.at(-1)?.action !== 'CLOSE')
  const levLabel = fmtLeverage(tr.leverage)
  const roiTitle = roiBasisHint(tr, locale, v => cur.money(v)) ?? undefined
  const showDistinctNetRoi =
    tr.net_roi_pct != null && (tr.roi_pct == null || Math.abs(tr.net_roi_pct - tr.roi_pct) >= 0.01)
  return (
    <tr
      ref={el => {
        if (el) rowRefs.current[tr.trade_id] = el
        else delete rowRefs.current[tr.trade_id]
      }}
      data-testid={`trade-row-${tr.trade_id}`}
      data-glider-row={gliderVisible ? 'true' : undefined}
      className={`clickable ${active ? 'selected' : ''}`}
      onClick={() => selectTradeAt(tr.trade_id, idx)}
    >
      <td>
        <div className="flex flex-wrap items-center gap-1.5">
          <InstrumentMark instrument={tr.symbol} exchange={tr.venue_id.toUpperCase()} />
          <button
            type="button"
            className="bg-transparent border-0 p-0 text-[13px] font-semibold whitespace-nowrap cursor-pointer"
            aria-label={`${tr.symbol} · ${tr.venue_name} · ${tr.close_time_str}`}
            aria-current={active ? 'true' : undefined}
          >{tr.symbol}</button>
          <span
            className={`text-[12px] font-semibold whitespace-nowrap ${
              tr.side === 'LONG' ? 'txt-pos' : 'txt-neg'
            }`}
          >
            {tr.side === 'LONG' ? t('side_long') : t('side_short')}
          </span>
          {levLabel && (
            <span className="otl-lev-pill sensitive">{levLabel}</span>
          )}
          {rowStillHolding ? (
            <span className="px-1.5 py-0.5 rounded border border-[var(--border)] text-[11px] font-medium text-[var(--accent)] whitespace-nowrap">
              {t(lifecycleStatus(tr.position_events!))}
            </span>
          ) : hasBatches ? (
            <span className="px-1.5 py-0.5 rounded border border-[var(--border)] text-[11px] font-medium text-[var(--fg-2)] whitespace-nowrap">
              {locale === 'en' ? `${batches.length} Exits` : `分 ${batches.length} 笔`}
            </span>
          ) : (
            tr.is_partial_close && (
              <span className="text-[12px] text-[var(--fg-3)] whitespace-nowrap">
                · {t('partial_badge')}
              </span>
            )
          )}
        </div>
        <div className="otl-trade-row-time text-[12px] text-[var(--fg-3)] mt-0.5">
          {tr.close_time_str} · {fmtDuration(tr.holding_sec, locale)}
        </div>
      </td>
      <td>
        <VenueBadge
          venueId={tr.venue_id}
          name={locale === 'en' ? tr.venue_name : tr.venue_name_zh || tr.venue_name}
        />
      </td>
      {detailed && (
        <td className="hidden sm:table-cell text-right tabular-nums">
          <div className="text-[12.5px] font-medium sensitive">
            {t('fee_net_short')}{' '}
            {netFee == null ? t('lifecycle_unknown') : cur.signedMoney(-netFee, 2)}
            {netFee != null && relief > 0 && (
              <span className="txt-pos ml-1">
                (-{formatRebatePct(relief)})
              </span>
            )}
          </div>
          <div className="text-[12px] text-[var(--fg-3)] sensitive">
            {tr.entry_leg.fee_known === false || tr.exit_leg.fee_known === false
              ? t('leg_fee_unknown')
              : <>
                  <span className="inline-block">{t('fee_entry_short')} {cur.signedPlainMoney(-tr.entry_leg.gross_fee_usd, 2)}</span>
                  {' · '}
                  <span className="inline-block">{t('fee_exit_short')} {cur.signedPlainMoney(-tr.exit_leg.gross_fee_usd, 2)}</span>
                </>}
          </div>
        </td>
      )}
      <td className="text-right whitespace-nowrap">
        <div className="flex items-center justify-end gap-1.5">
          <span className={`text-[13px] font-semibold sensitive ${pnlTone(net ?? 0)}`}>
            {net == null ? t('lifecycle_unknown') : cur.signedPlainMoney(net)}
          </span>
          {tr.roi_pct != null && (
            <span
              data-testid={`trade-roi-${tr.trade_id}`}
              className={`otl-roi-pill sensitive ${roiPillTone(tr.roi_pct)}`}
              title={roiTitle}
            >
              {fmtSignedPct(tr.roi_pct)}
            </span>
          )}
        </div>
        {hasPendingRebate(tr) ? (
          <div className="text-[12px] text-[var(--fg-3)]">
            {locale === 'en' ? 'Est. ' : '预计 '}
            <span className="sensitive">
              {tr.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedPlainMoney(tr.net_pnl_usd)}
              {tr.net_pnl_known !== false && tr.net_roi_pct != null ? ` (${fmtSignedPct(tr.net_roi_pct)})` : ''}
            </span>
          </div>
        ) : (tr.total_rebate_usd > 0 || tr.net_pnl_known === false) && (
          <div className="text-[12px] text-[var(--fg-3)] sensitive">
            {t(tr.rebate_basis === 'fee_offset' ? 'pre_offset' : 'pre_rebate')}{' '}
            {tr.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedPlainMoney(tr.book_pnl_usd)}
            {tr.net_pnl_known !== false && showDistinctNetRoi && tr.net_roi_pct != null
              ? ` · ${locale === 'en' ? 'Net ' : '返佣后 '}${fmtSignedPct(tr.net_roi_pct)}`
              : ''}
          </div>
        )}
      </td>
    </tr>
  )
})
