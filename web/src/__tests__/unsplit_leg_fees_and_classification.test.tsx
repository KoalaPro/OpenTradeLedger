import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { I18nProvider } from '../i18n'
import { CurrencyProvider, DEFAULT_FX } from '../lib/currency'
import type { ClosedTrade, DashboardData } from '../lib/types'
import { TradesPage } from '../pages/TradesPage'
import { TradeDrilldownDrawer } from '../components/TradeDrilldownDrawer'
import { api } from '../lib/api'

function makeBaseDashboard(trades: ClosedTrade[]): DashboardData {
  return {
    demo_mode: false,
    read_only: true,
    last_sync_ms: Date.now(),
    syncing: false,
    range_key: 'all',
    available_months: ['2026-11'],
    available_symbols: ['BTC_USDT'],
    summary: {
      total_equity_usd: 1000,
      net_principal_usd: 1000,
      whole_net_pnl_usd: 9,
      range_whole_net_pnl_usd: 9,
      whole_roi_pct: 0.9,
      range_whole_roi_pct: 0.9,
      futures_net_pnl_usd: 9,
      futures_book_pnl_usd: 9,
      trade_count: trades.length,
      all_time_trade_count: trades.length,
      win_rate_pct: 100,
      total_fee_usd: 1,
      total_rebate_usd: 0,
      total_discount_saved_usd: 0,
      net_fee_usd: 1,
      combined_relief_pct: 0,
      potential_maker_savings_usd: 0,
      max_drawdown_usd: 0,
    },
    equity_breakdown: {
      futures_margin_usd: 1000,
      copy_equity_usd: 0,
      stocks_equity_usd: 0,
      spot_and_other_usd: 0,
    },
    exchanges: [],
    open_positions: [],
    spot_holdings: [],
    trades,
    reconciliation: {
      net_principal_usd: 1000,
      total_equity_usd: 1000,
      net_pnl_usd: 9,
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
        enabled: true,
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
        enabled: true,
        equity_usd: 0,
        unrealized_pnl_usd: 0,
        non_perp_fees_usd: 0,
        fee_rate_range: '0.1%',
        venue_fee_rates: [],
        holdings: [],
        cash_ledger: [],
        perpetuals: [],
      },
    },
  }
}

describe('v1.3.5 Per-Leg Unknown Fee vs Genuine Zero Fee UI', () => {
  it('shows 分腿费用未知 instead of 免佣 / 0.000 when total fee is 1 U without per-leg split', () => {
    const unsplitTrade: ClosedTrade = {
      trade_id: 'gate_unsplit_1',
      venue_id: 'gate',
      venue_name: 'Gate',
      venue_name_zh: 'Gate',
      color_token: 'gate',
      symbol: 'BTC_USDT',
      side: 'LONG',
      qty: 0.1,
      open_time_ms: 1732400000000,
      close_time_ms: 1732403600000,
      open_time_str: '11-24 10:00',
      close_time_str: '11-24 11:00',
      close_date: '2026-11-24',
      holding_sec: 3600,
      is_partial_close: false,
      gross_pnl_usd: 10,
      funding_pnl_usd: 0,
      book_pnl_usd: 9,
      total_fee_usd: 1,
      total_rebate_usd: 0,
      total_discount_saved_usd: 0,
      net_fee_usd: 1,
      net_pnl_usd: 9,
      effective_relief_pct: 0,
      rebate_status: 'NONE',
      entry_leg: {
        role: 'TAKER',
        mode_code: 'UNKNOWN',
        fee_known: false,
        fee_bps: 0,
        time_ms: 1732400000000,
        time_str: '11-24 10:00',
        avg_price: 90000,
        notional_usd: 9000,
        gross_fee_usd: 0,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 0,
        rebate_pct: 0,
        net_fee_usd: 0,
        rebate_status: 'NONE',
        settled_at: '',
      },
      exit_leg: {
        role: 'TAKER',
        mode_code: 'UNKNOWN',
        fee_known: false,
        fee_bps: 0,
        time_ms: 1732403600000,
        time_str: '11-24 11:00',
        avg_price: 90100,
        notional_usd: 9010,
        gross_fee_usd: 0,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 0,
        rebate_pct: 0,
        net_fee_usd: 0,
        rebate_status: 'NONE',
        settled_at: '',
      },
      tags: [],
      note: '',
    }

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <TradesPage
            data={makeBaseDashboard([unsplitTrade])}
            venueFilter="ALL"
            onVenueChange={() => {}}
            symbolFilter="ALL"
            onSymbolChange={() => {}}
            onSaveJournal={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    const entryCard = screen.getByTestId('entry-leg-fee-card')
    const exitCard = screen.getByTestId('exit-leg-fee-card')
    const detailPanel = screen.getByTestId('trade-detail-panel')

    expect(entryCard.textContent).toContain('分腿费用未知')
    expect(exitCard.textContent).toContain('分腿费用未知')
    expect(entryCard.textContent).not.toContain('免佣')
    expect(exitCard.textContent).not.toContain('免佣')
    expect(entryCard.textContent).not.toContain('0.000')
    expect(exitCard.textContent).not.toContain('0.000')
    expect(detailPanel.textContent).toContain('-1.000')
  })
})

describe('Equity and commodity perpetual fee history on Trades', () => {
  it('keeps each venue and contract separate with Stocks disabled, including rebate-only history', () => {
    const data = makeBaseDashboard([])
    data.range_key = '7d'
    const stocks = data.extensions.stocks
    stocks.enabled = false
    const gateEquity = {
      venue_id: 'gate', venue_name: 'Gate', symbol: 'QCOM_USDT', category: 'US Equity Perp',
      trade_count: 2, qty: 10, maker_bps: 1.2, taker_bps: 3.6,
      gross_fee_usd: 1.2, rebate_usd: 0.24, net_fee_usd: 0.96, net_pnl_usd: 45.2,
    }
    stocks.perpetuals = [
      gateEquity,
      { ...gateEquity, symbol: 'XAU_USDT', category: 'Commodity Perp', total_fee_known: false, net_pnl_known: false },
      {
        ...gateEquity, venue_id: 'binance', venue_name: 'Binance', venue_name_zh: '币安',
        trade_count: 0, qty: 0, maker_bps: 0, taker_bps: 0,
        gross_fee_usd: 0, rebate_usd: 0.03, net_fee_usd: 0, net_pnl_usd: 0.03,
      },
    ]
    const inspect = vi.fn()
    const page = (venue: string, symbol: string, locale: 'en' | 'zh-CN' = 'en') => (
      <I18nProvider locale={locale}>
        <TradesPage
          data={data} venueFilter={venue} symbolFilter={symbol}
          onVenueChange={() => {}} onSymbolChange={() => {}} onSaveJournal={async () => {}}
          onInspectSymbol={inspect}
        />
      </I18nProvider>
    )
    const { rerender } = render(page('ALL', 'ALL'))
    const table = screen.getByRole('table', { name: /equity & commodity perps.*all time/i })
    const rows = within(table).getAllByRole('row')
    expect(rows).toHaveLength(4)
    const equity = within(rows[1])
    expect(equity.getByText('2 / 10')).toBeTruthy()
    expect(equity.getByText('1.2 / 3.6')).toBeTruthy()
    expect(rows[1].textContent).toContain('-1.2000 / +0.2400')
    expect(rows[1].textContent).toContain('+45.20 U')
    expect(rows[2].textContent).toContain('XAU_USDT')
    expect(within(rows[2]).getAllByText('Unknown')).toHaveLength(3)
    expect(rows[3].textContent).toContain('+0.0300')

    rerender(page('BINANCE', 'qcom_usdt', 'zh-CN'))
    const scoped = screen.getByRole('table', { name: /股票与商品永续.*全部历史/ })
    expect(within(scoped).getAllByRole('row')).toHaveLength(2)
    fireEvent.click(within(scoped).getByRole('button', { name: /QCOM_USDT/ }))
    expect(inspect).toHaveBeenCalledWith('binance', 'QCOM_USDT', '币安', 'all')

    rerender(page('binance', 'XAU_USDT'))
    expect(screen.queryByRole('table', { name: /equity & commodity perps/i })).toBeNull()
    expect(screen.getByText(/no equity or commodity perpetual records/i)).toBeTruthy()
  })
})

it.each([[1, '1 BTC', -2, '-2.0 bps'], [null, '100 张', null, '费率未知']] as const)(
  'displays confirmed OKX units and maker credit with quantity %s', (qty, quantityText, rate, rateText) => {
    const leg = {
      role: 'MAKER' as const, mode_code: 'LIMIT_MAKER', fee_known: true, fee_bps: rate,
      time_ms: 1, time_str: '10:00', avg_price: 100000, notional_usd: rate === null ? null : 100000,
      gross_fee_usd: 0, discount_saved_usd: 0, discount_asset: '', rebate_usd: 20, rebate_pct: 0,
      net_fee_usd: -20, rebate_status: 'SETTLED' as const, settled_at: '',
    }
    const trade: ClosedTrade = {
      open_time_str: '10:00', close_time_str: '11:00', close_date: '2026-11-25', is_partial_close: false,
      venue_id: 'okx', venue_name: 'OKX', trade_id: 'okx_btc', symbol: 'BTC_USDT', side: 'LONG',
      color_token: 'okx', qty, contract_count: 100, open_time_ms: 1, close_time_ms: 2,
      holding_sec: 1, gross_pnl_usd: 1000, funding_pnl_usd: 0, book_pnl_usd: 1000,
      total_rebate_usd: 20, total_fee_usd: 0, total_discount_saved_usd: 0, net_fee_usd: -20,
      net_pnl_usd: 1020, effective_relief_pct: 0, rebate_status: 'SETTLED', tags: [], note: '',
      entry_leg: leg, exit_leg: { ...leg, rebate_usd: 0, fee_bps: 0, net_fee_usd: 0 },
    }
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <TradesPage data={makeBaseDashboard([trade])} venueFilter="ALL" symbolFilter="ALL"
        onVenueChange={() => {}} onSymbolChange={() => {}} onSaveJournal={async () => {}} />
    </CurrencyProvider></I18nProvider>)
    const detail = screen.getByTestId('trade-detail-panel')
    expect(within(detail).getByText(/100 张/).closest('.sensitive')).not.toBeNull()
    expect(detail.textContent).toContain(quantityText)
    expect(detail.textContent).not.toContain('100 BTC')
    const entry = screen.getByTestId('entry-leg-fee-card')
    expect(entry.textContent).toContain(rateText)
    expect(within(entry).getAllByText('+20.000 U')).toHaveLength(2)
    expect(entry.textContent).not.toContain('免佣')
  },
)

describe('Consolidated partial take-profit trade UI', () => {
  it('renders single entry fee and localized MIXED exit mode label when TP batches mix Maker & Taker', () => {
    const consolidatedTrade: ClosedTrade = {
      trade_id: 'fut_ETH_USDT_1795705714_1795708860_long',
      venue_id: 'gate',
      venue_name: 'Gate',
      venue_name_zh: 'Gate',
      color_token: 'gate',
      symbol: 'ETH_USDT',
      side: 'LONG',
      qty: 3.684,
      open_time_ms: 1795705714217,
      close_time_ms: 1795708860515,
      open_time_str: '11-26 23:08',
      close_time_str: '11-27 00:01',
      close_date: '2026-11-27',
      holding_sec: 3146,
      is_partial_close: true,
      gross_pnl_usd: 64.7927,
      funding_pnl_usd: -0.1274,
      book_pnl_usd: 61.2546,
      total_fee_usd: 3.4106,
      total_rebate_usd: 2.6036,
      total_discount_saved_usd: 0,
      net_fee_usd: 0.807,
      net_pnl_usd: 63.8582,
      effective_relief_pct: 76.3,
      rebate_status: 'SETTLED',
      entry_leg: {
        role: 'MAKER',
        mode_code: 'LIMIT_MAKER',
        fee_known: true,
        fee_bps: 2.0,
        time_ms: 1795705714000,
        time_str: '11-26 23:08:34',
        avg_price: 1670,
        notional_usd: 6152.28,
        gross_fee_usd: 1.2305,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 0.9844,
        rebate_pct: 80,
        net_fee_usd: 0.2461,
        rebate_status: 'SETTLED',
        settled_at: '',
      },
      exit_leg: {
        role: 'TAKER',
        mode_code: 'MIXED',
        fee_known: true,
        fee_bps: 3.51,
        time_ms: 1795708860000,
        time_str: '11-27 00:01:00',
        avg_price: 1687.5876,
        notional_usd: 6217.07,
        gross_fee_usd: 2.1802,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 1.6192,
        rebate_pct: 74.3,
        net_fee_usd: 0.561,
        rebate_status: 'SETTLED',
        settled_at: '',
      },
      exit_batches: [
        {
          batch_index: 1,
          qty: 1.842,
          role: 'MAKER',
          mode_code: 'LIMIT_MAKER',
          fee_known: true,
          fee_bps: 2.0,
          time_ms: 1795706198000,
          time_str: '11-26 23:16:38',
          avg_price: 1680,
          notional_usd: 3094.56,
          gross_fee_usd: 0.6189,
          discount_saved_usd: 0,
          discount_asset: '',
          rebate_usd: 0.4951,
          rebate_pct: 80,
          net_fee_usd: 0.1238,
          gross_pnl_usd: 18.42,
          net_pnl_usd: 18.2962,
        },
        {
          batch_index: 2,
          qty: 1.842,
          role: 'TAKER',
          mode_code: 'TP_MARKET',
          fee_known: true,
          fee_bps: 5.0,
          time_ms: 1795708860000,
          time_str: '11-27 00:01:00',
          avg_price: 1695.1752,
          notional_usd: 3122.51,
          gross_fee_usd: 1.5613,
          discount_saved_usd: 0,
          discount_asset: '',
          rebate_usd: 1.1241,
          rebate_pct: 72,
          net_fee_usd: 0.4372,
          gross_pnl_usd: 46.3727,
          net_pnl_usd: 45.9355,
        },
      ],
      tags: [],
      note: '',
    }

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <TradesPage
            data={makeBaseDashboard([consolidatedTrade])}
            venueFilter="ALL"
            onVenueChange={() => {}}
            symbolFilter="ALL"
            onSymbolChange={() => {}}
            onSaveJournal={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    // Left table keeps 1 clean compact row ("分 2 笔") with 2-decimal fees so PnL column is never clipped
    const parentRow = screen.getByTestId('trade-row-fut_ETH_USDT_1795705714_1795708860_long')
    expect(parentRow.textContent).toContain('分 2 笔')
    expect(parentRow.textContent).toContain('进 -1.23 · 出 -2.18')
    expect(parentRow.textContent).toContain('+63.86')
    const tbody = parentRow.closest('tbody')!
    expect(within(tbody).getAllByRole('row')).toHaveLength(1)

    // Top-right inspector ALWAYS displays symmetric Entry | Exit fee cards with mode, bps & per-leg rebate %
    const entryCard = screen.getByTestId('entry-leg-fee-card')
    const exitCard = screen.getByTestId('exit-leg-fee-card')
    expect(entryCard.textContent).toContain('限价挂单')
    expect(entryCard.textContent).toContain('2.0 bps')
    expect(entryCard.textContent).toContain('-1.2305 U')
    expect(entryCard.textContent).toContain('+0.9844 U (80%)')
    expect(exitCard.textContent).toContain('混合成交')
    expect(exitCard.textContent).toContain('3.5 bps')
    expect(exitCard.textContent).toContain('-2.1802 U')
    expect(exitCard.textContent).toContain('+1.6192 U (74.3%)')

    // Bottom full-width horizontal timeline renders per-batch mode, bps, rebate % & PnL cleanly
    const strip = screen.getByTestId('scaleout-timeline-strip')
    const batch1Row = within(strip).getByTestId('exit-batch-row-1')
    const batch2Row = within(strip).getByTestId('exit-batch-row-2')
    expect(batch1Row.textContent).toContain('平仓第 1 笔')
    expect(batch1Row.textContent).toContain('限价挂单')
    expect(batch1Row.textContent).toContain('-0.6189 U')
    expect(batch1Row.textContent).toContain('+0.4951 U (80%)')
    expect(batch1Row.textContent).toContain('+18.42 U')
    expect(batch1Row.textContent).toContain('扣出场费后+18.30 U')
    expect(batch2Row.textContent).toContain('平仓第 2 笔')
    expect(batch2Row.textContent).toContain('止盈市价')
    expect(batch2Row.textContent).not.toContain('止损市价')
    expect(batch2Row.textContent).toContain('-1.5613 U')
    expect(batch2Row.textContent).toContain('+1.1241 U (72%)')
    expect(batch2Row.textContent).toContain('+46.37 U')
    expect(screen.getByTestId('trade-detail-panel').textContent).toContain('-3.4106 U')
  })
})

describe('Position lifecycle detail', () => {
  const leg: ClosedTrade['entry_leg'] = {
    role: 'MAKER', mode_code: 'LIMIT_MAKER', fee_bps: 1, fee_known: true,
    time_ms: 1, time_str: '11-17 20:00', avg_price: 100, notional_usd: 200,
    gross_fee_usd: 0.3, rebate_usd: 0, rebate_pct: 0, discount_saved_usd: 0,
    discount_asset: '', net_fee_usd: 0.3, rebate_status: 'NONE', settled_at: '',
  }
  const first = {
    action: 'OPEN' as const, time_ms: Date.parse('2026-11-17T12:00:00Z'), order_id: '101',
    qty: 2, price: 100, remaining_qty: 2, avg_entry_price: 100, cost_basis_price: null,
    fee_usd: 0.2, gross_pnl_usd: null, allocated_entry_fee_usd: null, net_pnl_usd: null,
  }
  const reduce = { ...first, action: 'REDUCE' as const, order_id: '102', time_ms: first.time_ms + 20000,
    qty: 1, price: 110, remaining_qty: 1, cost_basis_price: 100, fee_usd: 0.1,
    gross_pnl_usd: 10, allocated_entry_fee_usd: 0.1, net_pnl_usd: 9.8 }
  const add = { ...first, action: 'ADD' as const, order_id: '103', time_ms: first.time_ms + 60000,
    qty: 1, price: 130, remaining_qty: 2, avg_entry_price: 115, fee_usd: 0.1 }
  const close = { ...reduce, action: 'CLOSE' as const, order_id: '104', time_ms: first.time_ms + 8 * 86400000,
    qty: 2, price: 120, remaining_qty: 0, avg_entry_price: null, cost_basis_price: 115,
    fee_usd: 0.2, gross_pnl_usd: 10, allocated_entry_fee_usd: 0.2, net_pnl_usd: 9.6 }
  const trade: ClosedTrade = {
    trade_id: 'lifecycle', venue_id: 'okx', venue_name: 'OKX', color_token: 'okx', symbol: 'ETH_USDT',
    side: 'LONG', qty: 3, open_time_ms: first.time_ms, close_time_ms: close.time_ms,
    open_time_str: '11-17 20:00', close_time_str: '11-25 20:00', close_date: '2026-11-25',
    holding_sec: 691200, is_partial_close: true, gross_pnl_usd: 20, funding_pnl_usd: 0,
    book_pnl_usd: 19.4, total_rebate_usd: 0, total_fee_usd: 0.6, total_discount_saved_usd: 0,
    net_fee_usd: 0.6, net_pnl_usd: 19.4, effective_relief_pct: 0, rebate_status: 'NONE',
    entry_leg: leg, exit_leg: leg, tags: [], note: 'risk journal', position_events: [first, reduce, add, close],
  }
  const page = (rows: ClosedTrade[]) => <TradesPage data={makeBaseDashboard(rows)} venueFilter="ALL"
    symbolFilter="ALL" onVenueChange={() => {}} onSymbolChange={() => {}} onSaveJournal={async () => {}} />

  it('shows the actual receiving account and native amount separately from the inferred source trade', () => {
    const rows: ClosedTrade[] = [{ ...trade, total_rebate_usd: 0.0000193, rebate_status: 'SETTLED',
      rebate_attributions: [{ source_basis: 'matched', recipient_account_id: 'okx', recipient_label: '主账户',
        amount: '0.0000193000000000001', currency: 'USDC' }] }]
    render(<CurrencyProvider currency="CNY" fx={DEFAULT_FX}>{page(rows)}</CurrencyProvider>)
    const evidence = within(screen.getByRole('region', { name: '返佣收款明细' }))
    expect(evidence.getByText('主账户').closest('.sensitive')).toBeTruthy()
    expect(evidence.getByText('0.0000193000000000001 USDC').closest('.sensitive')).toBeTruthy()
    expect(evidence.getByText(/时间和金额唯一匹配.*未提供订单号/)).toBeTruthy()
  })

  it('keeps a fractional rebate rate visible and describes evidence for a split fill', () => {
    const row: ClosedTrade = { ...trade, total_rebate_usd: 0.0024, rebate_status: 'SETTLED',
      entry_leg: { ...leg, rebate_usd: 0.0024, rebate_pct: 0.8, rebate_status: 'SETTLED' },
      rebate_attributions: [{ source_basis: 'matched', match_method: 'split_order', leg: 'entry',
        recipient_label: '主账户', amount: '0.0024', currency: 'USDT' }] }
    render(page([row]))
    expect(screen.getByTestId('entry-leg-fee-card').textContent).toContain('(0.8%)')
    expect(screen.getByText('关联匹配')).toBeTruthy()
    expect(screen.getByText(/同订单分笔成交/)).toBeTruthy()
  })

  it('keeps an estimated or unverified trade rebate distinct from a confirmed credit', () => {
    const unknown: ClosedTrade = { ...trade, total_rebate_usd: 0.19, rebate_status: 'SETTLED',
      rebate_attributions: [{ source_basis: 'unknown', amount: '0.19', currency: 'USDT' }] }
    const { rerender } = render(page([unknown]))
    const section = () => screen.getByRole('region', { name: '返佣收款明细' })
    expect(section().textContent).toContain('收款账户未确认')
    expect(section().textContent).not.toContain('已到账')
    expect(screen.getByTestId('trade-settlement').textContent).not.toContain('最终实收')
    rerender(page([{ ...unknown, rebate_status: 'PENDING', rebate_attributions: undefined }]))
    expect(section().textContent).toContain('预估返佣尚无到账凭证')
    expect(section().textContent).toContain('收款账户未确认')
    expect(screen.getByTestId('trade-settlement').textContent).toContain('含预估返佣的净盈亏')
    rerender(page([trade]))
    expect(screen.queryByRole('region', { name: '返佣收款明细' })).toBeNull()
    expect(screen.getByText('本单未计入返佣。')).toBeTruthy()
    expect(screen.queryByText('含返佣净盈亏')).toBeNull()
    expect(screen.getByTestId('trade-settlement').textContent).not.toContain('计入本单的返佣')
    for (const id of ['entry-leg-fee-card', 'exit-leg-fee-card']) {
      expect(screen.getByTestId(id).textContent).not.toContain('返佣')
    }
  })

  it('groups receipts by account and currency, preserving native precision and order-level evidence', () => {
    const credit = { source_basis: 'order_matched' as const, recipient_account_id: 'fixture-alpha',
      recipient_label: '测试账户甲', currency: 'USDT', leg: 'entry' as const, order_id: 'grouped', time_ms: first.time_ms }
    const row: ClosedTrade = { ...trade, total_rebate_usd: 1, rebate_status: 'SETTLED',
      rebate_attributions: [
        ...Array.from({ length: 7 }, (_, i) => ({ ...credit, amount: i ? '0.1' : '0.10000000000000000001' })),
        { ...credit, currency: 'USDC', amount: '0.12' },
        { ...credit, recipient_account_id: 'fixture-beta', recipient_label: '测试账户乙', amount: '0.18' },
      ],
      entry_leg: { ...leg, rebate_usd: 0.7, net_fee_usd: 0.3 },
      position_events: [{ ...first, order_id: 'grouped' }, { ...add, order_id: 'grouped', time_ms: first.time_ms + 2 }, reduce, close],
    }
    render(page([row]))
    const evidence = within(screen.getByRole('region', { name: '返佣收款明细' }))
    const total = evidence.getByText('0.70000000000000000001 USDT')
    const group = within(total.closest('li')!)
    expect(group.getAllByText('测试账户甲')).toHaveLength(1)
    expect(group.getAllByText('按到账合计唯一匹配本单，未区分各笔成交。')).toHaveLength(1)
    const details = group.getByText('7 条明细').closest('details')!
    expect(details.open).toBe(false)
    fireEvent.click(group.getByText('7 条明细'))
    expect(details.open).toBe(true)
    expect(within(details).getAllByRole('listitem')).toHaveLength(7)
    expect(within(details).getByText('0.10000000000000000001 USDT').closest('.sensitive')).toBeTruthy()
    expect(within(details).getAllByText(/到账时间/)).toHaveLength(7)
    expect(details.textContent).toContain('进场')
    expect(within(details).getAllByText('grouped').every(el => el.closest('.sensitive'))).toBe(true)
    expect(details.textContent).toContain('(UTC+8)')
    expect(evidence.getAllByText('测试账户甲')).toHaveLength(2)
    expect(evidence.getByText('测试账户乙')).toBeTruthy()
    const timeline = within(screen.getByRole('list', { name: '持仓时间线' }))
    const entry = timeline.getAllByRole('listitem')[0]
    expect(entry.textContent).toContain('返佣仅确认到订单合计')
    expect(entry.textContent).not.toContain('返佣 +0.7000')
  })

  it.each([
    ['fee_offset', 'MEXC', '手续费抵扣', '手续费抵扣后净盈亏', '直接抵扣本单手续费'],
    ['account_allocation', 'Bitget', '分摊返佣', '含分摊返佣的净盈亏', '按手续费比例分摊'],
    ['estimate', 'EasiCoin', '预估返佣', '含预估返佣的净盈亏', '尚无到账凭证'],
  ] as const)('renders %s according to evidence from %s', (basis, venue, amountLabel, netLabel, hint) => {
    const pending = basis === 'estimate'
    const row: ClosedTrade = { ...trade, rebate_basis: basis, venue_name: venue, venue_id: venue.toLowerCase(),
      total_rebate_usd: 0.32, rebate_status: pending ? 'PENDING' : 'SETTLED',
      pending_rebate_usd: pending ? 0.32 : 0, settled_rebate_usd: pending ? 0 : 0.32,
      entry_leg: { ...leg, rebate_usd: 0.32, rebate_pct: 80 },
      rebate_attributions: [{ source_basis: 'unknown', amount: '0.32', currency: 'USD' }],
    }
    render(page([row]))
    const section = screen.getByRole('region', { name: amountLabel })
    expect(section.textContent).toContain(hint)
    expect(section.querySelector('details')).toBeNull()
    expect(section.textContent).not.toContain('收款账户未确认')
    expect(screen.getByTestId('entry-leg-fee-card').textContent).toContain(amountLabel)
    expect(screen.getByTestId('trade-settlement').textContent).toContain(netLabel)
    if (basis === 'account_allocation') expect(within(section).getByText('Bitget').closest('.sensitive')).toBeTruthy()
  })

  it('keeps allocated cash distinct from an independently evidenced maker credit in the same trade', () => {
    const row: ClosedTrade = { ...trade, venue_name: 'HTX', total_rebate_usd: 0.34,
      settled_rebate_usd: 0.34, account_allocated_rebate_usd: 0.22, rebate_status: 'SETTLED',
      rebate_attributions: [{ recipient_account_id: 'htx', recipient_label: '测试账户',
        source_basis: 'receipt', amount: '0.12', currency: 'USDT' }] }
    render(page([row]))
    const section = within(screen.getByRole('region', { name: '返佣收款明细' }))
    expect(section.getByText('+0.2200 U')).toBeTruthy()
    expect(section.getByText('0.12 USDT')).toBeTruthy()
    expect(section.queryByText('+0.3400 U')).toBeNull()
    expect(screen.getByTestId('trade-settlement').textContent).toContain('含分摊返佣的净盈亏')
  })

  it('sorts and counts wins on settled PnL when an estimate would change the result', async () => {
    const pending: ClosedTrade = { ...trade, trade_id: 'estimated', book_pnl_usd: -0.3,
      net_pnl_usd: 2, realized_net_pnl_usd: -0.3, rebate_basis: 'estimate', rebate_status: 'PENDING',
      total_rebate_usd: 2.3, pending_rebate_usd: 2.3, settled_rebate_usd: 0, total_fee_usd: 4, net_fee_usd: 1.7 }
    const booked: ClosedTrade = { ...trade, trade_id: 'booked', realized_net_pnl_usd: 1, net_pnl_usd: 1 }
    const data = [pending, booked]
    const view = render(page(data))
    fireEvent.change(screen.getByRole('combobox', { name: 'Sort' }), { target: { value: 'PNL_DESC' } })
    const rows = screen.getAllByTestId(/^trade-row-/)
    expect(rows.map(row => row.dataset.testid)).toEqual(['trade-row-booked', 'trade-row-estimated'])
    expect(rows[1].textContent).toContain('-0.30预计 +2.00')
    expect(rows[1].textContent).toContain('净 -4.00 U')
    view.unmount()
    const request = vi.spyOn(api, 'getDashboard').mockResolvedValue(makeBaseDashboard(data))
    try {
      render(<TradeDrilldownDrawer open venueId="okx" symbol="ETH_USDT" rangeKey="all"
        onClose={() => {}} onOpenInTrades={() => {}} />)
      const scope = within(await screen.findByRole('region', { name: '预估返佣' }))
      expect(scope.getByText('+2.3000 U')).toBeTruthy()
      const drawer = within(screen.getByRole('dialog'))
      expect(drawer.getByText(/胜率.*50.0%/)).toBeTruthy()
      expect(drawer.getByText('+0.70 U')).toBeTruthy()
      expect(drawer.getByText('+3.00 U')).toBeTruthy()
      expect(drawer.getByText('返佣与抵扣合计').parentElement?.textContent).toContain('0.00 U')
    } finally { request.mockRestore() }
  })

  it('shows direct exchange evidence in the expanded symbol drawer', async () => {
    const row: ClosedTrade = { ...trade, total_rebate_usd: 0.2, rebate_status: 'SETTLED',
      rebate_attributions: [{ source_basis: 'receipt', recipient_account_id: 'gate-alt', recipient_label: 'Gate 子账户',
        recipient_label_en: 'Gate Sub', amount: '0.2', currency: 'USD', valuation: 'usd_equivalent' }] }
    const request = vi.spyOn(api, 'getDashboard').mockResolvedValue(makeBaseDashboard([row]))
    try {
      render(<I18nProvider locale="en"><TradeDrilldownDrawer open venueId="okx" symbol="ETH_USDT"
        rangeKey="all" onClose={() => {}} onOpenInTrades={() => {}} /></I18nProvider>)
      const section = within(await screen.findByRole('region', { name: 'Rebate receipt details' }))
      expect(section.getByText('Gate Sub')).toBeTruthy()
      expect(section.getByText('0.2 USD')).toBeTruthy()
      expect(section.getByText('Credit (USD equivalent)')).toBeTruthy()
      expect(section.getByText(/exchange record identifies this trade/i)).toBeTruthy()
    } finally {
      request.mockRestore()
    }
  })

  it('keeps normal single-close trades clean without timeline clutter while showing entry/exit mode and rebate % directly', () => {
    const singleClosed: ClosedTrade = {
      ...trade,
      trade_id: 'single-close',
      is_partial_close: false,
      entry_leg: { ...leg, mode_code: 'LIMIT_MAKER', fee_bps: 2.0, gross_fee_usd: 0.2, rebate_usd: 0.16, rebate_pct: 80, net_fee_usd: 0.04 },
      exit_leg: { ...leg, role: 'TAKER', mode_code: 'MARKET_TAKER', fee_bps: 5.0, gross_fee_usd: 0.5, rebate_usd: 0.36, rebate_pct: 72, net_fee_usd: 0.14 },
      position_events: [first, close],
    }
    render(page([singleClosed]))
    expect(screen.queryByTestId('scaleout-timeline-strip')).toBeNull()
    expect(screen.queryByRole('list', { name: '持仓时间线' })).toBeNull()
    const row = screen.getByTestId('trade-row-single-close')
    expect(row.textContent).not.toContain('已清仓')
    const entry = screen.getByTestId('entry-leg-fee-card')
    const exit = screen.getByTestId('exit-leg-fee-card')
    expect(entry.textContent).toContain('限价挂单')
    expect(entry.textContent).toContain('(80%)')
    expect(exit.textContent).toContain('市价吃单')
    expect(exit.textContent).toContain('(72%)')
  })

  it('keeps parent rebates and token discounts at execution precision in settlement details', () => {
    render(page([{ ...trade, total_rebate_usd: 0.082409646, total_discount_saved_usd: 0.00000754 }]))
    const settlement = within(screen.getByTestId('trade-settlement'))
    expect(settlement.getByText('+0.082409646 U')).toBeTruthy()
    expect(settlement.getByText('+0.00000754 U')).toBeTruthy()
  })

  it('shows the actual inventory before each exit, both fees, time and the correct net in full-width horizontal timeline', () => {
    render(page([trade]))
    const strip = screen.getByTestId('scaleout-timeline-strip')
    const timeline = within(strip).getByRole('list', { name: '持仓时间线' })
    const events = within(timeline).getAllByRole('listitem')
    expect(events.map(row => row.querySelector('h4')?.textContent)).toEqual(['开仓', '减仓', '加仓', '清仓'])
    expect(events[0].textContent).toContain('11-17 20:00:00')
    expect(events[0].textContent).toContain('剩余仓位2 ETH')
    expect(events[1].textContent).toContain('分摊开仓费-0.1000')
    expect(events[1].textContent).toContain('扣费后已实现+9.80')
    expect(events[2].textContent).toContain('持仓均价115.000')
    expect(events[3].textContent).toContain('平仓前均价115.000')
    expect(events[3].textContent).toContain('剩余仓位0 ETH')
    expect(events[3].textContent).toContain('扣费后已实现+9.60')
    expect(within(strip).getByText('已清仓')).toBeTruthy()
    expect(within(screen.getByTestId('trade-detail-panel')).getByDisplayValue('risk journal')).toBeTruthy()
    expect(within(events[1]).getByText(/9\.80/).className).toContain('sensitive')
  })

  it('groups same-order fills into one opening and two exits with source-precision fees and expandable source fills', () => {
    const makeExit = (qty: number, price: number, fee: number, remaining: number, order: string, index: number) => ({
      ...reduce, action: remaining ? 'REDUCE' as const : 'CLOSE' as const, time_ms: reduce.time_ms + index,
      order_id: order, qty, price, remaining_qty: remaining, fee_usd: fee,
      gross_pnl_usd: qty * 10, allocated_entry_fee_usd: qty * 0.1, net_pnl_usd: qty * 9.9 - fee,
    })
    const split = { ...trade, position_events: [
      { ...first, qty: 2, remaining_qty: 2 }, { ...add, order_id: first.order_id, time_ms: first.time_ms + 1, qty: 1.684, remaining_qty: 3.684 },
      makeExit(0.673, 1680, 0.226128, 3.011, 'exit-a', 0),
      makeExit(1, 1680, 0.336, 2.011, 'exit-a', 1),
      makeExit(0.169, 1680, 0.056784, 1.842, 'exit-a', 2),
      makeExit(0.955, 1695.18, 0.80944845, 0.887, 'exit-b', 3),
      makeExit(0.887, 1695.17, 0.751807895, 0, 'exit-b', 4),
    ] }
    render(page([split]))
    const ledger = within(screen.getByRole('list', { name: '持仓时间线' }))
    const orders = ledger.getAllByRole('listitem')
    expect(orders).toHaveLength(3)
    expect(orders.map(row => row.querySelector('h4')?.textContent)).toEqual(['开仓', '减仓', '清仓'])
    expect(within(orders[1]).getByText('-0.618912 U')).toBeTruthy()
    expect(within(orders[2]).getByText('-1.561256345 U')).toBeTruthy()
    const fills = within(orders[1]).getByText('3 笔成交').closest('details')!
    fireEvent.click(within(fills).getByText('3 笔成交'))
    expect(fills.open).toBe(true)
    expect(within(fills).getByText('-0.226128 U')).toBeTruthy()
    expect(within(fills).getByText('-0.056784 U')).toBeTruthy()
  })

  it('uses each settlement day’s own fee/rebate and preserves unknown evidence for legacy split orders', () => {
    const midnight = Date.parse('2026-11-17T16:00:00Z')
    const split = [
      first,
      { ...reduce, time_ms: midnight - 1000, role: 'TAKER' as const, fee_bps: 2, rebate_usd: 0.01, net_fee_usd: 0.09 },
      { ...close, order_id: reduce.order_id, time_ms: midnight + 1000, role: 'TAKER' as const,
        fee_bps: 5, rebate_usd: 0.04, rebate_status: 'PENDING' as const, net_fee_usd: 0.16 },
    ]
    const batch = { ...leg, order_id: reduce.order_id, batch_index: 1, qty: 2,
      gross_fee_usd: 0.3, rebate_usd: 0.05, net_fee_usd: 0.25, gross_pnl_usd: 20, net_pnl_usd: 19.4 }
    const view = render(page([{ ...trade, position_events: split, exit_batches: [batch] }]))
    const rows = screen.getAllByRole('listitem')
    expect(rows[1].textContent).toContain('返佣 +0.0100 U (10%) · 净 -0.0900 U')
    expect(rows[2].textContent).toContain('返佣（含预估） +0.0400 U (20%) · 净 -0.1600 U')
    view.unmount()
    render(page([{ ...trade, position_events: split.map(ev => ({ ...ev, rebate_usd: undefined, net_fee_usd: undefined })), exit_batches: [batch] }]))
    expect(screen.getAllByRole('listitem')[1].textContent).toContain('返佣未知 · 净 未知')
  })

  it('preserves per-fill maker/taker and never substitutes allocated entry fee for the full opening', () => {
    const rows = [{ ...first, role: 'MAKER' as const }, { ...add, role: 'TAKER' as const },
      { ...reduce, remaining_qty: 2 }]
    render(page([{ ...trade, position_events: rows, entry_leg: { ...leg, net_fee_usd: 0.05 } }]))
    const orders = screen.getAllByRole('listitem')
    expect(orders[0].textContent).toContain('挂单 Maker')
    expect(orders[1].textContent).toContain('吃单 Taker')
    expect(orders[0].textContent).toContain('净 未知')
    expect(orders[0].textContent).toContain('本笔手续费-0.2000 U')
    expect(orders[0].textContent).not.toContain('0.0500')
  })

  it('preserves high precision after currency conversion and masks every fill fee', () => {
    render(<CurrencyProvider currency="HKD" fx={{ ...DEFAULT_FX, rates: { ...DEFAULT_FX.rates, HKD: 8 } }}>
      {page([{ ...trade, position_events: [first, { ...reduce, fee_usd: 0.226128 }, close] }])}
    </CurrencyProvider>)
    expect(screen.getByText('-HK$1.809024').className).toContain('sensitive')
  })

  it('marks incomplete total fees unknown and displays a separately evidenced settlement adjustment', () => {
    render(page([{ ...trade, total_fee_known: false, net_pnl_known: false, settlement_adjustment_usd: 0.125 }]))
    expect(screen.getByTestId('trade-row-lifecycle').textContent).toContain('净 未知')
    expect(screen.getByTestId('trade-row-lifecycle').textContent).toContain('返佣前 未知')
    expect(screen.getByTestId('trade-settlement').textContent).toContain('最终实收净盈亏未知')
    expect(screen.getByTestId('trade-settlement').textContent).toContain('进 + 出场先扣手续费合计未知')
    expect(screen.getByTestId('trade-settlement').textContent).toContain('未归因结算差额+0.125 U')
  })

  it('includes the native fill summary at the drawer’s keyboard boundary', async () => {
    const fills = [first, reduce, { ...reduce, time_ms: reduce.time_ms + 1 }, close]
    const request = vi.spyOn(api, 'getDashboard').mockResolvedValue(makeBaseDashboard([{ ...trade, position_events: fills }]))
    try {
      render(<TradeDrilldownDrawer open venueId="okx" symbol="ETH_USDT" rangeKey="all" onClose={() => {}} onOpenInTrades={() => {}} />)
      const summary = await screen.findByText('2 笔成交')
      const firstAction = screen.getByRole('button', { name: '去合约页查看' })
      firstAction.focus()
      fireEvent.keyDown(firstAction, { key: 'Tab', shiftKey: true })
      await waitFor(() => expect(document.activeElement).toBe(summary))
      fireEvent.keyDown(summary, { key: 'Tab' })
      expect(document.activeElement).toBe(firstAction)
    } finally {
      request.mockRestore()
    }
  })

  it('keeps nonadjacent and cross-midnight fills separate, and requires all components for an order total', () => {
    const midnight = Date.parse('2026-11-17T16:00:00Z')
    const rows = [first,
      { ...reduce, order_id: 'same', time_ms: midnight - 1 },
      { ...reduce, order_id: 'same', time_ms: midnight, fee_usd: null, net_pnl_usd: null },
      { ...reduce, order_id: 'same', time_ms: midnight + 1 },
      { ...add, order_id: 'same', time_ms: midnight + 2 },
      { ...reduce, order_id: 'same', time_ms: midnight + 3 },
      { ...reduce, order_id: '', time_ms: midnight + 4 },
      { ...close, order_id: '', time_ms: midnight + 5 },
    ]
    render(page([{ ...trade, position_events: rows }]))
    const ledger = within(screen.getByRole('list', { name: '持仓时间线' }))
    const orders = ledger.getAllByRole('listitem')
    expect(orders).toHaveLength(7)
    expect(orders[2].textContent).toContain('本笔手续费未知')
    expect(orders[2].textContent).toContain('扣费后已实现未知')
    expect(orders[2].textContent).toContain('已实现价差+20.00')
  })

  it('keeps a missing fee and net unknown in historical batch timeline', () => {
    const batch = { ...leg, batch_index: 1, qty: 1, gross_pnl_usd: 10, net_pnl_usd: 9.8,
      net_basis: 'round_trip' as const, gross_fee_usd: 0.1 }
    render(page([{ ...trade, position_events: [], exit_batches: [batch,
      { ...batch, batch_index: 2, gross_pnl_usd: null, fee_known: false, gross_fee_usd: 0, net_pnl_usd: null },
    ] }]))
    expect(screen.getByTestId('exit-batch-row-1').textContent).toContain('扣费后已实现+9.80 U')
    const unknown = screen.getByTestId('exit-batch-row-2')
    expect(unknown.textContent).toContain('已实现价差未知')
    expect(unknown.textContent).toContain('扣费后已实现未知')
  })

  it('separates realized reductions from the entry fees carried by a remaining position', () => {
    const openTrade = { ...trade, position_events: [first, reduce, add] }
    render(page([openTrade]))
    const settlement = screen.getByTestId('trade-settlement')
    expect(settlement.textContent).toContain('已平部分扣费后合计+9.80')
    expect(settlement.textContent).toContain('剩余仓位分摊开仓费-0.2000')
  })

  it('distinguishes partial exits and a new position, with explicit missing monetary evidence and contract units', () => {
    const partial = { ...trade, trade_id: 'partial', qty: null, contract_count: 1, close_time_ms: reduce.time_ms,
      position_events: [first, { ...reduce, fee_usd: null, net_pnl_usd: null, gross_pnl_usd: 0 }] }
    render(page([partial, { ...trade, trade_id: 'reopen', position_events: [first] }]))
    fireEvent.click(screen.getByTestId('trade-row-partial'))
    const strip = within(screen.getByTestId('scaleout-timeline-strip'))
    expect(strip.getByText('已减仓 · 仍持有')).toBeTruthy()
    const rows = within(strip.getByRole('list', { name: '持仓时间线' })).getAllByRole('listitem')
    expect(rows[1].textContent).toContain('剩余仓位1 张')
    expect(rows[1].textContent).toContain('本笔手续费未知')
    expect(rows[1].textContent).toContain('扣费后已实现未知')
    expect(rows[1].textContent).toContain('已实现价差0.00')
    fireEvent.click(screen.getByTestId('trade-row-reopen'))
    const strip2 = within(screen.getByTestId('scaleout-timeline-strip'))
    expect(strip2.getByText('持仓中')).toBeTruthy()
    expect(within(strip2.getByRole('list', { name: '持仓时间线' })).getAllByRole('listitem')).toHaveLength(1)
  })
})
