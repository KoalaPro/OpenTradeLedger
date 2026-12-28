import { OverviewHoldings } from '../components/OverviewHoldings'
import { OverviewAllocation } from '../components/OverviewAllocation'
import { memo, useMemo, useState } from 'react'
import { AlertTriangle } from 'lucide-react'
import { FloatingModal } from '../components/FloatingModal'
import { KpiCard } from '../components/KpiCard'
import { SpotMarketDetail, lowLiquidity } from '../components/SpotMarketDetail'
import { VenueBadge } from '../components/VenueBadge'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { collectActiveWarnings, fmtSignedPct, partialPrincipalPnl, pnlTone } from '../lib/format'
import type { DashboardData, DashboardWarningItem, ExtensionSubTab, NavPage } from '../lib/types'

export const OverviewPage = memo(function OverviewPage({
  data,
  activeWarnings,
  enableStockTab = false,
  enableWatcherTab = true,
  onNavigate,
  onInspectSymbol,
}: {
  data: DashboardData
  activeWarnings?: DashboardWarningItem[]
  enableStockTab?: boolean
  enableWatcherTab?: boolean
  onNavigate: (page: NavPage, extTab?: ExtensionSubTab) => void
  onInspectSymbol?: (venueId: string, symbol: string, venueName?: string) => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const warnings = useMemo(
    () => activeWarnings ?? collectActiveWarnings(data),
    [activeWarnings, data],
  )
  const [openModal, setOpenModal] = useState<null | 'equity' | 'reconcile' | 'wallet'>(null)
  const [showAllLowLiquidity, setShowAllLowLiquidity] = useState(false)
  const showEquity = openModal === 'equity'
  const showReconcile = openModal === 'reconcile'
  const s = data.summary
  function coverageNote(text: string) {
    return <small className="ml-1 text-[var(--warn)]">{text}</small>
  }
  const partialBuy = coverageNote(t('kpi_partial_amount'))
  const subtotal = partialPrincipalPnl(data)
  const pnlAmount = subtotal ? subtotal.amount : s.whole_net_pnl_usd
  const affected = data.exchanges.filter(ex => ex.net_principal_incomplete)
  const includesEstimates = affected.some(ex => ex.net_principal_basis?.endsWith('_estimate'))
  const partialPrincipal = coverageNote(t(includesEstimates ? 'principal_includes_estimates' : 'principal_partial_records'))
  const basisLabels = {
    observed_transfers: 'principal_observed_transfers', equity_estimate: 'principal_equity_estimate',
    internal_transfer_estimate: 'principal_internal_estimate',
  } as const
  const principalHelp = s.net_principal_incomplete && (
    <div className="mb-3 px-5 text-[13px] text-[var(--fg-2)]" data-testid="principal-verification-help">
      <strong>{t('principal_verify_title')}</strong>
      <ul className="mt-1 space-y-1">
        {affected.map(ex => (
          <li key={ex.venue_id}>
            <strong>{locale === 'en' ? ex.display_name : ex.display_name_zh || ex.display_name}</strong>
            {' · '}<span className="sensitive">{cur.money(ex.net_principal_usd)}</span>
            <div>
              {ex.net_principal_basis === 'internal_transfer_estimate' && t('principal_internal_help')}
              {ex.net_principal_basis === 'equity_estimate' && t('principal_estimate_help')}
              {ex.net_principal_basis === 'observed_transfers' && t(ex.adapter_id === 'mexc' ? 'principal_mexc_help' : 'principal_observed_help')}
              {!ex.net_principal_basis && !ex.net_principal_unclassified_codes?.length && !ex.net_principal_unpriced_assets?.length && t('principal_source_help')}
            </div>
            {Boolean(ex.net_principal_unclassified_codes?.length) && <div>
              {t('principal_unknown_credit')}
              {ex.net_principal_unclassified_credits?.length ? <ul>
                {ex.net_principal_unclassified_credits.map((credit, i) => <li key={i}>
                  {credit.date} · <span className="sensitive">+{credit.amount} {credit.asset}</span> · {locale === 'en' ? 'Code' : '流水代码'} {credit.code}
                </li>)}
              </ul> : ex.net_principal_unclassified_codes?.join(', ')}
            </div>}
            {Boolean(ex.net_principal_unpriced_assets?.length) && <div>{t('principal_missing_prices')} {ex.net_principal_unpriced_assets?.join(', ')}</div>}
            {ex.warnings?.length ? <div className="break-words">{ex.warnings.join(' · ')}</div> : null}
          </li>
        ))}
        {s.principal_missing_accounts?.map(id => {
          const warning = data.warnings?.find(item => item.venue_id === id)
          return <li key={id}><strong>{(locale === 'en' ? warning?.display_name : warning?.display_name_zh) || id}</strong> · {t('principal_no_account')}</li>
        })}
      </ul>
    </div>
  )
  const stockList = data.extensions?.stocks?.holdings || []
  const spotList = data.spot_holdings || []
  const wallets = data.spot_wallet_balances ?? spotList
  const lowLiquidityRows = useMemo(() => [
    ...wallets.filter(h => lowLiquidity(h.spot_market)),
    ...stockList.filter(h => lowLiquidity(h.spot_market)).map(h => ({ ...h, asset: h.symbol })),
  ].sort((a, b) => (b.market_value_usd ?? 0) - (a.market_value_usd ?? 0)), [wallets, stockList])
  const lowLiquidityTotal = lowLiquidityRows.reduce((total, h) => total + (h.market_value_usd ?? 0), 0)
  const lowLiquidityLabel = locale === 'en' ? 'Low-liquidity estimate' : '低流动性估值'
  const totalExEquity = Math.max(
    0.0001,
    data.exchanges.reduce((acc, ex) => acc + Math.max(0, ex.equity_usd), 0),
  )
  const totalAvailableMargin = data.exchanges.reduce((acc, ex) => acc + Math.max(0, ex.available_margin_usd), 0)
  const eb = data.equity_breakdown
  const futuresBucketVal = eb ? eb.futures_margin_usd : totalAvailableMargin
  const copyActiveEq = eb ? eb.copy_equity_usd : Math.max(0, data.extensions?.copy_trading?.active_equity_usd || 0)
  const stockEq = eb ? eb.stocks_equity_usd : Math.max(0, data.extensions?.stocks?.equity_usd || 0)
  const spotTotalVal = eb
    ? eb.spot_and_other_usd
    : Math.max(0, s.total_equity_usd - futuresBucketVal - copyActiveEq - stockEq)
  const sortedExchanges = useMemo(() => [...data.exchanges].sort((a, b) => b.equity_usd - a.equity_usd), [data.exchanges])
  const futuresShare = s.total_equity_usd > 0 ? (futuresBucketVal / s.total_equity_usd) * 100 : 0
  const copyShare = s.total_equity_usd > 0 ? (copyActiveEq / s.total_equity_usd) * 100 : 0
  const stockShare = s.total_equity_usd > 0 ? (stockEq / s.total_equity_usd) * 100 : 0
  const spotShare = s.total_equity_usd > 0 ? (spotTotalVal / s.total_equity_usd) * 100 : 0

  return (
    <div data-testid="overview-page" className="otl-stagger">
      {!data.demo_mode && warnings.length > 0 && (
        <div
          role="status"
          data-testid="overview-warnings-banner"
          className="otl-status-warn mt-4 px-4 py-3 rounded-lg text-[12.5px] flex flex-wrap items-start justify-between gap-3"
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle size={15} className="shrink-0 mt-0.5" />
            <div className="space-y-1 min-w-0">
              <div className="font-semibold">
                {locale === 'en'
                  ? 'Partial Sync Warning · Some balances or histories may be incomplete'
                  : '部分同步告警 · 以下平台存在权限受限或历史数据截断'}
              </div>
              <ul className="m-0 pl-4 list-disc space-y-0.5">
                {warnings.map(w => {
                  const name = locale === 'en' ? w.display_name : w.display_name_zh || w.display_name
                  const summary = locale === 'en' ? w.summary || w.summary_zh : w.summary_zh || w.summary
                  const extraDetails = w.warnings.filter(msg => msg && !summary.includes(msg))
                  return (
                    <li key={w.venue_id}>
                      <strong>{name}</strong>：{summary}
                      {extraDetails.length > 0 ? `（${extraDetails.join('；')}）` : ''}
                    </li>
                  )
                })}
              </ul>
            </div>
          </div>
          <button
            type="button"
            onClick={() => onNavigate('settings')}
            className="otl-btn h-7 px-2.5 shrink-0"
          >
            {locale === 'en' ? 'Manage Accounts →' : '查看账户详情 →'}
          </button>
        </div>
      )}

      {/* Flush 4-Column Horizontal Ledger Strip */}
      <section className="otl-ledger-strip otl-kpi-grid">
        <KpiCard
          testId="kpi-equity"
          label={t('kpi_total_equity')}
          badge={
            <span className="text-[12px] font-medium text-[var(--accent)]">
              {locale === 'en' ? 'Breakdown ↗' : '资产构成 ↗'}
            </span>
          }
          active={showEquity}
          onClick={() => {
            setShowAllLowLiquidity(false)
            setOpenModal(d => (d === 'equity' ? null : 'equity'))
          }}
          value={cur.money(s.total_equity_usd)}
          sub={
            <>
              <span className="block whitespace-nowrap" title={t('kpi_fiat_buys_hint')}>
                {t('kpi_fiat_buys')} <strong className="sensitive">{s.fiat_buy_usd == null ? '—' : cur.money(s.fiat_buy_usd)}</strong>
                {s.fiat_buy_incomplete && partialBuy}
              </span>
              <span className="whitespace-nowrap">
                {t('kpi_net_principal')} <span className="sensitive">{cur.money(s.net_principal_usd)}</span>
                {s.net_principal_incomplete && partialPrincipal}
              </span>
              {lowLiquidityTotal > 0 && (
                <span className="block text-[var(--warn)]">
                  {lowLiquidityLabel} <strong className="sensitive">{cur.money(lowLiquidityTotal)}</strong>
                </span>
              )}
            </>
          }
        />

        <KpiCard
          testId="kpi-whole-pnl"
          label={t(subtotal?.amount != null ? 'kpi_partial_pnl' : 'kpi_whole_pnl')}
          badge={
            <span className="text-[12px] font-medium text-[var(--accent)]">
              {t('kpi_reconcile_btn')} ↗
            </span>
          }
          active={showReconcile}
          onClick={() => setOpenModal(d => (d === 'reconcile' ? null : 'reconcile'))}
          value={pnlAmount == null ? '—' : cur.signedMoney(pnlAmount)}
          valueClass={pnlTone(pnlAmount ?? 0)}
          sub={
            <span>
              {subtotal ? (subtotal.count ? `${subtotal.count} / ${subtotal.total} ${t('principal_coverage_count')}` : t('kpi_partial_principal_hint')) : data.reconciliation.residual_verified === false ? t('kpi_history_incomplete') : Math.abs(data.reconciliation.residual_usd) < 0.01 ? (
                t('kpi_reconciled_zero')
              ) : (
                <span className="text-[var(--warn)] font-medium whitespace-nowrap">
                  {locale === 'en' ? 'Drift ' : '待核对差额 '}
                  <span data-testid="kpi-residual-drift" className="sensitive">
                    {cur.signedMoney(data.reconciliation.residual_usd)}
                  </span>
                </span>
              )}{' '}
              {!s.net_principal_incomplete && <>· <b className={`whitespace-nowrap ${pnlTone(s.whole_roi_pct)}`}>{fmtSignedPct(s.whole_roi_pct)}</b></>}
            </span>
          }
        />

        <KpiCard
          testId="kpi-futures-pnl"
          label={t('kpi_futures_pnl')}
          value={s.net_pnl_known === false ? t('lifecycle_unknown') : cur.signedMoney(s.futures_net_pnl_usd)}
          valueClass={s.net_pnl_known === false ? 'txt-flat' : pnlTone(s.futures_net_pnl_usd)}
          sub={
            <span>
              <span className="whitespace-nowrap">
                {s.trade_count} {locale === 'en' ? 'trades' : '笔交割'}
              </span>{' '}
              ·{' '}
              <span className="whitespace-nowrap">
                {t('kpi_winrate')} {s.trade_count > 0 && s.net_pnl_known !== false ? `${s.win_rate_pct.toFixed(1)}%` : '—'}
              </span>
            </span>
          }
        />

        <KpiCard
          testId="kpi-fee-relief"
          label={t('kpi_fee_saved')}
          value={s.total_fee_known === false ? t('lifecycle_unknown') : cur.signedMoney(s.total_rebate_usd + s.total_discount_saved_usd)}
          valueClass="txt-pos"
          sub={
            <span>
              <span className="whitespace-nowrap">
                {t('detail_relief_short')} {s.total_fee_known === false ? '—' : `${s.combined_relief_pct.toFixed(1)}%`}
              </span>{' '}
              ·{' '}
              <span className="whitespace-nowrap">
                {t('kpi_net_fee_paid')} <span className="sensitive">{s.total_fee_known === false ? t('lifecycle_unknown') : cur.signedMoney(-s.net_fee_usd)}</span>
              </span>
              {!!s.pending_rebate_usd && <span className="whitespace-nowrap"> · {t('rebate_estimated')} <span className="sensitive">{cur.money(s.pending_rebate_usd)}</span></span>}
            </span>
          }
        />
      </section>

      {/* Total Equity Breakdown Modal */}
      <FloatingModal
        open={showEquity}
        onClose={() => setOpenModal(null)}
        testId="equity-drawer"
        maxWidthClass="max-w-[860px]"
        title={locale === 'en' ? 'Total Equity Breakdown' : '总净资产构成明细'}
        subtitle={
          <span className="inline-flex items-center gap-3 flex-wrap">
            <span>
              {t('kpi_total_equity')}:{' '}
              <b className="text-[var(--fg)] sensitive">{cur.money(s.total_equity_usd)}</b>
            </span>
            <span>
              {t('kpi_net_principal')}:{' '}
              <b className="text-[var(--fg)] sensitive">{cur.money(s.net_principal_usd)}</b>{s.net_principal_incomplete && partialPrincipal}
            </span>
          </span>
        }
      >
        <div className="border-b border-[var(--border)] grid grid-cols-2 sm:grid-cols-4 divide-y sm:divide-y-0 sm:divide-x divide-[var(--border)] text-[12px]">
          {[
            {
              title: locale === 'en' ? 'Futures Margin Equity' : '合约保证金权益',
              val: futuresBucketVal,
              pct: futuresShare,
              color: 'var(--accent)',
            },
            {
              title: locale === 'en' ? 'Active Copy Pool' : '跟单池在途净值',
              val: copyActiveEq,
              pct: copyShare,
              color: 'var(--dot-okx)',
            },
            {
              title: locale === 'en' ? 'Equities & Tokens' : '股票与股票代币',
              val: stockEq,
              pct: stockShare,
              color: 'var(--dot-binance)',
            },
            {
              wallet: true,
              title: locale === 'en' ? 'Spot, Earn & Token Dust' : '现货、理财与空投尾仓',
              val: spotTotalVal,
              pct: spotShare,
              color: 'var(--ok)',
            },
          ].map(b => {
            const Tile = b.wallet ? 'button' : 'div'
            return (
              <Tile
                key={b.title}
                {...(b.wallet ? { type: 'button' as const, onClick: () => setOpenModal('wallet') } : {})}
                className={`px-6 py-4 flex flex-col gap-1.5 text-left ${
                  b.wallet ? 'cursor-pointer hover:bg-[var(--surface-hover)]' : ''
                }`}
              >
                <div className="text-[var(--fg-3)] truncate">
                  {b.title}
                  {b.wallet && <span aria-hidden="true"> ↗</span>}
                </div>
                <div className="text-[15px] font-semibold text-[var(--fg)] sensitive">{cur.money(b.val)}</div>
                <div className="flex items-center justify-between gap-2 mt-0.5">
                  <div className="h-1 flex-1 rounded-full bg-[var(--track)] overflow-hidden">
                    <div
                      className="otl-bar-fill h-full rounded-full"
                      style={{
                        width: `${showEquity ? Math.min(100, Math.max(0, b.pct)) : 0}%`,
                        background: b.color,
                      }}
                    />
                  </div>
                  <span className="text-[var(--fg-3)]">{b.pct.toFixed(1)}%</span>
                </div>
              </Tile>
            )
          })}
        </div>

        {lowLiquidityRows.length > 0 && (
          <section className="border-b border-[var(--border)] px-6 py-4 text-[12px]">
            <h3 className="text-[13px] font-semibold text-[var(--warn)]">
              {lowLiquidityLabel} <span className="sensitive">{cur.money(lowLiquidityTotal)}</span>
            </h3>
            <ul className="space-y-3 mt-2">
              {(showAllLowLiquidity ? lowLiquidityRows : lowLiquidityRows.slice(0, 3)).map(row => (
                <li key={`${row.venue_id}-${row.asset}-${row.spot_token_index ?? ''}`}>
                  <div>
                    {locale === 'en' ? row.venue_name : row.venue_name_zh || row.venue_name} ·{' '}
                    <span className="sensitive">{cur.money(row.market_value_usd ?? 0)}</span>
                  </div>
                  <SpotMarketDetail asset={row.asset} market={row.spot_market!} />
                </li>
              ))}
            </ul>
            {lowLiquidityRows.length > 3 && (
              <button type="button" aria-expanded={showAllLowLiquidity}
                onClick={() => setShowAllLowLiquidity(open => !open)}
                className="mt-3 text-[var(--accent)] hover:underline">
                {showAllLowLiquidity
                  ? (locale === 'en' ? 'Show fewer holdings' : '收起明细')
                  : (locale === 'en' ? `Show ${lowLiquidityRows.length - 3} more holdings` : `查看其余 ${lowLiquidityRows.length - 3} 项`)}
              </button>
            )}
          </section>
        )}
        {principalHelp}
        <div className="overflow-x-auto">
          <table className="otl-table otl-modal-table">
            <thead>
              <tr>
                <th>{t('th_venue')}</th>
                <th className="text-right">
                  {locale === 'en' ? `Live Equity (${cur.code})` : `实时总资产 (${cur.code})`}
                </th>
                <th className="text-right">{locale === 'en' ? 'Share' : '资产占比'}</th>
                <th className="text-right">{locale === 'en' ? 'Available Margin' : '可用保证金'}</th>
                <th className="text-right" title={t('kpi_fiat_buys_hint')}>{t('kpi_fiat_buys')}</th>
                <th className="text-right">{t('kpi_net_principal')}</th>
                <th className="text-right">{t('kpi_whole_pnl')}</th>
              </tr>
            </thead>
            <tbody>
              {sortedExchanges.map(ex => {
                const pct = (Math.max(0, ex.equity_usd) / totalExEquity) * 100
                return (
                  <tr key={ex.venue_id}>
                    <td>
                      <div className="inline-flex items-center gap-2">
                        <VenueBadge
                          venueId={ex.venue_id}
                          name={locale === 'en' ? ex.display_name : ex.display_name_zh || ex.display_name}
                        />
                        {ex.health_status === 'archived' && (
                          <span className="text-[12px] text-[var(--fg-3)] whitespace-nowrap">
                            · {locale === 'en' ? 'Archived' : '已封存'}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="text-right font-semibold whitespace-nowrap sensitive">
                      {cur.plainMoney(ex.equity_usd)}
                    </td>
                    <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                      {pct.toFixed(1)}%
                    </td>
                    <td className="text-right whitespace-nowrap text-[var(--fg-2)] sensitive">
                      {cur.plainMoney(ex.available_margin_usd)}
                    </td>
                    <td className="text-right whitespace-nowrap text-[var(--fg-2)] sensitive">
                      {ex.fiat_buy_usd == null ? '—' : cur.plainMoney(ex.fiat_buy_usd)}
                      {ex.fiat_buy_incomplete && partialBuy}
                    </td>
                    <td className="text-right whitespace-nowrap text-[var(--fg-2)] sensitive">
                      {cur.plainMoney(ex.net_principal_usd)}
                      {ex.net_principal_incomplete && (ex.net_principal_basis
                        ? coverageNote(t(basisLabels[ex.net_principal_basis]))
                        : coverageNote(t('principal_partial_records')))}
                    </td>
                    <td className={`text-right font-semibold whitespace-nowrap sensitive ${pnlTone(ex.net_pnl_usd)}`}>
                      {ex.net_principal_incomplete ? '—' : cur.signedPlainMoney(ex.net_pnl_usd)}
                    </td>
                  </tr>
                )
              })}
              <tr className="bg-[var(--surface-2)] font-semibold">
                <td>{locale === 'en' ? 'Total' : '全账户合计'}</td>
                <td className="text-right whitespace-nowrap sensitive">{cur.plainMoney(s.total_equity_usd)}</td>
                <td className="text-right whitespace-nowrap">100.0%</td>
                <td className="text-right whitespace-nowrap sensitive">{cur.plainMoney(totalAvailableMargin)}</td>
                <td className="text-right whitespace-nowrap sensitive">{s.fiat_buy_usd == null ? '—' : cur.plainMoney(s.fiat_buy_usd)}{s.fiat_buy_incomplete && partialBuy}</td>
                <td className="text-right whitespace-nowrap sensitive">{cur.plainMoney(s.net_principal_usd)}{s.net_principal_incomplete && partialPrincipal}</td>
                <td className={`text-right whitespace-nowrap sensitive ${pnlTone(s.whole_net_pnl_usd)}`}>
                  {s.net_principal_incomplete ? '—' : cur.signedPlainMoney(s.whole_net_pnl_usd)}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </FloatingModal>

      {/* Closed-Loop Reconciliation Modal */}
      <FloatingModal
        open={showReconcile}
        onClose={() => setOpenModal(null)}
        testId="reconcile-drawer"
        maxWidthClass="max-w-[820px]"
        title={t('ov_reconcile_title')}
        subtitle={t('ov_reconcile_sub')}
      >
        <div className="px-6 py-3 bg-[var(--surface-2)] border-b border-[var(--border)] flex items-center gap-5 text-[12.5px] text-[var(--fg-2)] flex-wrap">
          <span>
            {t('kpi_net_principal')}:{' '}
            <b className="text-[var(--fg)] sensitive">{cur.money(data.reconciliation.net_principal_usd)}</b>{s.net_principal_incomplete && partialPrincipal}
          </span>
          <span>
            {t('kpi_total_equity')}:{' '}
            <b className="text-[var(--fg)] sensitive">{cur.money(data.reconciliation.total_equity_usd)}</b>
          </span>
          <span>
            {t('kpi_whole_pnl')}:{' '}
            <b className={`sensitive ${pnlTone(data.reconciliation.net_pnl_usd)}`}>
              {s.net_principal_incomplete ? '—' : cur.signedMoney(data.reconciliation.net_pnl_usd)}
            </b>
          </span>
        </div>
        {principalHelp}
        <div className="overflow-x-auto">
          <table className="otl-table otl-modal-table">
            <thead>
              <tr>
                <th>{t('th_item')}</th>
                <th>{t('th_detail')}</th>
                <th className="text-right">
                  {locale === 'en' ? `Net Contribution (${cur.code})` : `净贡献 (${cur.code})`}
                </th>
              </tr>
            </thead>
            <tbody>
              {data.reconciliation.items.map(item => (
                <tr key={item.key}>
                  <td className="font-medium whitespace-nowrap">
                    {locale === 'en' ? item.label : item.label_zh || item.label}
                  </td>
                  <td className="text-[var(--fg-2)] sensitive">
                    {cur.convertText(locale === 'en' ? item.detail : item.detail_zh || item.detail)}
                  </td>
                  <td className={`text-right font-semibold whitespace-nowrap sensitive ${pnlTone(item.amount_usd)}`}>
                    {cur.signedPlainMoney(item.amount_usd)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </FloatingModal>

      <OverviewAllocation
        data={data}
        totalExEquity={totalExEquity}
        totalAvailableMargin={totalAvailableMargin}
        enableWatcherTab={enableWatcherTab}
        onNavigate={onNavigate}
      />
      <OverviewHoldings
        data={data}
        spotTotalVal={spotTotalVal}
        onInspectSymbol={onInspectSymbol}
        showWallet={openModal === 'wallet'}
        setWalletOpen={open => setOpenModal(open ? 'wallet' : null)}
        openStockLedger={enableStockTab ? () => onNavigate('extensions', 'stock') : undefined}
      />
    </div>
  )
})
