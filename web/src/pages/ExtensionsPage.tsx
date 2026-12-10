import { useEffect, useState } from 'react'
import { StockActivityChange, StockActivityTime } from '../components/StockActivity'
import { InstrumentMark } from '../components/InstrumentMark'
import { CopyAccountRecords } from '../components/CopyAccountRecords'
import { KpiCard } from '../components/KpiCard'
import { PublicCopyWatcherPanel } from '../components/PublicCopyWatcherPanel'
import { UnderlineTabs } from '../components/UnderlineTabs'
import { VenueBadge } from '../components/VenueBadge'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { feeRateApplies, holdingKey, marketLabel, stockPrice, stockPnl } from '../lib/stockDisplay'
import { fmtSignedPct, fmtUsd, pnlTone } from '../lib/format'
import type { DashboardData, ExtensionSubTab } from '../lib/types'

export function ExtensionsPage({
  data,
  enableWatcher = true,
  enableCopy,
  enableStocks,
  requestedTab,
  onTabChange,
  onGoSettings,
}: {
  data: DashboardData
  enableWatcher?: boolean
  enableCopy: boolean
  enableStocks: boolean
  requestedTab?: ExtensionSubTab
  onTabChange?: (tab: ExtensionSubTab) => void
  onInspectSymbol?: (venueId: string, symbol: string, venueName?: string) => void
  onGoSettings?: () => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const vName = (en: string, zh?: string) => (locale === 'en' ? en : zh || en)

  const pickFallbackTab = (): ExtensionSubTab => {
    if (enableWatcher) return 'watcher'
    if (enableCopy) return 'copy'
    return 'stock'
  }

  const resolveInitialTab = (req?: ExtensionSubTab): ExtensionSubTab => {
    if (req === 'watcher' && enableWatcher) return 'watcher'
    if (req === 'copy' && enableCopy) return 'copy'
    if (req === 'stock' && enableStocks) return 'stock'
    return pickFallbackTab()
  }

  const [subTab, setSubTab] = useState<ExtensionSubTab>(() => resolveInitialTab(requestedTab))

  useEffect(() => {
    if (requestedTab) {
      setSubTab(resolveInitialTab(requestedTab))
    }
  }, [requestedTab, enableWatcher, enableCopy, enableStocks])

  const activeTab: ExtensionSubTab =
    (subTab === 'watcher' && enableWatcher) ||
    (subTab === 'copy' && enableCopy) ||
    (subTab === 'stock' && enableStocks)
      ? subTab
      : pickFallbackTab()

  const handleSelectTab = (next: ExtensionSubTab) => {
    setSubTab(next)
    onTabChange?.(next)
  }

  const cp = data.extensions.copy_trading
  type CopyAmount = 'invested_usd' | 'equity_usd' | 'book_pnl_usd' | 'rebate_usd' | 'combined_pnl_usd'
  function copyAmount(total: number | null, field: CopyAmount) {
    if (total != null) return { value: total, coverage: null }
    const known = cp.platforms.filter(p => p[field] != null)
    if (!known.length) return { value: null, coverage: null }
    const names = known.map(p => vName(p.venue_name, p.venue_name_zh)).join(locale === 'en' ? ', ' : '、')
    const coverage = <>{t('cp_known_subtotal')} · {known.length}/{cp.platforms.length} · <span className="sensitive">{names}</span></>
    return { value: known.reduce((sum, p) => sum + p[field]!, 0), coverage }
  }
  const invested = copyAmount(cp.total_invested_usd, 'invested_usd')
  const equity = copyAmount(cp.active_equity_usd, 'equity_usd')
  const rebate = copyAmount(cp.rebate_total_usd, 'rebate_usd')
  const showBookPnl = cp.combined_pnl_usd == null && cp.platforms.some(p => p.rebate_usd == null)
  const pnlField = showBookPnl ? 'book_pnl_usd' : 'combined_pnl_usd'
  const pnl = copyAmount(showBookPnl ? cp.book_pnl_usd : cp.combined_pnl_usd, pnlField)
  const st = data.extensions.stocks
  const activeFeeRates = st.venue_fee_rates
    .filter(vr => st.holdings.some(h => feeRateApplies(vr, h)))
    .map(vr => {
      const rawSummary = locale === 'en' ? vr.summary : vr.summary_zh || vr.summary
      const dispVenue = vName(vr.venue_name, vr.venue_name_zh)
      const cleaned = rawSummary
        .replace(new RegExp(`^${vr.venue_name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*`, 'i'), '')
        .replace(new RegExp(`^${dispVenue.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*`, 'i'), '')
        .replace(new RegExp(`^${vr.venue_id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*`, 'i'), '')
        .trim()
      return { ...vr, dispVenue, cleanedSummary: cleaned || rawSummary }
    })
  const activeRateHero = (() => {
    if (!activeFeeRates.length) return '—'
    const pcts = activeFeeRates
      .flatMap(r => Array.from(r.cleanedSummary.matchAll(/(\d+(?:\.\d+)?)%/g)).map(m => Number(m[1])))
      .filter(n => Number.isFinite(n))
    if (!pcts.length) return activeFeeRates[0].cleanedSummary
    const lo = Math.min(...pcts)
    const hi = Math.max(...pcts)
    return lo === hi ? `${lo}%` : `${lo}% ~ ${hi}%`
  })()

  return (
    <div data-testid="extensions-page" className="otl-stagger">
      <div className="pt-1 px-5 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3">
        <UnderlineTabs
          value={activeTab}
          onChange={handleSelectTab}
          options={[
            ...(enableWatcher ? [{ value: 'watcher' as const, label: t('ext_watcher_tab'), testId: 'ext-tab-watcher' }] : []),
            ...(enableCopy ? [{ value: 'copy' as const, label: t('ext_copy_tab'), testId: 'ext-tab-copy' }] : []),
            ...(enableStocks ? [{ value: 'stock' as const, label: t('ext_stock_tab'), testId: 'ext-tab-stock' }] : []),
          ]}
        />
        <span className="text-[12px] text-[var(--fg-3)] py-2">{t('ext_toggle_hint')}</span>
      </div>

      {activeTab === 'watcher' && enableWatcher && (
        <PublicCopyWatcherPanel onGoConfigureBark={onGoSettings} />
      )}

      {activeTab === 'copy' && enableCopy && (
        <div key="copy" data-testid="copy-module-view" className="otl-panel-swap">
          <section className="otl-ledger-strip otl-kpi-grid">
            <KpiCard label={t('cp_invested')} value={invested.value == null ? '—' : cur.money(invested.value)}
              sub={invested.coverage || (invested.value == null && t('cp_flows_only'))} />
            <KpiCard label={t('cp_active_eq')} value={equity.value == null ? '—' : cur.money(equity.value)}
              sub={<span data-testid="copy-book-pnl-sub" className="sensitive">
                {equity.coverage || (cp.book_pnl_usd != null ? cur.signedMoney(cp.book_pnl_usd) : equity.value == null && t('cp_flows_only'))}
              </span>} />
            <KpiCard label={t('cp_rebates')} value={rebate.value == null ? t('cp_unverified') : cur.signedMoney(rebate.value)}
              valueClass={pnlTone(rebate.value ?? 0)} sub={rebate.coverage} />
            <KpiCard label={t(showBookPnl ? 'cp_book_pnl' : 'cp_combined')}
              value={pnl.value == null ? '—' : cur.signedMoney(pnl.value)} valueClass={pnlTone(pnl.value ?? 0)}
              sub={pnl.coverage || (pnl.value == null ? t('cp_flows_only') : showBookPnl
                ? t('cp_rebate_unverified') : cp.combined_roi_pct != null && fmtSignedPct(cp.combined_roi_pct))} />
          </section>

          <section className="grid grid-cols-1 lg:grid-cols-2 border-b border-[var(--border)]">
            <div className="py-6 lg:pr-6 lg:border-r border-[var(--border)] space-y-3">
              <h2 className="t-h2 px-5">{t('cp_transfers')}</h2>
              <div className="overflow-x-auto">
                <table className="otl-table">
                  <thead>
                    <tr>
                      <th>{t('th_venue')}</th>
                      <th>{t('th_time')}</th>
                      <th>{t('th_direction')}</th>
                      <th className="text-right">
                        {locale === 'en' ? 'Amount' : '金额'}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {!cp.transfers.length && <tr><td colSpan={4}>{t('cp_no_transfers')}</td></tr>}
                    {cp.transfers.map((tr, i) => (
                      <tr key={i}>
                        <td>
                          <VenueBadge venueId={tr.venue_id} name={vName(tr.venue_name, tr.venue_name_zh)} />
                        </td>
                        <td className="whitespace-nowrap text-[var(--fg-2)]">{tr.time_str}</td>
                        <td>{locale === 'en' ? tr.direction : tr.direction_zh || tr.direction}</td>
                        <td className="text-right font-semibold whitespace-nowrap sensitive">
                          {tr.native_amount != null
                            ? `${tr.native_amount.startsWith('-') ? '' : '+'}${tr.native_amount} ${tr.currency}`
                            : tr.amount_usd == null ? '—' : cur.money(tr.amount_usd)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            <div className="py-6 lg:pl-6 border-t lg:border-t-0 border-[var(--border)] space-y-3">
              <h2 className="t-h2 px-5">{t('cp_platforms')}</h2>
              <div className="overflow-x-auto">
                <table className="otl-table">
                  <thead>
                    <tr>
                      <th>{t('th_venue')}</th>
                      <th className="text-right">{t('cp_invested')}</th>
                      <th className="text-right">{t('cp_active_eq')}</th>
                      <th className="text-right">{t('cp_rebates')}</th>
                      <th className="text-right">{t(showBookPnl ? 'cp_book_pnl' : 'th_net_pnl')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {cp.platforms.map(p => (
                      <tr key={p.venue_id}>
                        <td className="whitespace-nowrap">
                          <VenueBadge venueId={p.venue_id} name={vName(p.venue_name, p.venue_name_zh)} />
                        </td>
                        <td className="text-right whitespace-nowrap sensitive">{p.invested_usd == null ? '—' : cur.money(p.invested_usd)}</td>
                        <td className="text-right whitespace-nowrap sensitive">{p.equity_usd == null ? '—' : cur.money(p.equity_usd)}</td>
                        <td className={`text-right whitespace-nowrap sensitive ${pnlTone(p.rebate_usd ?? 0)}`}>
                          {p.rebate_usd == null ? t('cp_unverified') : `${cur.signedMoney(p.rebate_usd)} (${p.rebate_count})`}
                        </td>
                        <td className={`text-right font-semibold whitespace-nowrap sensitive ${pnlTone(p[pnlField] ?? 0)}`}>
                          {p[pnlField] != null ? cur.signedMoney(p[pnlField]) : p.status === 'WALLET_ONLY' ? '—' : t('cp_flows_only')}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </section>

          {cp.platforms.map(p => p.account_activity && (p.account_activity.funding.length > 0 || p.account_activity.receipts.length > 0) && (
            <CopyAccountRecords key={p.venue_id} name={vName(p.venue_name, p.venue_name_zh)} activity={p.account_activity} />
          ))}

          <section data-testid="copy-rebates-fullwidth" className="py-6 space-y-3">
            <h2 className="t-h2 px-5 pb-2 border-b border-[var(--border)]">{t('cp_rebate_stream')}</h2>
            <div className="overflow-x-auto">
              <table className="otl-table">
                <thead>
                  <tr>
                    <th>{t('th_venue')}</th>
                    <th>{t('th_time')}</th>
                    <th>{t('th_dest')}</th>
                    <th className="text-right">{t('th_est_fee')}</th>
                    <th className="text-right">{t('th_real_rebate')}</th>
                  </tr>
                </thead>
                <tbody>
                  {!cp.rebates.length && <tr><td colSpan={5}>{t('cp_no_rebates')}</td></tr>}
                  {cp.rebates.map((rb, i) => (
                    <tr key={i}>
                      <td>
                        <VenueBadge venueId={rb.venue_id} name={vName(rb.venue_name, rb.venue_name_zh)} />
                      </td>
                      <td className="whitespace-nowrap text-[var(--fg-2)]">{rb.time_str}</td>
                      <td className="text-[var(--fg-2)]">
                        {locale === 'en' ? rb.destination : rb.destination_zh || rb.destination}
                      </td>
                      <td className="text-right whitespace-nowrap text-[var(--fg-3)] sensitive">
                        ~{cur.money(rb.est_gross_fee_usd, 3)}
                      </td>
                      <td className="text-right font-semibold whitespace-nowrap txt-pos sensitive">
                        +{cur.money(rb.rebate_usd, 4)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}

      {activeTab === 'stock' && enableStocks && (
        <div key="stock" data-testid="stock-module-view" className="otl-panel-swap otl-stock-module">
          <section className="otl-ledger-strip otl-kpi-grid">
            <KpiCard label={t('st_equity')} value={cur.money(st.equity_usd)} />
            <KpiCard
              label={t('st_pnl')}
              value={cur.signedMoney(st.unrealized_pnl_usd)}
              valueClass={pnlTone(st.unrealized_pnl_usd)}
            />
            <KpiCard
              label={locale === 'en' ? 'Holding Venue Fee' : '持仓平台手续费'}
              value={activeRateHero}
              sensitive={false}
              sub={
                activeFeeRates.length > 0 ? (
                  <span>
                    {activeFeeRates.map((vr, idx) => (
                      <span key={vr.venue_id}>
                        {idx > 0 ? ' · ' : ''}
                        {vr.dispVenue} {vr.cleanedSummary}
                      </span>
                    ))}
                  </span>
                ) : (
                  <span>
                    {st.holdings.length ? (locale === 'en' ? 'Fee schedule unavailable' : '暂无适用费率') : (locale === 'en' ? 'No active equity holdings' : '暂无正股 / 代币持仓')}
                  </span>
                )
              }
            />
            <KpiCard
              label={t('st_fee')}
              value={cur.money(st.non_perp_fees_usd, 4)}
              sub={st.non_perp_fee_unconverted && Object.entries(st.non_perp_fee_unconverted).map(([ccy, fee]) => (
                <span key={ccy} className="block sensitive">{locale === 'en' ? 'Unconverted' : '另有未折算费用'} {fee} {ccy}</span>
              ))}
            />
          </section>

          <section className="otl-stock-panels">
            <div className="otl-stock-holdings-pane py-6 space-y-3">
              <h2 className="t-h2 px-5">{t('st_holdings')}</h2>
              {st.holdings.length === 0 ? (
                <div className="py-10 text-center text-[13px] text-[var(--fg-3)]">{t('st_empty_holdings')}</div>
              ) : (
                <div className="otl-stock-holdings-scroll">
                  <table className="otl-table otl-stock-holdings-table">
                    <thead>
                      <tr>
                        <th>{t('th_symbol')}</th>
                        <th>{t('th_venue')}</th>
                        <th className="text-right">{t('th_qty')}</th>
                        <th className="text-right">{t('th_entry_mark')}</th>
                        <th className="text-right">{t('th_upnl')}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {st.holdings.map(h => (
                        <tr key={holdingKey(h)}>
                          <td className="whitespace-nowrap">
                            <div className="inline-flex items-center gap-2 font-semibold">
                              <InstrumentMark instrument={h.symbol} exchange={h.stock_market && h.stock_market !== 'US' ? undefined : 'US'} stock />
                              {h.symbol}
                            </div>
                            <div className="pl-7 text-[12px] text-[var(--fg-3)]">
                              {locale === 'en' ? h.channel : h.channel_zh}
                              {h.position_source === 'reconstructed' && (locale === 'en' ? ' · Estimated' : ' · 推算持仓')}
                            </div>
                          </td>
                          <td>
                            <VenueBadge venueId={h.venue_id} name={vName(h.venue_name, h.venue_name_zh)} />
                          </td>
                          <td className="text-right whitespace-nowrap"><small className="otl-holding-label">{t('th_qty')}</small><span className="sensitive">{h.shares}</span></td>
                          <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                            <small className="otl-holding-label">{t('th_entry_mark')}</small>
                            <span className="sensitive">{stockPrice(h, 'avg_cost', fmtUsd)}</span> → {stockPrice(h, 'current_price', fmtUsd)}
                          </td>
                          <td className={`text-right font-semibold whitespace-nowrap ${pnlTone(h.pnl_usd ?? h.pnl_native ?? 0)}`}>
                            <small className="otl-holding-label">{t('th_upnl')}</small><span className="sensitive">{stockPnl(h, cur.signedMoney)}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            <div className="otl-stock-cash-pane py-6 space-y-3">
              <h2 className="t-h2 px-5">{t('st_cash')}</h2>
              <div className="otl-stock-cash-scroll">
                <table className="otl-table otl-stock-cash-table">
                  <thead>
                    <tr>
                      <th>{t('th_time')}</th>
                      <th>{t('th_venue')}</th>
                      <th>{t('th_symbol')}</th>
                      <th className="text-right">{t('th_change')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {st.cash_ledger.length === 0 && (
                      <tr>
                        <td colSpan={4} className="text-center text-[var(--fg-2)]">{t('st_empty_cash')}</td>
                      </tr>
                    )}
                    {st.cash_ledger.map((tx, i) => (
                      <tr key={tx.flow_id ? JSON.stringify([tx.venue_id, tx.flow_id]) : i}>
                        <td className="whitespace-nowrap text-[var(--fg-2)]"><StockActivityTime tx={tx} /></td>
                        <td>
                          <VenueBadge venueId={tx.venue_id} name={vName(tx.venue_name, tx.venue_name_zh)} />
                        </td>
                        <td className="font-medium whitespace-nowrap">
                          {tx.symbol}{tx.stock_market && <small className="ml-1 text-[var(--fg-2)]">{marketLabel(tx.stock_market, locale)}</small>}
                          <div className="text-xs text-[var(--fg-2)]">{vName(tx.type, tx.type_zh)}</div>
                        </td>
                        <td className="text-right font-semibold whitespace-nowrap sensitive">
                          <StockActivityChange tx={tx} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </section>
        </div>
      )}
    </div>
  )
}
