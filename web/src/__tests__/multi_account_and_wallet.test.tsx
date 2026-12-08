import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { VenueBadge } from '../components/VenueBadge'
import { I18nProvider } from '../i18n'
import { api } from '../lib/api'
import { CurrencyProvider, DEFAULT_FX } from '../lib/currency'
import type { ExchangeAdapterInfo, UserSettings } from '../lib/types'
import { SettingsPage } from '../pages/SettingsPage'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const baseSettings: UserSettings = {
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
  copy_watcher_targets: [],
  modules: { copy_watcher: true, copy_trading: true, stocks: true },
  notifications: { bark_server_url: 'https://api.day.app', bark_push_key: '' },
}

describe('Multi-Account Settings, Subaccount Role Badges & Hyperliquid Keyless Modal', () => {
  it('resolves brand dot colors for all 4 new venues and multi-account IDs', () => {
    const { container } = render(
      <div>
        <VenueBadge venueId="hyperliquid" name="Hyperliquid" />
        <VenueBadge venueId="kucoin" name="KuCoin" />
        <VenueBadge venueId="bingx" name="BingX" />
        <VenueBadge venueId="htx" name="火币 HTX" />
        <VenueBadge venueId="binance__sub_quant" name="币安 · 量化子号" />
      </div>,
    )
    const dots = container.querySelectorAll('.otl-venue-dot')
    expect(dots).toHaveLength(5)
    expect((dots[0] as HTMLElement).style.background).toBe('var(--dot-hyperliquid)')
    expect((dots[1] as HTMLElement).style.background).toBe('var(--dot-kucoin)')
    expect((dots[2] as HTMLElement).style.background).toBe('var(--dot-bingx)')
    expect((dots[3] as HTMLElement).style.background).toBe('var(--dot-htx)')
    expect((dots[4] as HTMLElement).style.background).toBe('var(--dot-binance)')
  })

  it('displays multiple accounts on the same exchange with Master/Sub badges and submits create_new=true', async () => {
    const upsertSpy = vi.fn().mockResolvedValue(undefined)
    const adapters: ExchangeAdapterInfo[] = [
      {
        venue_id: 'bybit',
        display_name: 'Bybit',
        display_name_zh: 'Bybit',
        color_token: 'bybit',
        requires_passphrase: false,
        capabilities: { futures: true },
        docs_url: 'https://bybit-exchange.github.io/docs/v5/intro',
        api_base_url: 'https://api.bybit.com',
        configured: true,
        accounts: [
          {
            account_id: 'bybit',
            adapter_id: 'bybit',
            configured: true,
            masked_uid: '10***01',
            account_role: 'master',
            credential: {
              venue_id: 'bybit',
              label: '手工主号',
              masked_api_key: 'MAST...1111',
              masked_uid: '10***01',
              account_role: 'master',
              revision: 'rev-1',
              has_passphrase: false,
              enabled: true,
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
            account_id: 'bybit__sub01',
            adapter_id: 'bybit',
            configured: true,
            masked_uid: '10***02',
            account_role: 'subaccount',
            credential: {
              venue_id: 'bybit__sub01',
              label: '量化子号',
              masked_api_key: 'SUBK...2222',
              masked_uid: '10***02',
              account_role: 'subaccount',
              revision: 'rev-2',
              has_passphrase: false,
              enabled: true,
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
    ]

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <SettingsPage
            settings={baseSettings}
            adapters={adapters}
            demoMode={false}
            onUpdateSettings={async () => {}}
            onUpsertExchange={upsertSpy}
            onDeleteExchange={async () => {}}
            onTestExchange={async () => {}}
            onToggleDemo={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    expect(screen.getByText('已管理 2 个账号')).toBeTruthy()
    expect(screen.getByText('主账户')).toBeTruthy()
    expect(screen.getByText('子账户')).toBeTruthy()
    expect(screen.getByTestId('account-row-bybit').textContent).toContain('UID 10***01')
    expect(screen.getByTestId('account-row-bybit__sub01').textContent).toContain('UID 10***02')

    fireEvent.click(screen.getByTestId('add-account-bybit'))
    fireEvent.change(screen.getByTestId('exchange-label-input'), { target: { value: '跟单子号2' } })
    fireEvent.change(screen.getByTestId('exchange-key-input'), { target: { value: 'sub2-key' } })
    fireEvent.change(screen.getByTestId('exchange-secret-input'), { target: { value: 'sub2-sec' } })
    fireEvent.click(screen.getByTestId('save-exchange-btn'))

    await waitFor(() => expect(upsertSpy).toHaveBeenCalledTimes(1))
    expect(upsertSpy.mock.calls[0][0]).toMatchObject({
      venue_id: 'bybit',
      create_new: true,
      label: '跟单子号2',
      api_key: 'sub2-key',
      api_secret: 'sub2-sec',
    })
  })

  it.each(['gate', 'binance', 'okx', 'mexc', 'bitget', 'bybit', 'kucoin', 'bingx', 'htx', 'hyperliquid'])(
    'groups bound and discovered children under the verified %s master and targets its own actions', async venue => {
      const id = venue + '__child'
      const sample = { connected: false, masked_uid: '639***3535', balances_status: 'ok' as const,
        balances: [], transfers_status: 'ok' as const, transfers: [] }
      const label = venue === 'gate' ? 'GATE' : '策略主号'
      const displayLabel = venue === 'gate' ? 'gate #2' : label
      const parent = { account_id: venue, adapter_id: venue, configured: true, label,
        subaccounts: { status: 'ok' as const, accounts: [
          { ...sample, name: '线上子号', tree_key: 'key-one', linked_account_id: id, connected: true },
          { ...sample, name: '自动发现', tree_key: 'key-two' },
          { ...sample, name: '往期记录', discovered: false },
        ] } }
      const platform: ExchangeAdapterInfo = { venue_id: venue, display_name: venue, display_name_zh: venue, color_token: venue,
        requires_passphrase: false, configured: true, docs_url: '', api_base_url: '', capabilities: {},
        accounts: [
          { account_id: id, adapter_id: venue, configured: true, label: '已接入子号' },
          parent, { account_id: venue + '__other', adapter_id: venue, configured: true, label: '独立主号' },
        ] }
      const testConnection = vi.fn().mockResolvedValue(undefined)
      render(<I18nProvider locale="zh-CN"><SettingsPage settings={baseSettings} adapters={[platform]} demoMode={false}
        onUpdateSettings={vi.fn()} onUpsertExchange={vi.fn()} onDeleteExchange={vi.fn()}
        onTestExchange={testConnection} onToggleDemo={vi.fn()} /></I18nProvider>)
      const group = within(screen.getByRole('list', { name: displayLabel + '的子账户' }))
      const local = group.getByTestId('account-row-' + id)
      expect(screen.getAllByTestId('account-row-' + id)).toHaveLength(1)
      expect(group.queryByText('独立主号')).toBeNull()
      expect(group.queryByText('往期记录')).toBeNull()
      expect(group.getByText('自动发现')).toBeTruthy()
      expect(within(local).getByText('子账户')).toBeTruthy()
      expect(screen.getByText('已管理 4 个账号')).toBeTruthy()
      fireEvent.click(within(local).getByTestId('test-adapter-' + id))
      await waitFor(() => expect(testConnection.mock.calls[0][0]).toBe(id))
      fireEvent.click(group.getByRole('button', { name: '查看详情' }))
      const dialog = within(screen.getByRole('dialog'))
      expect(dialog.getByText(displayLabel, { exact: true })).toBeTruthy()
      expect(dialog.getByText('自动发现')).toBeTruthy()
      expect(dialog.queryByText('线上子号')).toBeNull()
    })

  it.each(['gate', 'okx', 'mexc'])('opens only the selected %s master’s subaccounts and shows observed transfers even with partial balances', async venue => {
    const adapters: ExchangeAdapterInfo[] = [{
      venue_id: venue, display_name: venue, display_name_zh: venue, color_token: venue,
      requires_passphrase: false, capabilities: {}, docs_url: '', api_base_url: '', configured: true,
      accounts: [
        {
          account_id: venue, adapter_id: venue, account_role: 'master', configured: true,
          subaccounts: { status: 'ok', accounts: [] },
        },
        {
          account_id: venue + '__second', adapter_id: venue, label: '第二个主账户', account_role: 'master', configured: true,
          subaccounts: { status: 'ok', transfers_from_ms: 1735603200000, accounts: [{
            name: '策略一', masked_uid: '12***78', connected: true,
            balances_status: 'partial', balances: [{ account_type: 'spot', currency: 'BTC', amount: '0.00000234' }],
            transfers_status: 'ok', transfers: [
              { record_id: '100', time_ms: 1735689600000, currency: 'USDT', amount: '25.10', direction: 'to' },
              { record_id: '99', time_ms: 1735689540000, currency: 'BTC', amount: '0.002', direction: 'from' },
            ],
          }, {
            name: '策略二', masked_uid: '12***99', connected: false, balances_status: 'unavailable', balances: [],
            transfers_status: 'unavailable', transfers: [],
          }, {
            name: '往期账号', masked_uid: '12***13', discovered: false, connected: false,
            balances_status: 'unavailable', balances: [], transfers_status: 'stale', transfers: [],
          }] },
        },
      ],
    }]
    render(
      <I18nProvider locale="zh-CN">
        <SettingsPage settings={baseSettings} adapters={adapters} demoMode={false}
          onUpdateSettings={vi.fn()} onUpsertExchange={vi.fn()} onDeleteExchange={vi.fn()}
          onTestExchange={vi.fn()} onToggleDemo={vi.fn()} />
      </I18nProvider>,
    )
    const button = (id: string) => within(screen.getByTestId(`account-row-${id}`))
      .getByRole('button', { name: /子账户与划转/ })
    fireEvent.click(button(venue))
    expect(screen.getByRole('dialog').textContent).toContain('未发现子账户')
    expect(screen.getByRole('dialog').textContent).not.toContain('策略一')
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    fireEvent.click(button(venue + '__second'))
    const dialog = within(screen.getByRole('dialog', { name: /子账户与划转/ }))
    expect(dialog.getByText('策略一').closest('.sensitive')).toBeTruthy()
    expect(dialog.getByText('UID 12***78').closest('.sensitive')).toBeTruthy()
    expect(dialog.getByText('已单独接入')).toBeTruthy()
    expect(dialog.getByText('由主账户读取')).toBeTruthy()
    expect(dialog.getByText('仅历史划转')).toBeTruthy()
    expect(dialog.getByText(/划转查询起点/).textContent).toContain('2024-12-31 08:00:00')
    expect(dialog.getByText(/部分钱包余额/)).toBeTruthy()
    expect(dialog.getByText('余额数据暂不可用')).toBeTruthy()
    expect(dialog.getByText('划转记录暂不可用')).toBeTruthy()
    expect(dialog.getByText('0.00000234 BTC').closest('.sensitive')).toBeTruthy()
    expect(dialog.getByText('主账户 → 子账户')).toBeTruthy()
    expect(dialog.getByText('子账户 → 主账户')).toBeTruthy()
    expect(dialog.getByText('25.10 USDT').closest('.sensitive')).toBeTruthy()
    expect(dialog.getByText('2025-01-01 08:00:00')).toBeTruthy()
  })

  it('shows unknown inventory separately from an empty successful result on a single Gate account', () => {
    const adapters: ExchangeAdapterInfo[] = [{
      venue_id: 'gate', display_name: 'Gate', display_name_zh: 'Gate', color_token: 'gate',
      requires_passphrase: false, capabilities: {}, docs_url: '', api_base_url: '', configured: true,
      accounts: [{
        account_id: 'gate', adapter_id: 'gate', account_role: 'master', configured: true,
        gate_subaccounts: { status: 'unavailable', accounts: [] },
      }],
    }]
    render(
      <I18nProvider locale="en">
        <SettingsPage settings={{ ...baseSettings, locale: 'en' }} adapters={adapters} demoMode={false}
          onUpdateSettings={vi.fn()} onUpsertExchange={vi.fn()} onDeleteExchange={vi.fn()}
          onTestExchange={vi.fn()} onToggleDemo={vi.fn()} />
      </I18nProvider>,
    )
    fireEvent.click(screen.getByRole('button', { name: /Subaccounts and transfers/i }))
    const dialog = screen.getByRole('dialog')
    expect(dialog.textContent).toContain('Subaccount list unavailable')
    expect(dialog.textContent).not.toContain('No subaccounts')
  })

  it('reveals each credential independently and starts masked again when editing the account', () => {
    const adapters: ExchangeAdapterInfo[] = [{
      venue_id: 'okx', display_name: 'OKX', display_name_zh: 'OKX', color_token: 'okx',
      requires_passphrase: true, capabilities: {}, docs_url: '', api_base_url: '', configured: true,
      accounts: [{ account_id: 'okx', adapter_id: 'okx', configured: true }],
    }]
    render(
      <I18nProvider locale="en">
        <SettingsPage settings={{ ...baseSettings, locale: 'en' }} adapters={adapters} demoMode={false}
          onUpdateSettings={vi.fn()} onUpsertExchange={vi.fn()} onDeleteExchange={vi.fn()}
          onTestExchange={vi.fn()} onToggleDemo={vi.fn()} />
      </I18nProvider>,
    )
    const fields = [
      ['key', 'API Key'], ['secret', 'API Secret'], ['passphrase', 'Passphrase'],
    ]
    const input = (id: string) => screen.getByTestId(`exchange-${id}-input`) as HTMLInputElement
    fireEvent.click(screen.getByTestId('add-account-okx'))
    for (const [id, name] of fields) {
      expect(input(id).type).toBe('password')
      fireEvent.change(input(id), { target: { value: `fixture-${id}` } })
      const toggle = screen.getByRole('button', { name: `Show ${name}` }) as HTMLButtonElement
      expect(toggle.type).toBe('button')
      fireEvent.click(toggle)
      expect(input(id).type).toBe('text')
      expect(input(id).value).toBe(`fixture-${id}`)
      for (const [other] of fields.filter(([k]) => k !== id)) expect(input(other).type).toBe('password')
      fireEvent.click(screen.getByRole('button', { name: `Hide ${name}` }))
      expect(input(id).type).toBe('password')
      expect(input(id).value).toBe(`fixture-${id}`)
    }
    fireEvent.click(screen.getByRole('button', { name: 'Show API Secret' }))
    fireEvent.click(screen.getByTestId('cancel-exchange-modal-btn'))
    fireEvent.click(screen.getByTestId('edit-adapter-okx'))
    for (const [id] of fields) {
      expect(input(id).type).toBe('password')
      expect(input(id).value).toBe('')
    }
  })

  it('supports Hyperliquid keyless 0x wallet connection and on-chain subaccount discovery', async () => {
    const masterAddr = '0x' + 'a'.repeat(40)
    const subAddr = '0x' + 'b'.repeat(40)
    vi.spyOn(api, 'verifyExchange').mockResolvedValue({
      ok: true,
      verified: true,
      account_id: 'hyperliquid',
      subaccounts: [{ name: 'HLBot1', address: subAddr, equity_usd: '1250.50' }],
    })
    const upsertSpy = vi.fn().mockResolvedValue(undefined)

    const adapters: ExchangeAdapterInfo[] = [
      {
        venue_id: 'hyperliquid',
        display_name: 'Hyperliquid',
        display_name_zh: 'Hyperliquid',
        color_token: 'hyperliquid',
        auth_mode: 'wallet_address',
        requires_passphrase: false,
        capabilities: { futures: true, rebates: true },
        docs_url: 'https://hyperliquid.gitbook.io',
        api_base_url: 'https://api.hyperliquid.xyz',
        configured: false,
      },
    ]

    render(
      <I18nProvider locale="zh-CN">
        <CurrencyProvider currency="USDT" fx={DEFAULT_FX}>
          <SettingsPage
            settings={baseSettings}
            adapters={adapters}
            demoMode={false}
            onUpdateSettings={async () => {}}
            onUpsertExchange={upsertSpy}
            onDeleteExchange={async () => {}}
            onTestExchange={async () => {}}
            onToggleDemo={async () => {}}
          />
        </CurrencyProvider>
      </I18nProvider>,
    )

    fireEvent.click(screen.getByTestId('configure-adapter-hyperliquid'))
    expect(screen.queryByTestId('exchange-secret-input')).toBeNull()

    fireEvent.change(screen.getByTestId('exchange-wallet-input'), { target: { value: masterAddr } })
    fireEvent.click(screen.getByTestId('probe-subaccounts-btn'))

    await screen.findByTestId('discovered-subaccounts-box')
    expect(screen.getByText('HLBot1')).toBeTruthy()
    expect(screen.getByText('1250.50 U')).toBeTruthy()

    fireEvent.click(screen.getByTestId('save-exchange-btn'))
    await waitFor(() => expect(upsertSpy).toHaveBeenCalledTimes(1))
    expect(upsertSpy.mock.calls[0][0]).toMatchObject({
      venue_id: 'hyperliquid',
      wallet_address: masterAddr,
      api_key: masterAddr,
      api_secret: '',
      include_subaccounts: [{ name: 'HLBot1', address: subAddr }],
    })
  })
})
