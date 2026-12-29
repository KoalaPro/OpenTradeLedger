import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { I18nProvider } from '../i18n'
import { CurrencyProvider, DEFAULT_FX } from '../lib/currency'
import { TradesPage } from '../pages/TradesPage'
import type { ClosedTrade, DashboardData } from '../lib/types'

function makeDashboard(trades: ClosedTrade[]): DashboardData {
  return {
    demo_mode: false,
    read_only: true,
    last_sync_ms: Date.now(),
    syncing: false,
    range_key: 'all',
    available_months: ['2026-12'],
    available_symbols: ['ETH_USDT', 'BTC_USDT'],
    summary: {
      total_equity_usd: 10000,
      net_principal_usd: 9000,
      whole_net_pnl_usd: 1000,
      range_whole_net_pnl_usd: 1000,
      whole_roi_pct: 11.11,
      range_whole_roi_pct: 11.11,
      futures_net_pnl_usd: 106.4,
      futures_book_pnl_usd: 100,
      trade_count: trades.length,
      all_time_trade_count: trades.length,
      win_rate_pct: 100,
      total_fee_usd: 16,
      total_rebate_usd: 6.4,
      total_discount_saved_usd: 0,
      net_fee_usd: 9.6,
      combined_relief_pct: 40,
      potential_maker_savings_usd: 0,
      max_drawdown_usd: 0,
    },
    equity_breakdown: {
      futures_margin_usd: 10000,
      copy_equity_usd: 0,
      stocks_equity_usd: 0,
      spot_and_other_usd: 0,
    },
    exchanges: [],
    open_positions: [],
    spot_holdings: [],
    trades,
    reconciliation: {
      net_principal_usd: 9000,
      total_equity_usd: 10000,
      net_pnl_usd: 1000,
      residual_usd: 0,
      items: [],
      range_items: [],
    },
    equity_curve: [],
    calendar_days: [],
    symbol_attribution: [],
    fee_matrix: [],
    goal: null,
    ai_review: null,
    extensions: {
      copy_trading: {
        enabled: false,
        total_invested_usd: 0,
        active_equity_usd: 0,
        book_pnl_usd: 0,
        rebate_total_usd: 0,
        combined_pnl_usd: 0,
        combined_roi_pct: 0,
        platforms: [],
        transfers: [],
        rebates: [],
      },
      stocks: {
        enabled: false,
        equity_usd: 0,
        unrealized_pnl_usd: 0,
        non_perp_fees_usd: 0,
        fee_rate_range: '0%',
        venue_fee_rates: [],
        holdings: [],
        cash_ledger: [],
        perpetuals: [],
      },
    },
  }
}

const baseLeg = {
  role: 'TAKER' as const,
  mode_code: 'MARKET_TAKER',
  fee_known: true,
  fee_bps: 5.0,
  time_ms: 1767000000000,
  time_str: '12-29 14:03',
  avg_price: 1577.74,
  notional_usd: 7999.14,
  gross_fee_usd: 3.9996,
  discount_saved_usd: 0,
  discount_asset: '',
  rebate_usd: 2.7997,
  rebate_pct: 70,
  net_fee_usd: 1.1999,
  rebate_status: 'PENDING' as const,
  settled_at: '',
}

const easicoinPending: ClosedTrade = {
  trade_id: 'ec_eth',
  venue_id: 'easicoin',
  venue_name: 'EasiCoin',
  venue_name_zh: '易币',
  color_token: '#10B981',
  symbol: 'ETH_USDT',
  side: 'SHORT',
  qty: 5.07,
  open_time_ms: 1767000000000,
  close_time_ms: 1767004620000,
  open_time_str: '12-29 14:03',
  close_time_str: '12-29 15:21',
  close_date: '2026-12-29',
  holding_sec: 4620,
  is_partial_close: false,
  gross_pnl_usd: 44.3118,
  funding_pnl_usd: 0,
  book_pnl_usd: 36.3348,
  realized_net_pnl_usd: 36.3348,
  net_pnl_usd: 41.9191,
  total_fee_usd: 7.977,
  total_rebate_usd: 5.5843,
  settled_rebate_usd: 0,
  pending_rebate_usd: 5.5843,
  total_discount_saved_usd: 0,
  net_fee_usd: 2.3927,
  effective_relief_pct: 70,
  rebate_status: 'PENDING',
  rebate_basis: 'estimate',
  leverage: 200,
  roi_pct: 90.85,
  net_roi_pct: 104.81,
  roi_margin_usd: 39.9957,
  roi_basis: 'entry_leverage',
  entry_leg: baseLeg,
  exit_leg: { ...baseLeg, notional_usd: 7954.83, avg_price: 1569.0, gross_fee_usd: 3.9774 },
  tags: [],
  note: '',
}

const gateSettled: ClosedTrade = {
  ...easicoinPending,
  trade_id: 'gate_eth',
  venue_id: 'gate',
  venue_name: 'Gate',
  venue_name_zh: 'Gate',
  symbol: 'ETH_USDT',
  gross_pnl_usd: 62.322,
  book_pnl_usd: 53.7438,
  realized_net_pnl_usd: 60.1774,
  net_pnl_usd: 60.1774,
  total_fee_usd: 8.5782,
  total_rebate_usd: 6.4336,
  settled_rebate_usd: 6.4336,
  pending_rebate_usd: 0,
  net_fee_usd: 2.1446,
  effective_relief_pct: 75,
  rebate_status: 'SETTLED',
  rebate_basis: undefined,
  leverage: 200,
  roi_pct: 75.95,
  net_roi_pct: 85.04,
  roi_margin_usd: 70.7656,
  roi_basis: 'exchange_margin',
  entry_leg: { ...baseLeg, notional_usd: 12299.04, rebate_status: 'SETTLED' },
  exit_leg: { ...baseLeg, notional_usd: 12236.72, rebate_status: 'SETTLED' },
}

const binanceHistorical: ClosedTrade = {
  ...gateSettled,
  trade_id: 'bn_hist',
  venue_id: 'binance',
  venue_name: 'Binance',
  venue_name_zh: '币安',
  symbol: 'BTC_USDT',
  leverage: undefined,
  roi_pct: undefined,
  net_roi_pct: undefined,
  roi_margin_usd: undefined,
  roi_basis: undefined,
  total_fee_usd: 3.2355,
  total_rebate_usd: 1.2942,
  settled_rebate_usd: 1.2942,
  net_fee_usd: 1.9413,
}

function renderTrades(trades: ClosedTrade[]) {
  return render(
    <I18nProvider locale="zh-CN">
      <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
        <TradesPage
          data={makeDashboard(trades)}
          venueFilter="ALL"
          onVenueChange={() => {}}
          symbolFilter="ALL"
          onSymbolChange={() => {}}
          onSaveJournal={async () => {}}
          onInspectSymbol={() => {}}
        />
      </CurrencyProvider>
    </I18nProvider>,
  )
}

describe('Order ROI pills and post-rebate net fee settlement breakdown', () => {
  it('renders exchange-native ROI, pending rebate, post-rebate net fee, and post-rebate ROI for EasiCoin', () => {
    renderTrades([easicoinPending, gateSettled, binanceHistorical])

    const ecRow = screen.getByTestId('trade-row-ec_eth')
    expect(ecRow.textContent).toContain('200x')
    expect(within(ecRow).getByTestId('trade-roi-ec_eth').textContent).toBe('+90.85%')
    expect(within(ecRow).getByTestId('trade-roi-ec_eth').className).toContain('sensitive')
    expect(ecRow.textContent).toContain('+104.81%')

    const settlement = screen.getByTestId('trade-settlement')
    expect(within(settlement).getByTestId('settlement-pending-rebate-row').textContent).toContain('待结算预估返佣')
    expect(within(settlement).getByTestId('settlement-pending-rebate-row').textContent).toContain('70%')
    const netFeeRow = within(settlement).getByTestId('settlement-net-fee-row')
    expect(netFeeRow.textContent).toContain('返佣后预计实际手续费')
    expect(netFeeRow.textContent).toContain('-2.3927 U')
    expect(netFeeRow.textContent).toContain('双边均 1.50 bps')
    expect(settlement.textContent).toContain('+104.81%')
    expect(within(settlement).getByTestId('settlement-final-roi').textContent).toBe('+90.85%')
    expect(settlement.textContent).toContain('收益率口径：按 易币 200x 初始保证金')

    // Switch to Gate settled trade: shows exchange book ROI vs post-rebate final ROI + actual net fee
    fireEvent.click(screen.getByTestId('trade-row-gate_eth'))
    expect(screen.getByTestId('detail-header-roi').textContent).toContain('+75.95%')
    const gateSettlement = screen.getByTestId('trade-settlement')
    expect(within(gateSettlement).getByTestId('settlement-net-fee-row').textContent).toContain('返佣后实际手续费花费')
    expect(gateSettlement.textContent).toContain('交易所账面盈亏 / 收益率')
    expect(gateSettlement.textContent).toContain('+75.95%')
    expect(within(gateSettlement).getByTestId('settlement-final-roi').textContent).toBe('+85.04%')

    // Switch to historical Binance trade: no fabricated ROI pill, but post-rebate actual net fee is still shown
    fireEvent.click(screen.getByTestId('trade-row-bn_hist'))
    expect(screen.queryByTestId('trade-roi-bn_hist')).toBeNull()
    expect(screen.queryByTestId('detail-header-roi')).toBeNull()
    expect(screen.queryByTestId('settlement-final-roi')).toBeNull()
    expect(within(screen.getByTestId('trade-settlement')).getByTestId('settlement-net-fee-row').textContent).toContain('返佣后实际手续费花费')
  })
})
