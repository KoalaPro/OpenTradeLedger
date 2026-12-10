import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import App from '../App'
import { ExtensionsPage } from '../pages/ExtensionsPage'
import { api } from '../lib/api'
import type { DashboardData, ExchangeAdapterInfo, UserSettings } from '../lib/types'

// ResizeObserver polyfill for Recharts inside jsdom
class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as unknown as { ResizeObserver: typeof ResizeObserverMock }).ResizeObserver = ResizeObserverMock

const mockDashboard: DashboardData = {
  demo_mode: true,
  read_only: true,
  last_sync_ms: 1732291200000,
  syncing: false,
  range_key: 'all',
  available_months: ['2026-11'],
  available_symbols: ['ETH_USDT', 'BTC_USDT'],
  summary: {
    total_equity_usd: 24680.5,
    net_principal_usd: 22000.0,
    whole_net_pnl_usd: 2680.5,
    whole_roi_pct: 12.18,
    futures_net_pnl_usd: 2145.2,
    futures_book_pnl_usd: 1900.0,
    trade_count: 2,
    all_time_trade_count: 2,
    win_rate_pct: 100,
    total_fee_usd: 15.0,
    total_rebate_usd: 9.0,
    total_discount_saved_usd: 1.5,
    net_fee_usd: 6.0,
    combined_relief_pct: 63.6,
    potential_maker_savings_usd: 120.5,
    max_drawdown_usd: 148.6,
  },
  exchanges: [
    {
      venue_id: 'okx',
      display_name: 'OKX',
      display_name_zh: 'OKX',
      color_token: 'okx',
      connected: true,
      equity_usd: 14000,
      net_principal_usd: 12000,
      net_pnl_usd: 2000,
      available_margin_usd: 11000,
      trade_count: 1,
      rebate_rate_pct: 35,
      discount_rate_pct: 0,
      capabilities: { futures: true },
    },
    {
      venue_id: 'bybit',
      display_name: 'Bybit',
      display_name_zh: 'Bybit',
      color_token: 'bybit',
      connected: true,
      equity_usd: 10680.5,
      net_principal_usd: 10000,
      net_pnl_usd: 680.5,
      available_margin_usd: 9500,
      trade_count: 1,
      rebate_rate_pct: 25,
      discount_rate_pct: 0,
      capabilities: { futures: true },
    },
  ],
  open_positions: [],
  trades: [
    {
      trade_id: 'okx_1',
      venue_id: 'okx',
      venue_name: 'OKX',
      color_token: 'okx',
      symbol: 'ETH_USDT',
      side: 'SHORT',
      qty: 5,
      open_time_ms: 1732280000000,
      close_time_ms: 1732290000000,
      open_time_str: '2026-11-22 15:00',
      close_time_str: '2026-11-22 17:46',
      close_date: '2026-11-22',
      holding_sec: 9960,
      is_partial_close: false,
      gross_pnl_usd: 200,
      funding_pnl_usd: 0,
      book_pnl_usd: 192,
      total_fee_usd: 8,
      total_rebate_usd: 2.8,
      total_discount_saved_usd: 0,
      net_fee_usd: 5.2,
      net_pnl_usd: 194.8,
      effective_relief_pct: 35,
      rebate_status: 'SETTLED',
      entry_leg: {
        role: 'MAKER',
        mode_code: 'LIMIT_MAKER',
        fee_bps: 2.0,
        time_ms: 1732280000000,
        time_str: '11-22 15:00',
        avg_price: 2700,
        notional_usd: 13500,
        gross_fee_usd: 2.5,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 0.875,
        rebate_pct: 35,
        net_fee_usd: 1.625,
        rebate_status: 'SETTLED',
        settled_at: '11-22 18:00',
      },
      exit_leg: {
        role: 'TAKER',
        mode_code: 'MARKET_TAKER',
        fee_bps: 5.0,
        time_ms: 1732290000000,
        time_str: '11-22 17:46',
        avg_price: 2660,
        notional_usd: 13300,
        gross_fee_usd: 5.5,
        discount_saved_usd: 0,
        discount_asset: '',
        rebate_usd: 1.925,
        rebate_pct: 35,
        net_fee_usd: 3.575,
        rebate_status: 'SETTLED',
        settled_at: '11-22 18:00',
      },
      tags: ['planned'],
      note: '',
    },
  ],
  reconciliation: {
    net_principal_usd: 22000,
    total_equity_usd: 24680.5,
    net_pnl_usd: 2680.5,
    residual_usd: 0,
    items: [
      { key: 'fut', label: 'Futures Net', label_zh: '合约实收净盈亏', detail: 'OKX + Bybit', detail_zh: 'OKX + Bybit', amount_usd: 2680.5 },
    ],
  },
  equity_curve: [{ seq: 1, date: '2026-11-22', label: '11-22', delta_usd: 194.8, cum_net_usd: 194.8, cum_book_usd: 192 }],
  calendar_days: [{ date: '2026-11-22', net_pnl_usd: 194.8, trade_count: 1 }],
  symbol_attribution: [
    { venue_id: 'okx', venue_name: 'OKX', color_token: 'okx', symbol: 'ETH_USDT', trade_count: 1, win_rate_pct: 100, gross_fee_usd: 8, rebate_usd: 2.8, discount_saved_usd: 0, book_pnl_usd: 192, net_pnl_usd: 194.8 },
  ],
  fee_matrix: [
    { venue_id: 'okx', display_name: 'OKX', color_token: 'okx', trade_count: 1, maker_gross_bps: 2, maker_net_bps: 1.3, taker_gross_bps: 5, taker_net_bps: 3.25, gross_fee_usd: 8, discount_saved_usd: 0, discount_label: '', rebate_usd: 2.8, rebate_pct: 35, net_fee_usd: 5.2, combined_relief_pct: 35, potential_maker_savings_usd: 1.5 },
  ],
  goal: null,
  ai_review: {
    generated_at: '2026-11-22 18:00:00',
    generated_ms: 1732291200000,
    model: 'local-actuarial',
    equity_snapshot_usd: 24680.5,
    stale: true,
    highlights: [{ title: 'Fee Relief', title_zh: '费率减免', metric: '35%', body: 'OKX rebates active', body_zh: 'OKX 返佣生效' }],
    markdown_commentary: '1. **Use limit exits** on *major pairs*.',
  },
  extensions: {
    copy_trading: {
      enabled: true,
      total_invested_usd: 1000,
      active_equity_usd: 1100,
      book_pnl_usd: 100,
      rebate_total_usd: 12,
      combined_pnl_usd: 112,
      combined_roi_pct: 11.2,
      platforms: [],
      transfers: [],
      rebates: [{ venue_id: 'okx', venue_name: 'OKX', time_str: '2026-11-22 10:00', destination: 'Main', est_gross_fee_usd: 1.0, rebate_usd: 0.35 }],
    },
    stocks: {
      enabled: true,
      equity_usd: 500,
      unrealized_pnl_usd: 25,
      non_perp_fees_usd: 0.5,
      fee_rate_range: '0% ~ 0.1%',
      venue_fee_rates: [{ venue_id: 'binance', venue_name: 'Binance', summary: '0.1%' }],
      holdings: [],
      cash_ledger: [],
      perpetuals: [{ venue_id: 'binance', venue_name: 'Binance', symbol: 'SNDK_USDT', category: 'US Perp', trade_count: 3, qty: 10, maker_bps: 0, taker_bps: 3.6, gross_fee_usd: 1.2, rebate_usd: 0.24, net_fee_usd: 0.96, net_pnl_usd: 45.2 }],
    },
  },
}

const mockSettings: UserSettings = {
  locale: 'zh-CN',
  theme: 'obsidian',
  polarity: 'cn',
  privacy_mode: false,
  goal_enabled: false,
  goal_target_usd: null,
  goal_label: '',
  ai_base_url: '',
  ai_api_key: '',
  ai_model: '',
  copy_watcher_targets: [],
  modules: { copy_trading: true, stocks: true },
  notifications: {
    bark_server_url: 'https://api.day.app',
    bark_push_key: '',
  },
}

const mockAdapters: ExchangeAdapterInfo[] = [
  { venue_id: 'okx', display_name: 'OKX', display_name_zh: 'OKX', color_token: 'okx', requires_passphrase: true, capabilities: {}, docs_url: '', api_base_url: 'https://www.okx.com', configured: false },
  { venue_id: 'bybit', display_name: 'Bybit', display_name_zh: 'Bybit', color_token: 'bybit', requires_passphrase: false, capabilities: {}, docs_url: '', api_base_url: 'https://api.bybit.com', configured: false },
]

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.history.replaceState(null, '', window.location.pathname)
})

describe('copy account coverage', () => {
  it('opens every original Binance cash/rebate record and preserves long IDs and native precision', () => {
    const base = { venue_id: 'binance', venue_name: 'Binance', venue_name_zh: '币安', color_token: 'binance',
      status: 'WALLET_ONLY', invested_usd: null, equity_usd: 0, book_pnl_usd: null, combined_pnl_usd: null,
      rebate_usd: null, rebate_count: 0 }
    const funding = [{ source_type: 'C2C_BUY', source_id: '12345678901234567890', time_ms: 1760000000000,
      amount: '12.00000000', currency: 'USDT' }]
    const receipts = Array.from({ length: 23 }, (_, i) => ({ source_type: 'COMMISSION_REBATE',
      source_id: String(2000 + i), trade_id: '90071992547409937', symbol: 'BTCUSDT', time_ms: 1760000000000-i,
      amount: '0.00000001', currency: 'BTC' }))
    const copy = { ...mockDashboard.extensions.copy_trading, platforms: [{ ...base,
      account_activity: { funding, receipts, receipt_totals: { BTC: '0.00000023' } } }] }
    const data = { ...mockDashboard, extensions: { ...mockDashboard.extensions, copy_trading: { ...copy,
      transfers: ['Gate', 'Bitget'].map(name => ({ venue_id: name.toLowerCase(), venue_name: name, time_str: '2026-01-01 01:00',
        direction: 'Wallet credit', direction_zh: '资金到账', native_amount: '1.234', currency: 'USDT', amount_usd: 1.234 })),
    } } }
    render(<ExtensionsPage data={data} enableWatcher={false} enableCopy enableStocks={false} />)
    const table = screen.getByRole('table', { name: '逐笔明细' })
    expect(within(table).getByText('Gate')).toBeTruthy()
    expect(within(table).getByText('Bitget')).toBeTruthy()
    expect(within(table).getByText('币安')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: /币安.*逐笔明细/ })).toBeNull()
    expect(screen.getByText('12345678901234567890').closest('.sensitive')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /返佣到账.*24/ }))
    expect(within(table).getByText('OKX')).toBeTruthy()
    expect(within(table).getByText('Main')).toBeTruthy()
    fireEvent.change(screen.getByRole('combobox', { name: '平台' }), { target: { value: 'binance' } })
    expect(screen.getByRole('button', { name: /返佣到账.*23/ })).toBeTruthy()
    expect(screen.getByText(/0.00000023 BTC/)).toBeTruthy()
    expect(screen.getAllByText('90071992547409937').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(screen.getByText('2022')).toBeTruthy()
    expect(screen.getAllByText('+0.00000001 BTC').length).toBeGreaterThan(0)
  })

  it('shows the estimated copy subset and keeps all account receipts accessible', () => {
    const credit = { source_id: 'example-credit', time_ms: 1760000000000, amount: '1.23456000', currency: 'USDT',
      source_type: 'pu_rebate', copy_estimate_basis: 'gate_pool_period' as const }
    const totals = { USDT: '1.23456000' }
    const platform = { venue_id: 'gate', venue_name: 'Gate', color_token: 'gate', status: 'SETTLED',
      invested_usd: 20, equity_usd: 0, book_pnl_usd: -1, combined_pnl_usd: null, rebate_usd: null, rebate_count: 0,
      estimated_rebate_totals: totals, account_activity: { funding: [],
        receipts: [credit, { ...credit, source_id: 'other-credit', copy_estimate_basis: undefined }],
        receipt_totals: { USDT: '2.46912000' } } }
    const cp = { ...mockDashboard.extensions.copy_trading, rebate_total_usd: null, rebates: [], platforms: [platform],
      estimated_rebate_totals: totals }
    render(<ExtensionsPage data={{...mockDashboard, extensions: {...mockDashboard.extensions, copy_trading: cp}}}
      enableWatcher={false} enableCopy enableStocks={false} />)
    expect(screen.getByRole('button', {name: '跟单返佣 (1)'}).getAttribute('aria-pressed')).toBe('true')
    const table = screen.getByRole('table', {name: '逐笔明细'})
    expect(within(table).getByText('example-credit')).toBeTruthy()
    expect(within(table).queryByText('other-credit')).toBeNull()
    expect(screen.getByText('跟单返佣（推算）')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', {name: '返佣到账 (2)'}))
    expect(within(table).getByText('other-credit')).toBeTruthy()
  })

  it('shows independently known amounts as headlines and preserves unknown rebates and original cash', () => {
    const known = { venue_id: 'gate', venue_name: 'Gate', color_token: 'gate', status: 'SETTLED',
      invested_usd: 120, equity_usd: 0, book_pnl_usd: -16, combined_pnl_usd: null, rebate_usd: null, rebate_count: 0 }
    const partial = { ...known, venue_id: 'bitget', venue_name: 'Bitget', status: 'FLOWS_ONLY',
      invested_usd: null, equity_usd: null, book_pnl_usd: null }
    const copy = { ...mockDashboard.extensions.copy_trading, total_invested_usd: null, active_equity_usd: null,
      rebate_total_usd: null, combined_pnl_usd: null, combined_roi_pct: null, book_pnl_usd: null,
      platforms: [known, partial], rebates: [], transfers: [{ venue_id: 'bitget', venue_name: 'Bitget', time_str: '10:00',
        native_amount: '-1.23456789', currency: 'USDT', direction: 'Funding debit', direction_zh: '资金支出', amount_usd: 1.23456789 }] }
    const data = { ...mockDashboard, extensions: { ...mockDashboard.extensions, copy_trading: copy } }
    const { container, rerender } = render(<ExtensionsPage data={data} enableWatcher={false} enableCopy enableStocks={false} />)
    const cardValues = () => Array.from(container.querySelectorAll('.t-kpi'), node => node.textContent)
    expect(cardValues()).toEqual(['120.00 U', '0.00 U', '—', '-16.00 U'])
    expect(container.textContent).toContain('1/2')
    expect(container.textContent).toContain('-1.23456789 USDT')
    const statement = screen.getByRole('table', {name: '分平台账目'})
    fireEvent.click(within(statement).getByRole('button', {name: 'Bitget · 资金流水'}))
    expect((screen.getByRole('combobox', {name: '平台'}) as HTMLSelectElement).value).toBe('bitget')
    expect(cardValues()).toEqual(['—', '—', '—', '—'])
    expect(within(statement).queryByText('Gate')).toBeNull()
    expect(within(screen.getByRole('table', {name: '逐笔明细'})).getByText('-1.23456789 USDT')).toBeTruthy()
    fireEvent.change(screen.getByRole('combobox', {name: '平台'}), {target: {value: ''}})
    const onlyFlows = { ...data, extensions: { ...data.extensions, copy_trading: { ...copy, platforms: [partial] } } }
    rerender(<ExtensionsPage data={onlyFlows} enableWatcher={false} enableCopy enableStocks={false} />)
    expect(cardValues()).toEqual(['—', '—', '—', '—'])
  })
})

describe('extension routes', () => {
  function renderRoute(hash: string, modules: UserSettings['modules']) {
    window.history.replaceState(null, '', hash)
    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      const url = String(input)
      if (url.startsWith('/api/v1/dashboard')) return Response.json(mockDashboard)
      if (url.startsWith('/api/v1/settings')) return Response.json({ ...mockSettings, modules })
      if (url.startsWith('/api/v1/exchanges')) return Response.json({ adapters: [] })
      return Response.json({ ok: true })
    })
    render(<App />)
  }

  it.each([
    ['stock', { copy_watcher: false, copy_trading: true, stocks: false }],
    ['copy', { copy_watcher: false, copy_trading: false, stocks: true }],
    ['watcher', { copy_watcher: false, copy_trading: true, stocks: true }],
    ['unknown', { copy_watcher: false, copy_trading: true, stocks: true }],
    ['', { copy_watcher: false, copy_trading: false, stocks: false }],
  ] as const)('replaces an unavailable #/extensions/%s with overview', async (tab, modules) => {
    const historyLength = window.history.length
    renderRoute(tab ? `#/extensions/${tab}` : '#/extensions', modules)

    await waitFor(() => expect(window.location.hash).toBe('#/overview'))
    expect(await screen.findByTestId('overview-page')).toBeTruthy()
    expect(window.history.length).toBe(historyLength)
  })

  it('restores the default and explicit extension tabs through back and forward', async () => {
    renderRoute('#/extensions', { copy_watcher: false, copy_trading: true, stocks: true })
    expect(await screen.findByTestId('copy-module-view')).toBeTruthy()
    fireEvent.click(screen.getByTestId('ext-tab-stock'))
    expect(await screen.findByTestId('stock-module-view')).toBeTruthy()
    expect(window.location.hash).toBe('#/extensions/stock')

    window.history.back()
    await waitFor(() => expect(window.location.hash).toBe('#/extensions'))
    expect(await screen.findByTestId('copy-module-view')).toBeTruthy()

    window.history.forward()
    expect(await screen.findByTestId('stock-module-view')).toBeTruthy()
    expect(window.location.hash).toBe('#/extensions/stock')

    window.location.hash = '#/extensions/watcher'
    expect(await screen.findByTestId('overview-page')).toBeTruthy()
    window.history.back()
    expect(await screen.findByTestId('stock-module-view')).toBeTruthy()
    window.history.forward()
    expect(await screen.findByTestId('overview-page')).toBeTruthy()
    expect(window.location.hash).toBe('#/overview')
  })
})

describe('OpenTradeLedger Full 6-Page Integration', () => {
  it('navigates all 6 pages, shows explicit entry & exit fee cards, supports i18n/privacy/polarity, and exposes OKX & Bybit adapters', async () => {
    let curSettings = { ...mockSettings }
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input)
      if (url.startsWith('/api/v1/dashboard')) {
        return new Response(JSON.stringify(mockDashboard), { status: 200 })
      }
      if (url.startsWith('/api/v1/settings')) {
        if (init?.method === 'PUT' && init.body) {
          curSettings = { ...curSettings, ...JSON.parse(String(init.body)) }
        }
        return new Response(JSON.stringify(curSettings), { status: 200 })
      }
      if (url.startsWith('/api/v1/exchanges')) {
        return new Response(JSON.stringify({ adapters: mockAdapters }), { status: 200 })
      }
      if (url.startsWith('/api/v1/fx-rates')) {
        return new Response(
          JSON.stringify({
            base: 'USD',
            source: 'mock-fx',
            updated_at: '2026-11-23 21:00',
            rates: { USDT: 1, USD: 1, CNY: 7.0, GBP: 0.8, EUR: 0.9, HKD: 7.8, JPY: 150 },
          }),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/version-check')) {
        return new Response(
          JSON.stringify({
            current_version: '1.2.0',
            latest_version: '1.3.0',
            update_available: true,
            check_enabled: true,
            github_repo: 'KoalaPro/OpenTradeLedger',
            release_url: 'https://github.com/KoalaPro/OpenTradeLedger/releases/tag/v1.3.0',
            release_name: 'v1.3.0 — NAS Auto Update',
            release_notes: '- GHCR multi-arch images\n- In-app version alert',
            published_at: '2026-11-24 12:00',
            checked_sec: 1795492800,
            checked_at: '2026-11-24 12:05',
            stale: false,
            error: '',
            error_zh: '',
          }),
          { status: 200 },
        )
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })

    render(<App />)

    await waitFor(() => expect(screen.getByTestId('overview-page')).toBeTruthy())
    expect(screen.getByTestId('brand-title').textContent).toBe('交易账本')

    // Clicking KPI card opens standalone Velvet floating modal cleanly (zero helper button clutter)
    fireEvent.click(screen.getByTestId('kpi-whole-pnl'))
    expect(screen.getByTestId('reconcile-drawer').textContent).toContain('合约实收净盈亏')

    // Trades page displays explicit Entry Fee and Exit Fee cards
    fireEvent.click(screen.getByTestId('nav-trades'))
    await waitFor(() => expect(screen.getByTestId('trades-page')).toBeTruthy())
    expect(screen.getByTestId('entry-leg-fee-card').textContent).toContain('-2.500 U')
    expect(screen.getByTestId('entry-leg-fee-card').textContent).toContain('-1.625 U')
    expect(screen.getByTestId('exit-leg-fee-card').textContent).toContain('-5.500 U')
    expect(screen.getByTestId('exit-leg-fee-card').textContent).toContain('-3.575 U')

    // Fees & AI page renders comparison matrix and clean Markdown without raw asterisks
    fireEvent.click(screen.getByTestId('nav-fees'))
    await waitFor(() => expect(screen.getByTestId('fees-ai-page')).toBeTruthy())
    expect(screen.getByTestId('fee-matrix-section').textContent).toContain('OKX')
    expect(screen.getByTestId('ai-stale-banner')).toBeTruthy()
    expect(screen.getByTestId('fees-ai-page').textContent).not.toContain('*major pairs*')

    // Extensions page opens on Public Radar first, then switches to Copy & Stocks
    fireEvent.click(screen.getByTestId('nav-extensions'))
    await waitFor(() => expect(screen.getByTestId('public-watcher-view')).toBeTruthy())
    fireEvent.click(screen.getByTestId('ext-tab-copy'))
    await waitFor(() => expect(screen.getByRole('table', { name: '逐笔明细' })).toBeTruthy())
    expect(screen.queryByRole('link', { name: /查看成本与复盘中的返佣/ })).toBeNull()
    fireEvent.click(screen.getByTestId('ext-tab-stock'))
    await waitFor(() => expect(screen.getByTestId('stock-module-view')).toBeTruthy())
    expect(screen.queryByTestId('stock-perps-fullwidth')).toBeNull()

    // Settings page shows OKX & Bybit adapters and toggles locale & privacy
    fireEvent.click(screen.getByTestId('nav-settings'))
    await waitFor(() => expect(screen.getByTestId('settings-page')).toBeTruthy())
    expect(screen.getByTestId('adapter-card-okx')).toBeTruthy()
    expect(screen.getByTestId('adapter-card-bybit')).toBeTruthy()

    fireEvent.click(screen.getByTestId('privacy-toggle-btn'))
    expect(document.documentElement.dataset.privacy).toBe('on')

    fireEvent.click(screen.getByTestId('locale-toggle-btn'))
    await waitFor(() => expect(screen.getByTestId('brand-title').textContent).toBe('OpenTradeLedger'))

    // Currency switch converts values using live FX rates (CNY x7.0)
    fireEvent.click(screen.getByTestId('nav-overview'))
    await waitFor(() => expect(screen.getByTestId('overview-page')).toBeTruthy())
    fireEvent.change(screen.getByTestId('currency-selector'), { target: { value: 'CNY' } })
    await waitFor(() => expect(screen.getByTestId('kpi-equity').textContent).toContain('¥172,763.50'))
    // Switch to GBP (x0.8)
    fireEvent.change(screen.getByTestId('currency-selector'), { target: { value: 'GBP' } })
    await waitFor(() => expect(screen.getByTestId('kpi-equity').textContent).toContain('£19,744.40'))
  })

  it('never shows Connected when an exchange API errors, displays the error reason, and supports NAS password setup + Ceremony C', async () => {
    let setupDone = false
    const liveDash = { ...mockDashboard, demo_mode: false }
    const adaptersWithError: ExchangeAdapterInfo[] = [
      {
        venue_id: 'binance',
        display_name: 'Binance',
        display_name_zh: '币安',
        color_token: 'binance',
        requires_passphrase: false,
        capabilities: {},
        docs_url: '',
        api_base_url: 'https://api.binance.com',
        configured: true,
        credential: {
          venue_id: 'binance',
          label: 'Binance Main',
          masked_api_key: 'abcd…9876',
          has_passphrase: false,
          enabled: true,
        },
        health: {
          status: 'error',
          last_attempt_ms: 1732291200000,
          last_ok_ms: 0,
          error_code: 'AUTH_OR_IP_REJECTED',
          error_reason: 'Invalid API key or IP not whitelisted',
          error_reason_zh: 'API Key 无效或当前出口 IP 未加入白名单',
          raw_error: 'HTTP 401: -2015 Invalid API-key, IP, or permissions',
        },
      },
      {
        venue_id: 'gate',
        display_name: 'Gate',
        display_name_zh: 'Gate',
        color_token: 'gate',
        requires_passphrase: false,
        capabilities: {},
        docs_url: '',
        api_base_url: 'https://api.gateio.ws',
        configured: true,
        credential: {
          venue_id: 'gate',
          label: 'Gate Live',
          masked_api_key: 'efgh…4321',
          has_passphrase: false,
          enabled: true,
        },
        health: {
          status: 'connected',
          last_attempt_ms: 1732291200000,
          last_ok_ms: 1732291200000,
          error_code: '',
          error_reason: '',
          error_reason_zh: '',
          raw_error: '',
        },
      },
    ]

    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      const url = String(input)
      if (url.startsWith('/api/v1/auth/status')) {
        return new Response(
          JSON.stringify(
            setupDone
              ? { initialized: true, enabled: true, authenticated: true, require_setup: false, can_skip: true }
              : { initialized: false, enabled: false, authenticated: false, require_setup: true, can_skip: true },
          ),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/auth/setup')) {
        setupDone = true
        return new Response(
          JSON.stringify({ ok: true, initialized: true, enabled: true, authenticated: true, require_setup: false, can_skip: true }),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/dashboard')) {
        return new Response(JSON.stringify(liveDash), { status: 200 })
      }
      if (url.startsWith('/api/v1/settings')) {
        return new Response(JSON.stringify(mockSettings), { status: 200 })
      }
      if (url.startsWith('/api/v1/exchanges')) {
        return new Response(JSON.stringify({ adapters: adaptersWithError, error_count: 1 }), { status: 200 })
      }
      if (url.startsWith('/api/v1/fx-rates')) {
        return new Response(
          JSON.stringify({
            base: 'USD',
            source: 'mock-fx',
            updated_at: '2026-11-23 21:00',
            rates: { USDT: 1, USD: 1, CNY: 7.0, GBP: 0.8, EUR: 0.9, HKD: 7.8, JPY: 150 },
          }),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/version-check')) {
        return new Response(
          JSON.stringify({
            current_version: '1.2.0',
            latest_version: '1.3.0',
            update_available: true,
            check_enabled: true,
            github_repo: 'KoalaPro/OpenTradeLedger',
            release_url: 'https://github.com/KoalaPro/OpenTradeLedger/releases/tag/v1.3.0',
            release_name: 'v1.3.0 — NAS Auto Update',
            release_notes: '- GHCR multi-arch images\n- In-app version alert',
            published_at: '2026-11-24 12:00',
            checked_sec: 1795492800,
            checked_at: '2026-11-24 12:05',
            stale: false,
            error: '',
            error_zh: '',
          }),
          { status: 200 },
        )
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })

    render(<App />)

    // 1. First-time NAS setup card appears before dashboard
    await waitFor(() => expect(screen.getByTestId('auth-setup-card')).toBeTruthy())
    fireEvent.change(screen.getByTestId('auth-password-input'), { target: { value: 'naspass123' } })
    fireEvent.change(screen.getByTestId('auth-confirm-input'), { target: { value: 'naspass123' } })
    fireEvent.click(screen.getByTestId('auth-submit-btn'))

    // 2. Ceremony C overlay renders and dashboard unlocks underneath
    await waitFor(() => expect(screen.getByTestId('overview-page')).toBeTruthy())
    expect(screen.getByTestId('sidebar-lock-btn')).toBeTruthy()
    await waitFor(() => expect(screen.getByTestId('sidebar-update-badge').textContent).toContain('v1.3.0'))

    // 3. TopBar displays clickable API error badge & clicking it navigates to Settings
    const errPill = screen.getByTestId('topbar-exchange-error-badge')
    expect(errPill.textContent).toContain('1 个交易所 API 报错')
    fireEvent.click(errPill)

    await waitFor(() => expect(screen.getByTestId('settings-page')).toBeTruthy())
    // Binance errored -> shows 连接报错 (NOT 已连接!) + diagnostic reason + raw API error
    expect(screen.getByTestId('adapter-status-binance').textContent).toContain('连接报错')
    expect(screen.getByTestId('adapter-status-binance').textContent).not.toContain('已连接')
    expect(screen.getByTestId('adapter-error-box-binance').textContent).toContain('未加入白名单')
    expect(screen.getByTestId('adapter-error-box-binance').textContent).toContain('-2015')
    // Gate succeeded -> shows 已连接
    expect(screen.getByTestId('adapter-status-gate').textContent).toContain('已连接')
    // Security password management card & Version Update card are rendered
    expect(screen.getByTestId('security-password-card')).toBeTruthy()
    expect(screen.getByTestId('version-update-card')).toBeTruthy()
    expect(screen.getByTestId('version-status-badge').textContent).toContain('v1.3.0')
    expect(screen.getByTestId('version-release-box').textContent).toContain('GHCR multi-arch images')
    expect(screen.getByTestId('one-click-upgrade-btn')).toBeTruthy()
    fireEvent.click(screen.getByTestId('manual-upgrade-guide-toggle'))
    expect(screen.getByTestId('copy-nas-upgrade-cmd')).toBeTruthy()
  })
})

describe('ledger access and settings races', () => {
  function pause() {
    let resume!: () => void
    const pending = new Promise<void>(resolve => { resume = resolve })
    return { pending, resume }
  }

  function serve(overrides: (path: string, init?: RequestInit) => Promise<Response | void>) {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const path = String(input).split('?')[0]
      const custom = await overrides(path, init)
      if (custom) return custom
      if (path === '/api/v1/auth/status') return Response.json({ authenticated: true, enabled: true, explicit_demo_mode: false })
      if (path === '/api/v1/settings') return Response.json(mockSettings)
      if (path === '/api/v1/exchanges') return Response.json({ adapters: mockAdapters })
      if (path === '/api/v1/fx-rates') return Response.json({ rates: { EUR: 0.9, CNY: 7, USDT: 1 } })
      if (path === '/api/v1/dashboard') return Response.json({ ...mockDashboard, demo_mode: false })
      return Response.json({ ok: true })
    })
    render(<App />)
  }

  it('shows the password change receipt after reloading private settings', async () => {
    let loads = 0
    serve(async path => {
      if (path === '/api/v1/auth/change-password') return Response.json({ authenticated: true, enabled: true, ok: true })
      if (path === '/api/v1/settings') {
        loads++
        return Response.json(mockSettings)
      }
    })
    fireEvent.click(await screen.findByTestId('nav-settings'))
    fireEvent.change(await screen.findByTestId('sec-current-pwd'), { target: { value: 'old password' } })
    fireEvent.change(screen.getByTestId('sec-new-pwd'), { target: { value: 'new password' } })
    const initialLoads = loads
    fireEvent.click(screen.getByTestId('sec-save-pwd-btn'))
    await waitFor(() => expect(loads).toBeGreaterThan(initialLoads))
    await screen.findByTestId('sec-current-pwd')
    expect((await screen.findByTestId('settings-ok-banner')).textContent).toContain('访问密码已修改（其他旧会话已自动失效）')
    expect((screen.getByTestId('sec-current-pwd') as HTMLInputElement).value).toBe('')
  })

  it('refreshes another device after onboarding and sync without starting an exchange sync', async () => {
    vi.useFakeTimers()
    let account = 'empty'
    let synced = 0
    let dashboardReads = 0
    let exchangeReads = 0
    const paths: string[] = []
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    try {
      await act(async () => {
        serve(async path => {
          paths.push(path)
          if (path === '/api/v1/auth/status') {
            return Response.json({ authenticated: true, explicit_demo_mode: false, account_revision: account, last_sync_ms: synced })
          }
          if (path === '/api/v1/dashboard') {
            dashboardReads++
            return Response.json({
              ...mockDashboard, demo_mode: false,
              summary: { ...mockDashboard.summary, total_equity_usd: synced },
            })
          }
          if (path === '/api/v1/exchanges') exchangeReads++
        })
      })
      const initialReads = dashboardReads
      const initialAccounts = exchangeReads
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(dashboardReads).toBe(initialReads)
      account = 'first-wallet'
      synced = 75
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(screen.getByTestId('kpi-equity').textContent).toContain('75.00')
      expect(exchangeReads).toBeGreaterThan(initialAccounts)
      visibility.mockReturnValue('hidden')
      fireEvent(document, new Event('visibilitychange'))
      const hiddenRequests = paths.length
      synced = 99
      await act(async () => { await vi.advanceTimersByTimeAsync(30000) })
      expect(paths.length).toBe(hiddenRequests)
      visibility.mockReturnValue('visible')
      await act(async () => { fireEvent(document, new Event('visibilitychange')) })
      expect(screen.getByTestId('kpi-equity').textContent).toContain('99.00')
      expect(paths).not.toContain('/api/v1/sync')
    } finally {
      visibility.mockRestore()
      vi.useRealTimers()
    }
  })

  it('refreshes the Gate master’s open transfer view after a background sync with the same credentials', async () => {
    vi.useFakeTimers()
    let synced = 1
    try {
      await act(async () => {
        serve(async path => {
          if (path === '/api/v1/auth/status') {
            return Response.json({ authenticated: true, explicit_demo_mode: false, account_revision: 'same', last_sync_ms: synced })
          }
          if (path === '/api/v1/dashboard') return Response.json({ ...mockDashboard, demo_mode: false })
          if (path === '/api/v1/exchanges') return Response.json({ adapters: [{
            venue_id: 'gate', display_name: 'Gate', display_name_zh: 'Gate', configured: true,
            accounts: [{
              account_id: 'gate', adapter_id: 'gate', configured: true, account_role: 'master',
              gate_subaccounts: { status: 'ok', accounts: [{
                name: '结算子账户', masked_uid: '12***78', connected: false, balances_status: 'ok', balances: [],
                transfers_status: 'ok', transfers: [
                  { record_id: '1', time_ms: 1735689600000, amount: String(synced), currency: 'BTC', direction: 'to' },
                ],
              }] },
            }],
          }] })
        })
      })
      await act(async () => { fireEvent.click(screen.getByTestId('nav-settings')) })
      fireEvent.click(screen.getByRole('button', { name: /子账户与划转/ }))
      expect(screen.getByRole('dialog').textContent).toContain('1 BTC')
      synced = 2
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(screen.getByRole('dialog').textContent).toContain('2 BTC')
    } finally {
      vi.useRealTimers()
    }
  })

  it('lets a slow dashboard finish and coalesces newer NAS syncs', async () => {
    vi.useFakeTimers()
    let synced = 0
    const reads: number[] = []
    const slow = pause()
    try {
      await act(async () => {
        serve(async path => {
          if (path === '/api/v1/auth/status') {
            return Response.json({ authenticated: true, explicit_demo_mode: false, account_revision: 'same', last_sync_ms: synced })
          }
          if (path === '/api/v1/dashboard') {
            const at = synced
            reads.push(at)
            if (at === 1) await slow.pending
            return Response.json({ ...mockDashboard, demo_mode: false, summary: { ...mockDashboard.summary, total_equity_usd: at } })
          }
        })
      })
      for (synced = 1; synced <= 3; synced++) {
        await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      }
      expect(reads).toEqual([0, 1])
      synced = 3
      await act(async () => { slow.resume() })
      expect(reads).toEqual([0, 1, 3])
      expect(screen.getByTestId('kpi-equity').textContent).toContain('3.00')
    } finally {
      slow.resume()
      vi.useRealTimers()
    }
  })

  it.each(['dashboard', 'exchanges'])('retries a failed %s read on the next check without another NAS mutation', async resource => {
    vi.useFakeTimers()
    let changed = false
    let attempts = 0
    try {
      await act(async () => {
        serve(async path => {
          if (path === '/api/v1/auth/status') {
            return Response.json({ authenticated: true, account_revision: changed && resource === 'exchanges' ? 'new' : 'old', last_sync_ms: changed ? 2 : 1 })
          }
          if (changed && path === '/api/v1/' + resource && ++attempts === 1) {
            return Response.json({ detail: 'Temporary read error' }, { status: 503 })
          }
          if (path === '/api/v1/dashboard') {
            return Response.json({ ...mockDashboard, demo_mode: false, summary: { ...mockDashboard.summary, total_equity_usd: changed ? 99 : 1 } })
          }
        })
      })
      changed = true
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(attempts).toBe(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(attempts).toBe(2)
      expect(screen.getByTestId('kpi-equity').textContent).toContain('99.00')
    } finally {
      vi.useRealTimers()
    }
  })

  it('withholds ledger details until the saved privacy preference arrives', async () => {
    const settings = pause()
    const dashboard = pause()
    serve(async path => {
      if (path === '/api/v1/settings') {
        await settings.pending
        return Response.json({ ...mockSettings, privacy_mode: true })
      }
      if (path === '/api/v1/dashboard') dashboard.resume()
    })
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/v1/dashboard'), expect.anything()))
    await dashboard.pending
    await act(async () => {})
    expect(screen.queryByTestId('kpi-equity')).toBeNull()
    settings.resume()
    await screen.findByTestId('kpi-equity')
    expect(document.documentElement.dataset.privacy).toBe('on')
  })

  it('closes a private portal on an auth-required response from a directly invoked API', async () => {
    serve(async path => {
      if (path === '/api/v1/exchanges/verify') return Response.json({ auth_required: true }, { status: 401 })
    })
    fireEvent.click(await screen.findByTestId('kpi-whole-pnl'))
    expect(screen.getByTestId('reconcile-drawer')).toBeTruthy()
    await act(async () => {
      await expect(api.verifyExchange({ venue_id:'okx', label:'fixture', api_key:'mock', api_secret:'mock' })).rejects.toThrow()
    })
    expect(screen.queryByTestId('reconcile-drawer')).toBeNull()
    expect(screen.queryByTestId('otl-root')).toBeNull()
    expect(screen.getByTestId('auth-login-card')).toBeTruthy()
  })

  it('revalidates on resume when a tab missed a mode or logout announcement', async () => {
    let demo = false
    let locked = false
    serve(async path => {
      if (path === '/api/v1/auth/status') return Response.json({ authenticated: !locked, enabled: true, explicit_demo_mode: demo })
      if (path === '/api/v1/dashboard') return Response.json({ ...mockDashboard, demo_mode: demo })
    })
    fireEvent.click(await screen.findByTestId('kpi-whole-pnl'))
    demo = true
    fireEvent(window, new Event('focus'))
    await screen.findByTestId('demo-mode-badge')
    expect(screen.queryByTestId('reconcile-drawer')).toBeNull()
    locked = true
    fireEvent(document, new Event('visibilitychange'))
    await screen.findByTestId('auth-login-card')
    expect(screen.queryByTestId('kpi-equity')).toBeNull()
  })

  it('keeps a requested lock through focus and reload if logout could not reach the server', async () => {
    serve(async path => {
      if (path === '/api/v1/auth/logout') throw new Error('Offline')
      if (path === '/api/v1/auth/login') return Response.json({ enabled: true, authenticated: true })
    })
    await screen.findByTestId('kpi-equity')
    fireEvent.click(screen.getByTestId('sidebar-lock-btn'))
    await screen.findByText('本页已遮住，服务端锁定尚未确认。')
    await act(async () => { fireEvent(window, new Event('focus')) })
    expect(screen.queryByTestId('otl-root')).toBeNull()
    cleanup()
    render(<App />)
    await screen.findByTestId('auth-login-card')
    fireEvent.change(screen.getByTestId('auth-password-input'), { target: { value: 'fixture-password' } })
    fireEvent.click(screen.getByTestId('auth-submit-btn'))
    await screen.findByTestId('kpi-equity')
  })

  it('offers a retry after a suspended session check times out', async () => {
    let offline = false
    serve(async (path, init) => {
      if (path === '/api/v1/auth/status' && offline) {
        await new Promise<void>((_, reject) => init?.signal?.addEventListener('abort', () => reject(new Error('timeout'))))
      }
    })
    await screen.findByTestId('kpi-equity')
    vi.useFakeTimers()
    try {
      offline = true
      fireEvent(window, new Event('focus'))
      expect(document.documentElement.dataset.sessionCheck).toBe('pending')
      expect(screen.getByTestId('session-check-status').textContent).toContain('正在核对账本')
      await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
      expect(screen.queryByTestId('otl-root')).toBeNull()
      expect(document.documentElement.dataset.sessionCheck).toBeUndefined()
      offline = false
      fireEvent.click(screen.getByRole('button', { name: /重试/ }))
    } finally {
      vi.useRealTimers()
    }
    await screen.findByTestId('kpi-equity')
  })

  it('keeps new settings visible when the previous ledger has a late currency write', async () => {
    const oldWrite = pause()
    const newWrite = pause()
    let demo = false
    serve(async (path, init) => {
      if (path === '/api/v1/auth/status') return Response.json({ authenticated: true, explicit_demo_mode: demo })
      if (path === '/api/v1/dashboard') return Response.json({ ...mockDashboard, demo_mode: demo })
      if (path === '/api/v1/settings' && init?.method === 'PUT') {
        const { display_currency } = JSON.parse(String(init.body))
        await (display_currency === 'CNY' ? oldWrite : newWrite).pending
        return Response.json({ ...mockSettings, display_currency })
      }
    })
    await screen.findByTestId('kpi-equity')
    const selector = () => screen.getByTestId('currency-selector') as HTMLSelectElement
    fireEvent.change(selector(), { target: { value: 'CNY' } })
    await act(async () => {})
    demo = true
    fireEvent(window, new Event('focus'))
    await screen.findByTestId('demo-mode-badge')
    expect(selector().value).toBe('USDT')
    fireEvent.change(selector(), { target: { value: 'EUR' } })
    await act(async () => { oldWrite.resume() })
    expect(selector().value).toBe('EUR')
    await act(async () => { newWrite.resume() })
    expect(selector().value).toBe('EUR')
  })

  it('ignores an old 401 delivered after a new ledger has loaded', async () => {
    const slow = pause()
    let demo = false
    serve(async path => {
      if (path === '/api/v1/auth/status') return Response.json({ authenticated: true, explicit_demo_mode: demo })
      if (path === '/api/v1/dashboard') return Response.json({ ...mockDashboard, demo_mode: demo })
      if (path === '/api/v1/exchanges/verify') {
        await slow.pending
        return Response.json({ auth_required: true }, { status: 401 })
      }
    })
    await screen.findByTestId('kpi-equity')
    const pending = api.verifyExchange({ venue_id: 'okx', label: 'old', api_key: 'fixture', api_secret: 'fixture' })
    demo = true
    fireEvent(window, new Event('focus'))
    await screen.findByTestId('demo-mode-badge')
    await act(async () => { slow.resume(); await expect(pending).rejects.toThrow() })
    expect(screen.queryByTestId('auth-login-card')).toBeNull()
    expect(screen.getByTestId('demo-mode-badge')).toBeTruthy()
  })

  it('keeps the last currency selection visible and persisted after a slow first write', async () => {
    const slow = pause()
    const started = pause()
    let stored = 'USDT'
    serve(async (path, init) => {
      if (path === '/api/v1/settings' && init?.method === 'PUT') {
        const currency = JSON.parse(String(init.body)).display_currency
        if (currency === 'CNY') {
          started.resume()
          await slow.pending
        }
        stored = currency
        return Response.json({ ...mockSettings, display_currency: currency })
      }
    })
    await screen.findByTestId('kpi-equity')
    const selector = screen.getByTestId('currency-selector') as HTMLSelectElement
    fireEvent.change(selector, { target: { value: 'CNY' } })
    await started.pending
    fireEvent.change(selector, { target: { value: 'EUR' } })
    expect(selector.value).toBe('EUR')
    await act(async () => { slow.resume() })
    await waitFor(() => expect(stored).toBe('EUR'))
    expect(selector.value).toBe('EUR')
    expect(screen.getByTestId('kpi-equity').textContent).toContain('€')
  })
})
