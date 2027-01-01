import { VenueBadge } from './VenueBadge'
import { belongsToHolding, feeRateApplies, holdingKey, stockPnl, stockPrice, stockValue } from '../lib/stockDisplay'
import { FloatingModal } from './FloatingModal'
import { StockActivityChange, StockActivityTime } from './StockActivity'
import { SpotMarketDetail } from './SpotMarketDetail'
import { SpotWalletTable, formatWalletType } from './SpotWalletTable'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { fmtPrice, pnlTone } from '../lib/format'
import type { DashboardData, SpotHolding } from '../lib/types'

type StockHoldingItem = DashboardData['extensions']['stocks']['holdings'][number]

export function HoldingDetails({
  data, stockSelection, spotSelection, showWallet, spotTotalVal, closeStock, closeSpot, openStockLedger,
}: {
  data: DashboardData
  stockSelection: StockHoldingItem | null
  spotSelection: SpotHolding | null
  showWallet: boolean
  spotTotalVal: number
  closeStock: () => void
  closeSpot: () => void
  openStockLedger?: () => void
}) {
  const { locale, t } = useI18n()
  const cur = useCurrency()
  const s = data.summary
  const stockList = data.extensions?.stocks?.holdings || []
  const spotList = data.spot_holdings || []
  const wallets = data.spot_wallet_balances ?? spotList
  const selectedStock = stockSelection && stockList.find(h =>
    holdingKey(h) === holdingKey(stockSelection),
  )
  const selectedSpot = (spotSelection && spotList.find(h =>
    h.venue_id === spotSelection.venue_id && h.asset === spotSelection.asset && h.spot_token_index === spotSelection.spot_token_index,
  )) ?? null
  const selectedSpotShare =
    selectedSpot && s.total_equity_usd > 0
      ? (selectedSpot.market_value_usd / s.total_equity_usd) * 100
      : 0

  return (
    <>
      {/* Stock / Tokenized Equity Detail Modal */}
      <FloatingModal
        open={!!selectedStock}
        onClose={closeStock}
        testId="stock-holding-detail-modal"
        maxWidthClass="max-w-[700px]"
        title={
          selectedStock
            ? `${selectedStock.symbol}${
                selectedStock.name && selectedStock.name !== selectedStock.symbol ? ` · ${selectedStock.name}` : ''
              }`
            : ''
        }
        subtitle={
          selectedStock ? (
            <span className="inline-flex items-center gap-2 flex-wrap">
              <VenueBadge
                venueId={selectedStock.venue_id}
                name={locale === 'en' ? selectedStock.venue_name : selectedStock.venue_name_zh || selectedStock.venue_name}
              />
              <span className="text-[12px] text-[var(--fg-3)]">
                · {locale === 'en' ? selectedStock.channel : selectedStock.channel_zh}{selectedStock.position_source === 'reconstructed' && (locale === 'en' ? ' · Estimated' : ' · 推算持仓')}
              </span>
            </span>
          ) : undefined
        }
      >
        {selectedStock && (() => {
          const stkWeightPct = s.total_equity_usd > 0 && selectedStock.market_value_usd != null ? (selectedStock.market_value_usd / s.total_equity_usd) * 100 : null
          const venueRate = data.extensions?.stocks?.venue_fee_rates?.find(
            r => feeRateApplies(r, selectedStock),
          )
          const relatedLedger = (data.extensions?.stocks?.cash_ledger || []).filter(
            tx => belongsToHolding(tx, selectedStock, stockList),
          )
          return (
            <div className="p-6 space-y-4 text-[12px]">
              <div className="grid grid-cols-2 sm:grid-cols-4 border border-[var(--border)] rounded-md divide-y sm:divide-y-0 sm:divide-x divide-[var(--border)]">
                <div className="p-4 space-y-1">
                  <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Shares / Qty' : '持仓数量'}</div>
                  <div className="text-[14px] font-semibold text-[var(--fg)] sensitive">{selectedStock.shares}</div>
                </div>
                <div className="p-4 space-y-1">
                  <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Market Value' : '实时市值'}</div>
                  <div className="text-[14px] font-semibold text-[var(--fg)] sensitive">
                    {stockValue(selectedStock, cur.money)}
                  </div>
                  <div className="text-[var(--fg-3)]">
                    {stkWeightPct != null && (locale === 'en' ? `${stkWeightPct.toFixed(2)}% of total` : `占总净资产 ${stkWeightPct.toFixed(2)}%`)}
                  </div>
                </div>
                <div className="p-4 space-y-1">
                  <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Avg Cost → Live' : '均价 → 现价'}</div>
                  <div className="text-[13.5px] font-semibold text-[var(--fg)]">
                    <span className="sensitive">{stockPrice(selectedStock, 'avg_cost')}</span> → {stockPrice(selectedStock, 'current_price')}
                  </div>
                </div>
                <div className="p-4 space-y-1">
                  <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Unrealized PnL' : '持仓浮盈亏'}</div>
                  <div className={`text-[14px] font-semibold sensitive ${pnlTone(selectedStock.pnl_usd ?? selectedStock.pnl_native ?? 0)}`}>
                    {stockPnl(selectedStock, cur.signedMoney)}
                  </div>
                  {venueRate && (
                    <div className="text-[var(--fg-3)]">
                      {locale === 'en'
                        ? `Fee: ${venueRate.summary}`
                        : `费率：${venueRate.summary_zh || venueRate.summary}`}
                    </div>
                  )}
                </div>
              </div>

              {selectedStock.spot_market && <SpotMarketDetail asset={selectedStock.symbol} market={selectedStock.spot_market} />}
              {relatedLedger.length > 0 && (
                <div className="border-t border-[var(--border)] pt-3">
                  <div className="pb-2 text-[13px] font-semibold text-[var(--fg)]">
                    {locale === 'en' ? 'Related stock and account activity' : '相关股票与账户流水'}
                  </div>
                  <div className="otl-stock-cash-scroll overflow-y-auto max-h-52 border-t border-[var(--border)]">
                    <table className="otl-table otl-stock-cash-table">
                      <thead>
                        <tr>
                          <th>{t('th_time')}</th>
                          <th>{locale === 'en' ? 'Event' : '类型'}</th>
                          <th>{t('th_symbol')}</th>
                          <th className="text-right">{t('th_change')}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {relatedLedger.map((tx, idx) => (
                          <tr key={tx.flow_id || idx}>
                            <td className="whitespace-nowrap text-[var(--fg-2)]"><StockActivityTime tx={tx} /></td>
                            <td>{locale === 'en' ? tx.type : tx.type_zh || tx.type}</td>
                            <td className="font-medium whitespace-nowrap">{tx.symbol}</td>
                            <td className="text-right font-semibold whitespace-nowrap sensitive">
                              <StockActivityChange tx={tx} />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {openStockLedger && (
                <div className="flex justify-end pt-1">
                  <button
                    type="button"
                    data-testid="stock-detail-open-ext-btn"
                    onClick={() => {
                      closeStock()
                      openStockLedger()
                    }}
                    className="otl-btn"
                  >
                    {locale === 'en' ? 'Open Equities Account →' : '查看完整股票与代币专账 →'}
                  </button>
                </div>
              )}
            </div>
          )
        })()}
      </FloatingModal>

      {/* Spot Holding Detail Modal */}
      <FloatingModal
        open={selectedSpot !== null || showWallet}
        onClose={closeSpot}
        testId="spot-holding-detail-modal"
        maxWidthClass={selectedSpot ? 'max-w-[720px]' : 'max-w-[760px]'}
        title={
          selectedSpot
            ? locale === 'en'
              ? `${selectedSpot.asset} · Spot Holding`
              : `${selectedSpot.asset} · 现货资产明细`
            : locale === 'en'
              ? 'Wallet balances'
              : '钱包明细'
        }
        subtitle={
          selectedSpot ? (
            <span className="inline-flex items-center gap-2 flex-wrap">
              <VenueBadge
                venueId={selectedSpot.venue_id}
                name={
                  locale === 'en'
                    ? selectedSpot.venue_name
                    : selectedSpot.venue_name_zh || selectedSpot.venue_name
                }
              />
              <span className="text-[12px] text-[var(--fg-3)]">
                · {formatWalletType(selectedSpot.wallet_type, locale === 'en')}
              </span>
            </span>
          ) : (
            <span>
              {locale === 'en'
                ? 'Stablecoin and sub-wallet distribution across connected accounts'
                : '各交易所稳定币与子钱包分布'}
            </span>
          )
        }
      >
        <div className="p-6 space-y-4 text-[12px]">
          {selectedSpot && (
            <div className="grid grid-cols-2 sm:grid-cols-4 border border-[var(--border)] rounded-md divide-y sm:divide-y-0 sm:divide-x divide-[var(--border)]">
              <div className="p-4 space-y-1">
                <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Quantity' : '持仓数量'}</div>
                <div className="text-[14px] font-semibold text-[var(--fg)] sensitive">
                  {selectedSpot.qty} {selectedSpot.asset}
                </div>
              </div>
              <div className="p-4 space-y-1">
                <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Market Value' : '折合市值'}</div>
                <div className="text-[14px] font-semibold text-[var(--fg)] sensitive">
                  {cur.money(selectedSpot.market_value_usd)}
                </div>
              </div>
              <div className="p-4 space-y-1">
                <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Reference Price' : '实时参考单价'}</div>
                <div className="text-[13.5px] font-semibold text-[var(--fg)]">
                  {selectedSpot.price_usd > 0 ? fmtPrice(selectedSpot.price_usd) : '—'}
                </div>
              </div>
              <div className="p-4 space-y-1">
                <div className="text-[var(--fg-3)]">{locale === 'en' ? 'Portfolio Share' : '占总净资产'}</div>
                <div className="text-[14px] font-semibold text-[var(--fg)]">{selectedSpotShare.toFixed(2)}%</div>
              </div>
            </div>
          )}
          {selectedSpot?.spot_market && <SpotMarketDetail asset={selectedSpot.asset} market={selectedSpot.spot_market} />}
          <SpotWalletTable
            stocks={stockList}
            balances={wallets}
            spotTotal={spotTotalVal}
            selected={selectedSpot}
            exchanges={data.exchanges}
            equityBreakdown={data.equity_breakdown}
            totalEquityUsd={s.total_equity_usd}
          />
        </div>
      </FloatingModal>
    </>
  )
}
