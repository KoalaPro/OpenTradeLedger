import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { I18nProvider } from '../i18n'
import { CurrencyProvider, DEFAULT_FX } from '../lib/currency'
import { BarkNotificationRules } from '../components/settings/BarkNotificationRules'
import { api } from '../lib/api'
import { createChartReader } from '../components/LeadPerformancePanel'
import { ExtensionsPage } from '../pages/ExtensionsPage'
import { SettingsPage } from '../pages/SettingsPage'
import type { DashboardData, UserSettings } from '../lib/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const mockSettings: UserSettings = {
  locale: 'zh-CN',
  theme: 'obsidian',
  polarity: 'cn',
  display_currency: 'USDT',
  privacy_mode: false,
  goal_enabled: false,
  goal_target_usd: null,
  goal_label: '',
  ai_base_url: '',
  ai_api_key: '',
  ai_model: '',
  outbound_proxy_url: '',
  copy_watcher_targets: [],
  modules: { copy_watcher: true, copy_trading: true, stocks: true },
  notifications: {
    bark_server_url: 'https://api.day.app',
    bark_push_key: '',
  },
}

const emptyDash: DashboardData = {
  demo_mode: false,
  read_only: true,
  last_sync_ms: 0,
  syncing: false,
  range_key: 'all',
  available_months: [],
  available_symbols: [],
  summary: {
    total_equity_usd: 0,
    net_principal_usd: 0,
    whole_net_pnl_usd: 0,
    whole_roi_pct: 0,
    futures_net_pnl_usd: 0,
    futures_book_pnl_usd: 0,
    trade_count: 0,
    all_time_trade_count: 0,
    win_rate_pct: 0,
    total_fee_usd: 0,
    total_rebate_usd: 0,
    total_discount_saved_usd: 0,
    net_fee_usd: 0,
    combined_relief_pct: 0,
    potential_maker_savings_usd: 0,
    max_drawdown_usd: 0,
  },
  exchanges: [],
  reconciliation: { net_principal_usd: 0, total_equity_usd: 0, net_pnl_usd: 0, residual_usd: 0, items: [] },
  equity_curve: [],
  calendar_days: [],
  symbol_attribution: [],
  fee_matrix: [],
  open_positions: [],
  spot_holdings: [],
  trades: [],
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
      fee_rate_range: '—',
      venue_fee_rates: [],
      holdings: [],
      cash_ledger: [],
      perpetuals: [],
    },
  },
}

describe('v1.3.1 Public Copy Watcher & Bark Onboarding UX', () => {
  it('renders Public Radar sub-tab with beginner how-to guide and adds a lead trader from share URL', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input)
      if (url.includes('/api/v1/extensions/copy-watcher/targets') && init?.method === 'POST') {
        return new Response(
          JSON.stringify({
            ok: true,
            demo_mode: false,
            watcher_running: true,
            interval_sec: 10,
            trade_poll_sec: 30,
            cooldown_sec: 180,
            updated_at_ms: Date.now(),
            open_slot_count: 1,
            channels: { bark: false },
            configured_targets: ['3988776655443322110'],
            items: [
              {
                portfolio_id: '3988776655443322110',
                venue: 'binance',
                nickname: 'SteadyWhale',
                status: 'ACTIVE',
                portfolio_type: 'PUBLIC',
                enabled: true,
                slot_alert: true,
                trade_alert: true,
                current_copy_count: 399,
                max_copy_count: 400,
                available_slots: 1,
                has_open_slot: true,
                min_copy_usd: 100,
                profit_sharing_rate: '10',
                lead_url: 'https://www.binance.com/zh-CN/copy-trading/lead-details/3988776655443322110',
                app_deeplink: '',
                last_alert_ms: 0,
                inferred_positions: [],
                recent_orders: [],
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      return new Response(
        JSON.stringify({
          demo_mode: false,
          watcher_running: true,
          interval_sec: 10,
          trade_poll_sec: 30,
          cooldown_sec: 180,
          updated_at_ms: 0,
          open_slot_count: 0,
          channels: { bark: false },
          configured_targets: [],
          items: [],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    })

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <ExtensionsPage
            data={emptyDash}
            enableWatcher={true}
            enableCopy={true}
            enableStocks={true}
            requestedTab="watcher"
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    expect(await screen.findByTestId('ext-tab-watcher')).toBeTruthy()
    expect(screen.getByTestId('watcher-howto-guide')).toBeTruthy()

    await screen.findByTestId('watcher-bark-unconfigured-banner')
    for (const checkbox of screen.getAllByRole<HTMLInputElement>('checkbox')) {
      expect(checkbox.disabled).toBe(true)
      expect(checkbox.checked).toBe(false)
    }
    const input = screen.getByTestId('watcher-add-input')
    fireEvent.change(input, {
      target: { value: 'https://www.binance.com/zh-CN/copy-trading/lead-details/3988776655443322110' },
    })
    fireEvent.click(screen.getByTestId('watcher-add-btn'))

    await waitFor(() => {
      expect(screen.getByRole('heading', { level: 3, name: 'SteadyWhale' })).toBeTruthy()
    })
    for (const name of ['空位响铃', '调仓推送']) {
      const control = screen.getByRole<HTMLButtonElement>('switch', { name })
      expect(control.disabled).toBe(true)
      expect(control.getAttribute('aria-checked')).toBe('false')
    }
    expect(screen.getByRole<HTMLButtonElement>('switch', { name: '启用盯盘' }).disabled).toBe(false)
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '测试响铃' }).disabled).toBe(true)
    const post = fetchMock.mock.calls.find(([, opts]) => opts?.method === 'POST')
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({ slot_alert: false, trade_alert: false })
  })

  it('shows portfolio funds, inferred entry price and leverage by symbol and direction', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      channels: {}, items: [{
        portfolio_id: '4000000000000000000', nickname: 'Public trader', enabled: true, recent_orders: [],
        aum_usd: 1234567.89, copier_assets_usd: 987654.32, lead_margin_balance_usd: 0,
        inferred_positions: [{symbol: 'BTCUSDT', position_side: 'LONG', side_zh: '多',
          qty: 1, avg_entry_price: 90000, notional_usd: 90000, mark_price: 0}],
        public_position_leverages: [{symbol: 'BTCUSDT', position_side: 'SHORT', leverage: 7}],
      }],
    })))
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <ExtensionsPage data={emptyDash} enableWatcher enableCopy enableStocks requestedTab="watcher" />
    </CurrencyProvider></I18nProvider>)
    const card = await screen.findByTestId('watcher-card-4000000000000000000')
    expect(card.textContent).toMatch(/资产管理规模.*1,234,567.89 U/)
    expect(card.textContent).toMatch(/跟单者总资产.*987,654.32 U/)
    expect(card.textContent).toMatch(/带单保证金余额.*0.00 U/)
    const [long, short] = card.querySelectorAll<HTMLDetailsElement>('.lead-positions details')
    expect(long.open).toBe(false)
    expect(long.querySelector('summary .lead-entry .sensitive')?.textContent).toBe('90,000.00')
    expect(short.querySelector('summary .lead-entry .sensitive')?.textContent).toBe('—')
    expect(long.textContent).toMatch(/BTCUSDT多.*杠杆.*未公开/)
    expect(card.textContent).toMatch(/BTCUSDT空.*杠杆.*7×/)
  })

  it('distinguishes disclosed, margin-derived and previous-close leverage on the same watch card', async () => {
    const pos = { position_side: 'LONG', qty: 1, avg_entry_price: 10, notional_usd: 10, mark_price: 0,
      leverage_estimate: { value: 15, side: 'SHORT', closed_at_ms: Date.UTC(2026, 0, 1, 16, 5) } }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      channels: {}, items: [{ portfolio_id: 'sample', nickname: 'Sample', enabled: true, recent_orders: [],
        inferred_positions: [{ ...pos, symbol: 'ETHUSDT' }, { ...pos, symbol: 'BTCUSDT' }],
        public_position_leverages: [{ symbol: 'BTCUSDT', position_side: 'LONG', leverage: 3 },
          { symbol: 'SOLUSDT', position_side: 'SHORT', leverage: 4, basis: 'position_initial_margin' }] }],
    })))
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <ExtensionsPage data={emptyDash} enableWatcher enableCopy enableStocks requestedTab="watcher" />
    </CurrencyProvider></I18nProvider>)
    const card = await screen.findByTestId('watcher-card-sample')
    expect(card.textContent).toMatch(/ETHUSDT多.*推算杠杆 ≈15× 参考 2026-01-02 00:05 平空/)
    expect(card.textContent).toMatch(/BTCUSDT多.*公开杠杆 3×/)
    expect(card.textContent).toMatch(/SOLUSDT空.*推算杠杆 ≈4× 按该仓位初始保证金/)
  })

  it('uses the displayed leverage once for margin return, keeping the PnL amount in currency', async () => {
    const sample = { position_side: 'LONG', qty: 10, avg_entry_price: 100, mark_price: 101.234,
      notional_usd: 1000, unrealized_pnl_usd: 12.34, unrealized_roi_pct: 1.23 }
    const historical = { value: 20, side: 'LONG', closed_at_ms: 1700000000000 }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      channels: {}, items: [{ portfolio_id: 'margin-test', nickname: 'ROI sample', enabled: true, recent_orders: [],
        inferred_positions: [
          { ...sample, symbol: 'ETHUSDT', leverage_estimate: historical },
          { ...sample, symbol: 'BTCUSDT', position_side: 'SHORT', unrealized_pnl_usd: -12.34, unrealized_roi_pct: -1.23, leverage_estimate: historical },
          { ...sample, symbol: 'SOLUSDT' }, { ...sample, symbol: 'ADAUSDT' },
          { ...sample, symbol: 'DOGEUSDT', mark_price: 0 },
          { ...sample, symbol: 'BNBUSDT', notional_usd: 0 },
        ], public_position_leverages: [{ symbol: 'BTCUSDT', position_side: 'SHORT', leverage: 5 },
          { symbol: 'SOLUSDT', position_side: 'LONG', leverage: 2, basis: 'position_initial_margin' }] }],
    })))
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <ExtensionsPage data={emptyDash} enableWatcher enableCopy enableStocks requestedTab="watcher" />
    </CurrencyProvider></I18nProvider>)
    const card = await screen.findByTestId('watcher-card-margin-test')
    const row = (symbol: string) => within(card).getByText(symbol, { selector: 'b' }).closest('details')?.textContent
    expect(row('ETHUSDT')).toMatch(/推算浮盈亏 \+12\.34 U.*保证金收益率 ≈\+24\.68%/)
    expect(row('BTCUSDT')).toMatch(/推算浮盈亏 -12\.34 U.*保证金收益率 ≈-6\.17%/)
    expect(row('SOLUSDT')).toContain('保证金收益率 ≈+2.47%')
    expect(row('ADAUSDT')).toContain('名义仓位收益率 +1.23%')
    expect(row('DOGEUSDT')).not.toContain('浮盈亏')
    expect(row('BNBUSDT')).not.toContain('收益率')
    expect(card.textContent).not.toContain('未计杠杆')
  })

  it('keeps two trader histories independent when both closed the same contract', async () => {
    const trader = (id: string, name: string, settled: number) => ({
      portfolio_id: id, nickname: name, enabled: true, inferred_positions: [], recent_orders: [],
      close_summary: { pnl_usd: settled, positions: [{
        id: 'shared-id', symbol: 'ABCUSDT', side: 'LONG', closed_at_ms: 1700000001000, qty: 1,
        avg_close_price: 110, leverage: 8, pnl_usd: settled, orders_complete: false,
        orders: [{ at_ms: 1700000000000, qty: 0.4, price: 110, pnl_usd: null }],
      }] },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      channels: {}, items: [trader('4000000000000000000', 'First', 8.25), trader('4000000000000000001', 'Second', -3.25)],
    })))
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <ExtensionsPage data={emptyDash} enableWatcher enableCopy enableStocks requestedTab="watcher" />
    </CurrencyProvider></I18nProvider>)
    for (const [name, value] of [['First', '+8.25 U'], ['Second', '-3.25 U']] as const) {
      fireEvent.click(await screen.findByRole('button', { name: new RegExp(name) }))
      const card = screen.getByRole('article', { name })
      expect(screen.getAllByRole('article')).toHaveLength(1)
      expect(card.querySelector('dl')?.textContent).toContain('带单保证金余额')
      expect(card.textContent).toContain('当前持仓')
      expect(card.querySelector('h4')?.textContent).toBe('近 14 天平仓记录')
      fireEvent.click(card.querySelector('details > summary')!)
      const detail = card.querySelector<HTMLDetailsElement>('details details')!
      expect(detail.querySelector('summary')?.textContent).toContain('杠杆 8×')
      expect(detail.querySelector('summary')?.textContent).toContain(value)
      expect(detail.querySelector('summary')?.textContent).toContain('明细未齐')
      expect(detail.open).toBe(false)
      fireEvent.click(detail.querySelector('summary')!)
      expect(detail.open).toBe(true)
      expect(detail.querySelector('tbody tr td:last-child')!.textContent).toBe('未知')
    }
  })

  it('labels unavailable history, one-way positions and pending Bark delivery', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      channels: { bark: true }, items: [{
        portfolio_id: '3988776655443322110', nickname: 'Fixture', enabled: true,
        recent_orders: [], inferred_positions: [], trade_stale: true, trade_updated_at_ms: 0,
        trade_error_zh: '币安公开订单历史请求受限（-1003）',
        uncertain_symbols: ['BTCUSDT'], pending_alert_count: 2, leverage_lookup_failed: true,
      }],
    })))
    render(<I18nProvider locale="zh-CN"><CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
      <ExtensionsPage data={emptyDash} enableWatcher enableCopy enableStocks requestedTab="watcher" />
    </CurrencyProvider></I18nProvider>)
    expect(await screen.findByText(/币安公开订单历史请求受限（-1003）/)).toBeTruthy()
    expect(screen.getByText(/BTCUSDT.*无法确认净持仓/)).toBeTruthy()
    expect(screen.getByText(/2 条手机提醒待重试/)).toBeTruthy()
    expect(screen.queryByText(/当前空仓观望中/)).toBeNull()
    for (const label of ['资产管理规模', '跟单者总资产', '带单保证金余额']) {
      expect(screen.getByText(label).nextElementSibling?.textContent).toBe('—')
    }
    expect(screen.getByText('上次持仓快照')).toBeTruthy()
    expect(screen.getByText(/公开仓位读取失败/)).toBeTruthy()
  })

  it('shows Bark onboarding guide in Settings and auto-saves pasted Bark URL when clicking Test Push directly', async () => {
    let capturedBody: { notifications?: { bark_push_key?: string } } | null = null
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input)
      if (url.includes('/api/v1/extensions/copy-watcher/test-notify')) {
        capturedBody = init?.body
          ? (JSON.parse(String(init.body)) as { notifications?: { bark_push_key?: string } })
          : null
        return new Response(
          JSON.stringify({
            ok: true,
            sent: ['bark'],
            errors: {},
            settings: {
              ...mockSettings,
              notifications: {
                ...mockSettings.notifications,
                bark_server_url: 'https://api.day.app',
                bark_push_key_set: true,
              },
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <SettingsPage
            settings={mockSettings}
            adapters={[]}
            demoMode={false}
            onUpdateSettings={async () => {}}
            onUpsertExchange={async () => {}}
            onDeleteExchange={async () => {}}
            onTestExchange={async () => {}}
            onToggleDemo={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    expect(screen.getByTestId('bark-onboarding-guide')).toBeTruthy()
    const barkKeyInput = screen.getByTestId('bark-push-key-input')
    fireEvent.change(barkKeyInput, {
      target: { value: 'https://api.day.app/NewUserKey777/这里改成你自己的推送内容' },
    })

    // User clicks Test Push directly WITHOUT clicking Save Config first!
    fireEvent.click(screen.getByTestId('test-notify-btn'))

    await waitFor(() => {
      expect(capturedBody).not.toBeNull()
    })
    const notifs = capturedBody!.notifications
    expect(notifs).toEqual({
      bark_server_url: 'https://api.day.app',
      bark_push_key: 'https://api.day.app/NewUserKey777/这里改成你自己的推送内容',
    })
    expect(screen.queryByPlaceholderText('Telegram Bot Token')).toBeNull()
    expect(screen.queryByPlaceholderText('Webhook URL (https://...)')).toBeNull()
  })

  it('allows customizing watcher slot & position polling intervals inline', async () => {
    let savedIntervals: Record<string, unknown> | null = null
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input)
      if (url.includes('/api/v1/extensions/copy-watcher/config') && init?.method === 'PUT') {
        savedIntervals = init.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null
        return new Response(
          JSON.stringify({
            ok: true,
            demo_mode: false,
            watcher_running: true,
            interval_sec: 5,
            trade_poll_sec: 15,
            cooldown_sec: 120,
            updated_at_ms: Date.now(),
            open_slot_count: 0,
            channels: { bark: true },
            configured_targets: [],
            items: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      return new Response(
        JSON.stringify({
          demo_mode: false,
          watcher_running: true,
          interval_sec: 10,
          trade_poll_sec: 30,
          cooldown_sec: 180,
          updated_at_ms: 0,
          open_slot_count: 0,
          channels: { bark: true },
          configured_targets: [],
          items: [],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    })

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <ExtensionsPage
            data={emptyDash}
            enableWatcher={true}
            enableCopy={true}
            enableStocks={true}
            requestedTab="watcher"
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    fireEvent.click(await screen.findByTestId('watcher-config-toggle-btn'))
    expect(screen.getByTestId('watcher-config-panel')).toBeTruthy()

    fireEvent.change(screen.getByTestId('watcher-interval-input'), { target: { value: '5' } })
    fireEvent.change(screen.getByTestId('watcher-trade-interval-input'), { target: { value: '15' } })
    fireEvent.change(screen.getByTestId('watcher-cooldown-input'), { target: { value: '120' } })
    fireEvent.click(screen.getByTestId('watcher-save-config-btn'))

    await waitFor(() => {
      expect(savedIntervals).toEqual({
        interval_sec: 5,
        trade_interval_sec: 15,
        cooldown_sec: 120,
      })
    })
  })
})


it('saves Bark hours and selected types, allowing an overnight window and an empty selection', async () => {
  const save = vi.fn().mockResolvedValue(true)
  render(<I18nProvider locale="zh-CN"><BarkNotificationRules onSave={save} onSaved={() => {}} onError={() => {}} /></I18nProvider>)
  fireEvent.click(screen.getByLabelText('仅在指定时段通知（北京时间）'))
  fireEvent.change(screen.getByLabelText('开始'), { target: { value: '22:00' } })
  const button = screen.getByRole('button', { name: '保存通知规则' }) as HTMLButtonElement
  expect(button.disabled).toBe(true)
  fireEvent.change(screen.getByLabelText('结束'), { target: { value: '08:00' } })
  expect(screen.getByText('次日结束')).toBeTruthy()
  for (const kind of screen.getAllByRole('checkbox').slice(1)) fireEvent.click(kind)
  fireEvent.click(button)
  await waitFor(() => expect(save).toHaveBeenCalledWith({ limit_hours: true, start: '22:00', end: '08:00', kinds: [] }))
})

it('shares only matching in-flight and fresh chart reads within one mounted watcher', async () => {
  vi.useFakeTimers()
  try {
    const read = createChartReader()
    const fetchChart = vi.spyOn(api, 'getLeadPerformance').mockResolvedValue({
      roi: 1, pnl: 2, mdd: 0, points: [[Date.now(), 1, 2]], fetched_at_ms: Date.now(), stale: false,
    })
    const pending = read('a', 90)
    expect(read('a', 90)).toBe(pending)
    await pending
    await read('b', 90)
    await read('a', 30)
    await read('a', 90)
    expect(fetchChart).toHaveBeenCalledTimes(3)
    await createChartReader()('a', 90)
    vi.advanceTimersByTime(61000)
    fetchChart.mockRejectedValueOnce(new Error('offline'))
    await expect(read('a', 90)).rejects.toThrow('offline')
    await read('a', 90)
    expect(fetchChart).toHaveBeenCalledTimes(6)
  } finally {
    vi.useRealTimers()
  }
})
