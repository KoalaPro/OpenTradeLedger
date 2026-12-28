import { holdingKey, stockPnl, stockPrice, stockValue } from '../lib/stockDisplay'
import { memo, useState } from 'react'
import { HoldingDetails } from './HoldingDetails'
import { InstrumentMark, StockMark } from './InstrumentMark'
import { UnderlineTabs } from './UnderlineTabs'
import { VenueBadge } from './VenueBadge'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { fmtContractQty, fmtPositionRoi, fmtPrice, pnlTone } from '../lib/format'
import type { DashboardData, SpotHolding } from '../lib/types'

type StockHoldingItem = DashboardData['extensions']['stocks']['holdings'][number]

export const OverviewHoldings = memo(function OverviewHoldings({
  data, onInspectSymbol, spotTotalVal, showWallet, setWalletOpen, openStockLedger,
}: {
  data: DashboardData
  onInspectSymbol?: (venueId: string, symbol: string, venueName?: string) => void
  spotTotalVal: number
  showWallet: boolean
  setWalletOpen: (open: boolean) => void
  openStockLedger?: () => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const SymbolAction = onInspectSymbol ? 'button' : 'span'
  const [stockSelection, setSelectedStock] = useState<StockHoldingItem | null>(null)
  const [spotSelection, setSelectedSpot] = useState<SpotHolding | null>(null)
  const [holdingTab, setHoldingTab] = useState<'all' | 'futures' | 'stocks' | 'spot'>('all')
  const s = data.summary
  const futuresList = data.open_positions || []
  const stockList = data.extensions?.stocks?.holdings || []
  const spotList = data.spot_holdings || []
  const wallets = data.spot_wallet_balances ?? spotList
  const totalHoldingsCount = futuresList.length + stockList.length + spotList.length
  const activeCategoriesCount =
    (futuresList.length > 0 ? 1 : 0) + (stockList.length > 0 ? 1 : 0) + (spotList.length > 0 ? 1 : 0)
  const selectedCount = {
    all: totalHoldingsCount,
    futures: futuresList.length,
    stocks: stockList.length,
    spot: spotList.length,
  }[holdingTab]
  if (holdingTab !== 'all' && selectedCount === 0) setHoldingTab('all')

  const showFutures = holdingTab === 'all' || holdingTab === 'futures'
  const showStocks = holdingTab === 'all' || holdingTab === 'stocks'
  const showSpot = holdingTab === 'all' || holdingTab === 'spot'
  const holdingFilterOptions = (
    [
      ['all', locale === 'en' ? 'All' : '全部', true],
      ['futures', locale === 'en' ? 'Futures' : '合约', futuresList.length > 0],
      ['stocks', locale === 'en' ? 'Equities' : '股票', stockList.length > 0],
      ['spot', locale === 'en' ? 'Spot' : '现货', spotList.length > 0],
    ] as const
  )
    .filter(([, , visible]) => visible)
    .map(([value, label]) => ({ value, label }))

  return (
    <>
      {/* Flush Unified Open Holdings */}
      <section data-testid="overview-holdings" className="py-6 space-y-3">
        <div className="px-5 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-baseline gap-2.5 py-2">
            <h2 className="t-h2">{t('ov_open_positions')}</h2>
            <span className="text-[12px] text-[var(--fg-3)]">{totalHoldingsCount}</span>
          </div>

          <div className="flex items-center flex-wrap gap-5">
            {activeCategoriesCount > 1 && (
              <UnderlineTabs
                value={holdingTab}
                onChange={setHoldingTab}
                options={holdingFilterOptions}
              />
            )}
            {(spotTotalVal > 0 || wallets.length > 0) && (
              <button
                type="button"
                className="text-[12.5px] font-medium text-[var(--accent)] hover:underline cursor-pointer py-2"
                onClick={() => setWalletOpen(true)}
              >
                {locale === 'en' ? 'Wallet Balances' : '钱包明细'}
              </button>
            )}
          </div>
        </div>

        {totalHoldingsCount === 0 ? (
          <div className="py-10 text-center text-[13px] text-[var(--fg-3)]">{t('ov_no_open_positions')}</div>
        ) : (
          <div key={holdingTab} className="otl-panel-swap overflow-x-auto">
            <table className="otl-table">
              <thead>
                <tr>
                  <th>{t('th_symbol')}</th>
                  <th>{t('th_venue')}</th>
                  <th>{locale === 'en' ? 'Type / Side' : '类型 / 方向'}</th>
                  <th className="text-right">{locale === 'en' ? 'Size / Value' : '持仓规模 / 市值'}</th>
                  <th className="text-right">{locale === 'en' ? 'Cost / Live Price' : '均价 / 现价'}</th>
                  <th className="text-right">{locale === 'en' ? 'PnL / Weight' : '盈亏 / 占比'}</th>
                </tr>
              </thead>
              <tbody>
                {showFutures &&
                  futuresList.map(pos => (
                    <tr
                      key={`fut-${pos.venue_id}-${pos.symbol}-${pos.side}`}
                      className={onInspectSymbol ? 'clickable' : undefined}
                      onClick={() =>
                        onInspectSymbol?.(
                          pos.venue_id,
                          pos.symbol,
                          locale === 'en' ? pos.venue_name : pos.venue_name_zh || pos.venue_name,
                        )
                      }
                    >
                      <td className="whitespace-nowrap">
                        <SymbolAction
                          {...(onInspectSymbol ? { type: 'button' as const, 'aria-haspopup': 'dialog' as const } : {})}
                          className="inline-flex items-center gap-2 font-semibold"
                        >
                          <InstrumentMark instrument={pos.symbol} exchange={pos.venue_id.toUpperCase()} />
                          {pos.symbol}
                        </SymbolAction>
                      </td>
                      <td>
                        <VenueBadge
                          venueId={pos.venue_id}
                          name={locale === 'en' ? pos.venue_name : pos.venue_name_zh || pos.venue_name}
                        />
                      </td>
                      <td className="whitespace-nowrap">
                        <span className={`font-semibold ${pos.side === 'LONG' ? 'txt-pos' : 'txt-neg'}`}>
                          {pos.side === 'LONG' ? t('side_long') : t('side_short')} {pos.leverage}x
                        </span>
                      </td>
                      <td className="text-right whitespace-nowrap sensitive">
                        {pos.contract_count != null ? fmtContractQty(pos, locale) : pos.qty} ({pos.notional_usd == null ? '—' : cur.money(pos.notional_usd, 0)})
                      </td>
                      <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                        <span className="sensitive">{fmtPrice(pos.entry_price)}</span> → {fmtPrice(pos.mark_price)}
                      </td>
                      <td className={`text-right font-semibold whitespace-nowrap sensitive ${pnlTone(pos.unrealized_pnl_usd)}`}>
                        {cur.signedMoney(pos.unrealized_pnl_usd)}{fmtPositionRoi(pos.unrealized_roi_pct)}
                      </td>
                    </tr>
                  ))}

                {showStocks &&
                  stockList.map(h => (
                    <tr
                      key={holdingKey(h)}
                      className="clickable"
                      onClick={() => setSelectedStock(h)}
                    >
                      <td className="whitespace-nowrap">
                        <button type="button" aria-haspopup="dialog" className="inline-flex items-center gap-2 font-semibold">
                          <StockMark holding={h} />
                          {h.symbol}
                        </button>
                      </td>
                      <td>
                        <VenueBadge
                          venueId={h.venue_id}
                          name={locale === 'en' ? h.venue_name : h.venue_name_zh || h.venue_name}
                        />
                      </td>
                      <td className="whitespace-nowrap text-[var(--fg-2)]">
                        {locale === 'en' ? h.channel : h.channel_zh}{h.position_source === 'reconstructed' && (locale === 'en' ? ' · Estimated' : ' · 推算持仓')}
                      </td>
                      <td className="text-right whitespace-nowrap sensitive">
                        {h.shares} ({stockValue(h, cur.money)})
                      </td>
                      <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                        <span className="sensitive">{stockPrice(h, 'avg_cost')}</span> → {stockPrice(h, 'current_price')}
                      </td>
                      <td className={`text-right font-semibold whitespace-nowrap sensitive ${pnlTone(h.pnl_usd ?? h.pnl_native ?? 0)}`}>
                        {stockPnl(h, cur.signedMoney)}
                      </td>
                    </tr>
                  ))}

                {showSpot &&
                  spotList.map(sp => {
                    const weightPct = s.total_equity_usd > 0 ? (sp.market_value_usd / s.total_equity_usd) * 100 : 0
                    return (
                      <tr
                        key={`spot-${sp.venue_id}-${sp.asset}-${sp.spot_token_index ?? ''}`}
                        className="clickable"
                        onClick={() => setSelectedSpot(sp)}
                      >
                        <td className="whitespace-nowrap">
                          <button type="button" aria-haspopup="dialog" className="inline-flex items-center gap-2 font-semibold">
                            <InstrumentMark instrument={`${sp.asset}_USDT`} exchange={sp.venue_id.toUpperCase()} />
                            {sp.asset}
                          </button>
                        </td>
                        <td>
                          <VenueBadge
                            venueId={sp.venue_id}
                            name={locale === 'en' ? sp.venue_name : sp.venue_name_zh || sp.venue_name}
                          />
                        </td>
                        <td className="whitespace-nowrap text-[var(--fg-2)]">
                          {locale === 'en' ? 'Spot' : '现货'}
                        </td>
                        <td className="text-right whitespace-nowrap sensitive">
                          {sp.qty} ({cur.money(sp.market_value_usd)})
                        </td>
                        <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                          {sp.price_usd > 0 ? fmtPrice(sp.price_usd) : '—'}
                        </td>
                        <td className="text-right whitespace-nowrap text-[var(--fg-2)]">
                          {locale === 'en' ? `${weightPct.toFixed(1)}% weight` : `占比 ${weightPct.toFixed(1)}%`}
                        </td>
                      </tr>
                    )
                  })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <HoldingDetails
        data={data}
        stockSelection={stockSelection}
        spotSelection={spotSelection}
        showWallet={showWallet}
        spotTotalVal={spotTotalVal}
        closeStock={() => setSelectedStock(null)}
        closeSpot={() => {
          setSelectedSpot(null)
          setWalletOpen(false)
        }}
        openStockLedger={openStockLedger}
      />
    </>
  )
})
