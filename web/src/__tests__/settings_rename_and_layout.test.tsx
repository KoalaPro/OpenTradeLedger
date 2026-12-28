import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { I18nProvider } from '../i18n'
import { api } from '../lib/api'
import { CurrencyProvider, DEFAULT_FX } from '../lib/currency'
import type { DashboardData, ExchangeAdapterInfo, UserSettings } from '../lib/types'
import { SettingsPage } from '../pages/SettingsPage'

class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as unknown as { ResizeObserver: typeof ResizeObserverMock }).ResizeObserver = ResizeObserverMock

const baseSettings: UserSettings = {
  locale: 'zh-CN',
  theme: 'obsidian',
  polarity: 'cn',
  display_currency: 'USDT',
  privacy_mode: false,
  update_check_enabled: true,
  goal_enabled: false,
  goal_target_usd: null,
  goal_label: '',
  ai_base_url: '',
  ai_api_key: '',
  ai_model: '',
  copy_watcher_targets: [],
  modules: { copy_watcher: true, copy_trading: true, stocks: true },
  notifications: { bark_server_url: 'https://api.day.app', bark_push_key: '' },
}

const sampleAdapters: ExchangeAdapterInfo[] = [
  {
    venue_id: 'gate',
    display_name: 'Gate',
    display_name_zh: 'Gate',
    color_token: 'gate',
    requires_passphrase: false,
    capabilities: { futures: true },
    docs_url: '',
    api_base_url: 'https://api.gateio.ws',
    configured: true,
    accounts: [
      {
        account_id: 'gate',
        adapter_id: 'gate',
        label: 'Gate',
        configured: true,
        credential: {
          venue_id: 'gate',
          account_id: 'gate',
          label: 'Gate',
          masked_api_key: 'g1...aa',
          has_passphrase: false,
          enabled: true,
          revision: 'rev-gate-1',
        },
        health: {
          status: 'connected',
          last_attempt_ms: 1,
          last_ok_ms: 1,
          error_code: '',
          error_reason: '',
          error_reason_zh: '',
          raw_error: '',
        },
      },
      {
        account_id: 'gate__sub01',
        adapter_id: 'gate',
        label: 'Gate',
        configured: true,
        credential: {
          venue_id: 'gate__sub01',
          account_id: 'gate__sub01',
          label: 'Gate',
          masked_api_key: 'g2...bb',
          has_passphrase: false,
          enabled: true,
          revision: 'rev-gate-2',
        },
        health: {
          status: 'connected',
          last_attempt_ms: 1,
          last_ok_ms: 1,
          error_code: '',
          error_reason: '',
          error_reason_zh: '',
          raw_error: '',
        },
      },
    ],
  },
  {
    venue_id: 'bybit',
    display_name: 'Bybit',
    display_name_zh: 'Bybit',
    color_token: 'bybit',
    requires_passphrase: false,
    capabilities: { futures: true },
    docs_url: '',
    api_base_url: 'https://api.bybit.com',
    configured: false,
  },
]

const makeDashboard = (gateName: string): DashboardData => ({
  demo_mode: false,
  read_only: true,
  last_sync_ms: 1732291200000,
  syncing: false,
  range_key: 'all',
  available_months: ['2026-11'],
  available_symbols: ['ETH_USDT'],
  summary: {
    total_equity_usd: 5000,
    net_principal_usd: 4500,
    whole_net_pnl_usd: 500,
    whole_roi_pct: 11.1,
    futures_net_pnl_usd: 500,
    futures_book_pnl_usd: 500,
    trade_count: 1,
    all_time_trade_count: 1,
    win_rate_pct: 100,
    total_fee_usd: 4,
    total_rebate_usd: 2,
    total_discount_saved_usd: 0,
    net_fee_usd: 2,
    combined_relief_pct: 50,
    potential_maker_savings_usd: 1,
    max_drawdown_usd: 0,
  },
  exchanges: [
    {
      venue_id: 'gate',
      display_name: gateName,
      display_name_zh: gateName,
      color_token: 'gate',
      connected: true,
      equity_usd: 5000,
      net_principal_usd: 4500,
      net_pnl_usd: 500,
      available_margin_usd: 4000,
      trade_count: 1,
      rebate_rate_pct: 50,
      discount_rate_pct: 0,
      capabilities: { futures: true },
    },
  ],
  open_positions: [],
  spot_holdings: [
    {
      venue_id: 'gate',
      venue_name: gateName,
      venue_name_zh: gateName,
      color_token: 'gate',
      asset: 'ETH',
      qty: 1,
      price_usd: 3000,
      market_value_usd: 3000,
      wallet_type: 'UNIFIED',
    },
  ],
  trades: [],
  reconciliation: {
    net_principal_usd: 4500,
    total_equity_usd: 5000,
    net_pnl_usd: 500,
    residual_usd: 0,
    items: [],
  },
  equity_curve: [],
  calendar_days: [],
  symbol_attribution: [],
  fee_matrix: [],
  goal: null,
  ai_review: {
    generated_at: '2026-11-24 12:00:00 UTC',
    generated_ms: 1732291200000,
    model: 'local-actuarial',
    equity_snapshot_usd: 5000,
    stale: false,
    highlights: [],
    markdown_commentary: '',
  },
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
      fee_rate_range: '',
      venue_fee_rates: [],
      holdings: [],
      cash_ledger: [],
      perpetuals: [],
    },
  },
})

describe('Settings Plan B layout, account rename, and periodic version check', () => {
  beforeEach(() => {
    window.localStorage?.clear?.()
    window.location.hash = ''
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('collapses unconfigured exchanges when connected accounts exist and allows expanding them', () => {
    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <SettingsPage
            settings={baseSettings}
            adapters={sampleAdapters}
            demoMode={false}
            onUpdateSettings={async () => {}}
            onUpsertExchange={async () => {}}
            onRenameExchange={async () => {}}
            onDeleteExchange={async () => {}}
            onTestExchange={async () => {}}
            onToggleDemo={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    const toggleBtn = screen.getByTestId('toggle-unconfigured-adapters-btn')
    const panel = screen.getByTestId('unconfigured-adapters-panel')
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false')
    expect(panel.className).not.toContain('is-open')

    fireEvent.click(toggleBtn)
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('true')
    expect(panel.className).toContain('is-open')

    // Clicking a lower section highlights it; scrolling back to top restores Exchanges as active
    const secNav = screen.getByTestId('settings-nav-sec-security')
    const exNav = screen.getByTestId('settings-nav-sec-exchanges')
    fireEvent.click(secNav)
    expect(secNav.getAttribute('aria-current')).toBe('location')

    // Fast-forward past click scroll-lock and scroll back to top
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 1000)
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      cb(0)
      return 1
    })
    Object.defineProperty(window, 'scrollY', { value: 0, configurable: true })
    fireEvent.scroll(window)
    expect(exNav.getAttribute('aria-current')).toBe('location')
  })

  it('renames Gate #1 via modal and updates account display names across overview page', async () => {
    let customLabel = 'Gate'
    let gateDisplay = 'Gate #1'

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input)
      const method = init?.method || 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined

      if (url.startsWith('/api/v1/auth/status')) {
        return new Response(
          JSON.stringify({ initialized: true, enabled: false, authenticated: true, require_setup: false }),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/settings')) {
        return new Response(JSON.stringify(baseSettings), { status: 200 })
      }
      if (url === '/api/v1/exchanges/gate/label' && method === 'PATCH') {
        customLabel = body.label
        gateDisplay = customLabel ? `Gate · ${customLabel}` : 'Gate #1'
        return new Response(JSON.stringify({ ok: true, account_id: 'gate', label: customLabel }), { status: 200 })
      }
      if (url.startsWith('/api/v1/exchanges')) {
        const nextAdapters = sampleAdapters.map(ad =>
          ad.venue_id !== 'gate'
            ? ad
            : {
                ...ad,
                accounts: ad.accounts?.map(a =>
                  a.account_id !== 'gate'
                    ? a
                    : { ...a, label: customLabel, credential: { ...a.credential!, label: customLabel } },
                ),
              },
        )
        return new Response(JSON.stringify({ adapters: nextAdapters, error_count: 0 }), { status: 200 })
      }
      if (url.startsWith('/api/v1/dashboard')) {
        return new Response(JSON.stringify(makeDashboard(gateDisplay)), { status: 200 })
      }
      if (url.startsWith('/api/v1/version-check')) {
        return new Response(
          JSON.stringify({
            current_version: '1.4.47',
            latest_version: '1.4.47',
            update_available: false,
            check_enabled: true,
            github_repo: 'KoalaPro/OpenTradeLedger',
            release_url: 'https://github.com/KoalaPro/OpenTradeLedger/releases',
            checked_sec: Math.floor(Date.now() / 1000),
            checked_at: '2026-12-28 19:10',
          }),
          { status: 200 },
        )
      }
      return new Response(JSON.stringify({ ok: true, rates: DEFAULT_FX.rates }), { status: 200 })
    })

    render(<App />)
    await waitFor(() => expect(screen.getByTestId('overview-page')).toBeTruthy())
    expect(screen.getByTestId('overview-page').textContent).toContain('Gate #1')

    fireEvent.click(screen.getByTestId('nav-settings'))
    await waitFor(() => expect(screen.getByTestId('settings-page')).toBeTruthy())

    fireEvent.click(screen.getByTestId('rename-adapter-gate'))
    const input = await screen.findByTestId('rename-exchange-input')
    fireEvent.change(input, { target: { value: '主力趋势号' } })
    fireEvent.click(screen.getByTestId('save-rename-exchange-btn'))

    await waitFor(() => expect(screen.queryByTestId('rename-exchange-modal')).toBeNull())
    expect(screen.getByTestId('account-row-gate').textContent).toContain('主力趋势号')

    fireEvent.click(screen.getByTestId('nav-overview'))
    await waitFor(() => expect(screen.getByTestId('overview-page').textContent).toContain('Gate · 主力趋势号'))
  })

  it('automatically re-checks version when tab becomes visible after 6 hours', async () => {
    const staleCheckedSec = Math.floor(Date.now() / 1000) - 7 * 3600
    const verSpy = vi.spyOn(api, 'getVersionCheck')
      .mockResolvedValueOnce({
        current_version: '1.4.47',
        latest_version: '1.4.47',
        update_available: false,
        check_enabled: true,
        github_repo: 'KoalaPro/OpenTradeLedger',
        release_url: 'https://github.com/KoalaPro/OpenTradeLedger/releases',
        release_name: 'v1.4.47',
        release_notes: '',
        published_at: '',
        checked_sec: staleCheckedSec,
        checked_at: '2026-12-28 12:00',
        stale: false,
        error: '',
        error_zh: '',
      })
      .mockResolvedValueOnce({
        current_version: '1.4.47',
        latest_version: '1.4.48',
        update_available: true,
        check_enabled: true,
        github_repo: 'KoalaPro/OpenTradeLedger',
        release_url: 'https://github.com/KoalaPro/OpenTradeLedger/releases',
        release_name: 'v1.4.48',
        release_notes: '',
        published_at: '',
        checked_sec: Math.floor(Date.now() / 1000),
        checked_at: '2026-12-28 19:20',
        stale: false,
        error: '',
        error_zh: '',
      })

    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      const url = String(input)
      if (url.startsWith('/api/v1/auth/status')) {
        return new Response(
          JSON.stringify({ initialized: true, enabled: false, authenticated: true, require_setup: false }),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/v1/settings')) {
        return new Response(JSON.stringify(baseSettings), { status: 200 })
      }
      if (url.startsWith('/api/v1/exchanges')) {
        return new Response(JSON.stringify({ adapters: sampleAdapters, error_count: 0 }), { status: 200 })
      }
      if (url.startsWith('/api/v1/dashboard')) {
        return new Response(JSON.stringify(makeDashboard('Gate #1')), { status: 200 })
      }
      return new Response(JSON.stringify({ ok: true, rates: DEFAULT_FX.rates }), { status: 200 })
    })

    render(<App />)
    await waitFor(() => expect(verSpy).toHaveBeenCalledTimes(1))

    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })

    await waitFor(() => expect(verSpy).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByTestId('sidebar-update-badge').textContent).toContain('v1.4.48'))
  })
})
