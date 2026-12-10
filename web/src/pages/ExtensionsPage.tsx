import { useEffect, useState } from 'react'
import { StockActivityChange, StockActivityTime } from '../components/StockActivity'
import { InstrumentMark } from '../components/InstrumentMark'
import { CopyLedger } from '../components/CopyLedger'
import { KpiCard } from '../components/KpiCard'
import { PublicCopyWatcherPanel } from '../components/PublicCopyWatcherPanel'
import { UnderlineTabs } from '../components/UnderlineTabs'
import { VenueBadge } from '../components/VenueBadge'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { feeRateApplies, holdingKey, marketLabel, stockPrice, stockPnl } from '../lib/stockDisplay'
import { fmtUsd, pnlTone } from '../lib/format'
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
        <CopyLedger copy={data.extensions.copy_trading} />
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
