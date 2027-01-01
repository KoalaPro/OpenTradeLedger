export type Locale = 'zh-CN' | 'en'
export type Theme = 'obsidian' | 'ocean' | 'light'
export type Polarity = 'cn' | 'global'
export type CurrencyCode = 'USDT' | 'USD' | 'CNY' | 'GBP' | 'EUR' | 'HKD' | 'JPY'
export type NavPage = 'overview' | 'trades' | 'analytics' | 'fees' | 'extensions' | 'settings'
export type ExtensionSubTab = 'watcher' | 'copy' | 'stock'

export interface AuthStatusPayload {
  account_revision?: string
  last_sync_ms?: number
  explicit_demo_mode?: boolean
  demo_bypass?: boolean
  initialized?: boolean
  enabled?: boolean
  authenticated?: boolean
  require_setup?: boolean
  can_skip?: boolean
}

export interface VenueHealthState {
  status: 'connected' | 'error' | 'unverified' | 'disabled' | 'archived' | 'not_configured'
  last_attempt_ms: number
  last_ok_ms: number
  error_code: string
  error_reason: string
  error_reason_zh: string
  raw_error: string
  warnings?: string[]
}

export interface FxRatesPayload {
  base: string
  source: string
  fetched_sec?: number
  updated_at: string
  rates: Record<CurrencyCode, number>
  stale?: boolean
}

export interface VersionCheckPayload {
  current_version: string
  latest_version: string
  update_available: boolean
  ota_ready?: boolean
  ota_asset_url?: string
  ota_sha256_url?: string
  ota_sha256?: string
  check_enabled: boolean
  github_repo: string
  release_url: string
  release_name: string
  release_notes: string
  published_at: string
  checked_sec: number
  checked_at: string
  stale: boolean
  error: string
  error_zh: string
}

export interface TradeLegFee {
  role: 'MAKER' | 'TAKER' | 'UNKNOWN'
  mode_code: string
  fee_known?: boolean
  fee_bps: number | null
  time_ms: number
  time_str: string
  avg_price: number
  notional_usd: number | null
  gross_fee_usd: number
  discount_saved_usd: number
  discount_asset: string
  rebate_usd: number
  rebate_pct: number
  net_fee_usd: number
  rebate_status: 'SETTLED' | 'PENDING' | 'NONE'
  settled_at: string
}

export interface TradeExitBatch {
  rebate_status?: TradeLegFee['rebate_status']
  batch_index: number
  order_id?: string
  net_basis?: 'exit_only' | 'round_trip'
  qty: number | null
  contract_count?: number
  role: 'MAKER' | 'TAKER' | 'UNKNOWN'
  mode_code: string
  fee_known?: boolean
  fee_bps: number | null
  time_ms: number
  time_str: string
  avg_price: number
  notional_usd: number | null
  gross_fee_usd: number
  discount_saved_usd: number
  discount_asset: string
  rebate_usd: number
  rebate_pct?: number
  net_fee_usd: number
  gross_pnl_usd: number | null
  net_pnl_usd: number | null
}

export interface PositionEvent {
  time_ms: number
  action: 'OPEN' | 'ADD' | 'REDUCE' | 'CLOSE'
  qty: number
  qty_unit?: 'base' | 'contracts'
  price: number
  remaining_qty: number
  avg_entry_price: number | null
  cost_basis_price: number | null
  fee_usd: number | null
  role?: 'MAKER' | 'TAKER' | 'MIXED'
  rebate_status?: 'SETTLED' | 'PENDING' | 'NONE'
  fee_bps?: number | null
  rebate_usd?: number | null
  net_fee_usd?: number | null
  gross_pnl_usd: number | null
  allocated_entry_fee_usd: number | null
  net_pnl_usd: number | null
  order_id: string
}

export interface RebateAuditRow {
  venue_id: string
  review_count: number
  incomplete: boolean
  amounts: Array<{
    currency: string
    received: string
    linked: string
    outside_closed: string
    other_products: string
    allocated: string
    unassigned: string
    excess: string
    review: boolean
  }>
}

export interface RebateAttribution {
  fill_fee?: boolean
  match_method?: 'split_order'
  order_id?: string
  time_ms?: number
  leg?: 'entry' | 'exit'
  recipient_account_id?: string
  recipient_label?: string
  recipient_label_en?: string
  source_basis: 'matched' | 'order_matched' | 'position_window' | 'receipt' | 'unknown'
  valuation?: 'usd_equivalent'
  amount: string
  currency: string
}

export interface ClosedTrade {
  trade_id: string
  venue_id: string
  venue_name: string
  venue_name_zh?: string
  color_token: string
  symbol: string
  side: 'LONG' | 'SHORT'
  qty: number | null
  contract_count?: number
  open_time_ms: number
  close_time_ms: number
  open_time_str: string
  close_time_str: string
  close_date: string
  holding_sec: number
  is_partial_close: boolean
  gross_pnl_usd: number
  funding_pnl_known?: boolean
  funding_pnl_usd: number
  book_pnl_usd: number
  realized_net_pnl_usd?: number
  net_pnl_known?: boolean
  settlement_adjustment_usd?: number
  total_fee_known?: boolean
  total_fee_usd: number
  total_rebate_usd: number
  total_discount_saved_usd: number
  net_fee_usd: number
  net_pnl_usd: number
  effective_relief_pct: number
  rebate_status: 'SETTLED' | 'PENDING' | 'NONE'
  leverage?: number | null
  roi_pct?: number | null
  net_roi_pct?: number | null
  roi_margin_usd?: number | null
  roi_basis?: 'exchange_reported' | 'exchange_margin' | 'entry_leverage' | 'observed_live_leverage' | null
  funding_by_day?: Record<string, number>
  rebate_basis?: 'fee_offset' | 'account_allocation' | 'estimate'
  settled_rebate_usd?: number
  rebate_review?: 'leg_gap' | 'unverified'
  account_allocated_rebate_usd?: number
  rebate_attributions?: RebateAttribution[]
  pending_rebate_usd?: number
  entry_leg: TradeLegFee
  exit_leg: TradeLegFee
  exit_batches?: TradeExitBatch[]
  position_events?: PositionEvent[]
  tags: string[]
  note: string
}

export interface ExchangeSummary {
  venue_id: string
  adapter_id?: string
  display_name: string
  display_name_zh: string
  color_token: string
  account_role?: string
  masked_uid?: string
  account_label?: string
  connected: boolean
  health_status?: 'connected' | 'error' | 'archived'
  error_reason?: string
  error_reason_zh?: string
  warnings?: string[]
  equity_usd: number
  fiat_buy_usd?: number | null
  fiat_buy_incomplete?: boolean
  net_principal_incomplete?: boolean
  net_principal_unpriced_assets?: string[]
  net_principal_unclassified_codes?: string[]
  net_principal_unclassified_credits?: { date: string; amount: string; asset: string; code: string }[]
  net_principal_basis?: 'observed_transfers' | 'equity_estimate' | 'internal_transfer_estimate'
  net_principal_usd: number
  net_pnl_usd: number
  futures_equity_usd?: number
  available_margin_usd: number
  trade_count: number
  rebate_rate_pct: number
  discount_rate_pct: number
  capabilities: Record<string, boolean>
}

export interface DashboardWarningItem {
  venue_id: string
  display_name: string
  display_name_zh: string
  warnings: string[]
  summary: string
  summary_zh: string
}

export interface OpenPosition {
  venue_id: string
  venue_name: string
  venue_name_zh?: string
  color_token: string
  symbol: string
  side: 'LONG' | 'SHORT'
  leverage: number
  qty: number | null
  contract_count?: number
  notional_usd: number | null
  entry_price: number
  mark_price: number | null
  liq_price: number
  unrealized_pnl_usd: number
  unrealized_roi_pct: number | null
  has_stop_order: boolean
}

export interface VenueFeeRow {
  pending_rebate_usd?: number
  total_fee_known?: boolean
  venue_id: string
  display_name: string
  display_name_zh?: string
  color_token: string
  trade_count: number
  maker_gross_bps: number
  maker_net_bps: number | null
  taker_gross_bps: number
  taker_net_bps: number | null
  maker_rate_source?: 'observed' | 'configured' | 'unknown'
  taker_rate_source?: 'observed' | 'configured' | 'unknown'
  maker_bps_known?: boolean
  taker_bps_known?: boolean
  blended_gross_bps?: number | null
  blended_net_bps?: number | null
  gross_fee_usd: number
  discount_saved_usd: number
  discount_label: string
  rebate_usd: number
  rebate_pct: number
  net_fee_usd: number
  combined_relief_pct: number
  potential_maker_savings_usd: number
}

export interface SpotMarket {
  pair?: string
  quote_asset?: string
  price?: number
  volume_24h_quote?: number | null
  source?: string | null
  liquidity: 'zero_volume' | 'holding_exceeds_volume' | 'unflagged' | 'unknown'
}

export interface SpotHolding {
  spot_token_index?: number
  spot_market?: SpotMarket
  venue_id: string
  venue_name: string
  venue_name_zh?: string
  color_token: string
  asset: string
  qty: number
  price_usd: number
  market_value_usd: number
  wallet_type: string
}

export type SpotWalletBalance = Omit<SpotHolding, 'price_usd' | 'market_value_usd'> & {
  supplied?: number
  borrowed?: number
  market_value_usd: number | null
}

export interface DashboardData {
  demo_mode: boolean
  explicit_demo_mode?: boolean
  has_live_data?: boolean
  read_only: boolean
  last_sync_ms: number
  syncing: boolean
  range_key: string
  venue_filter?: string
  symbol_filter?: string
  warnings?: DashboardWarningItem[]
  available_months: string[]
  available_symbols: string[]
  summary: {
    net_pnl_known?: boolean
    total_fee_known?: boolean
    total_equity_usd: number
    fiat_buy_usd?: number | null
    fiat_buy_incomplete?: boolean
    net_principal_incomplete?: boolean
    net_principal_usd: number
    principal_missing_accounts?: string[]
    whole_net_pnl_known?: boolean
    whole_net_pnl_usd: number
    range_whole_net_pnl_usd?: number
    whole_roi_pct: number
    range_whole_roi_pct?: number
    futures_net_pnl_usd: number
    futures_book_pnl_usd: number
    trade_count: number
    all_time_trade_count: number
    win_rate_pct: number
    total_fee_usd: number
    total_rebate_usd: number
    pending_rebate_usd?: number
    total_discount_saved_usd: number
    net_fee_usd: number
    combined_relief_pct: number
    potential_maker_savings_usd: number
    max_drawdown_usd: number
  }
  equity_breakdown?: {
    futures_margin_usd: number
    copy_equity_usd: number
    stocks_equity_usd: number
    spot_and_other_usd: number
  }
  exchanges: ExchangeSummary[]
  open_positions: OpenPosition[]
  spot_holdings?: SpotHolding[]
  spot_wallet_balances?: SpotWalletBalance[]
  trades: ClosedTrade[]
  rebate_audit?: RebateAuditRow[]
  unassigned_rebate_receipts?: Array<RebateAttribution & { time_ms: number }>
  reconciliation: {
    net_principal_usd: number
    total_equity_usd: number
    net_pnl_usd: number
    residual_verified?: boolean
    residual_usd: number
    items: Array<{
      key: string
      label: string
      label_zh: string
      detail: string
      detail_zh: string
      amount_usd: number
    }>
    range_items?: Array<{
      key: string
      label: string
      label_zh: string
      detail: string
      detail_zh: string
      amount_usd: number
    }>
  }
  equity_curve: Array<{
    seq: number
    date: string
    label: string
    delta_usd: number
    cum_net_usd: number
    cum_book_usd: number
  }>
  calendar_days: Array<{
    date: string
    net_pnl_usd: number
    trade_count: number
    trade_activity?: Array<{
      trade_id: string
      venue_id: string
      symbol: string
      side: string
      amount_usd: number | null
      exit_count: number
    }>
  }>
  symbol_attribution: Array<{
    net_pnl_known?: boolean
    total_fee_known?: boolean
    venue_id: string
    venue_name: string
    venue_name_zh?: string
    color_token: string
    symbol: string
    trade_count: number
    win_rate_pct: number
    gross_fee_usd: number
    rebate_usd: number
    discount_saved_usd: number
    book_pnl_usd: number
    net_pnl_usd: number
  }>
  fee_matrix: VenueFeeRow[]
  goal: null | {
    enabled: boolean
    label: string
    target_usd: number
    current_equity_usd: number
    remaining_usd: number
    surplus_usd: number
    is_reached: boolean
    progress_pct: number
    needed_gain_pct: number
    today_delta_usd: number
  }
  ai_review: null | {
    generated_at: string
    generated_ms: number
    model: string
    execution_mode?: 'zero_trades_local' | 'local_only' | 'remote_failed_fallback' | 'remote_llm'
    transmission_status?: 'not_sent' | 'sent' | 'unknown'
    data_transmitted?: boolean | null
    range_key?: string
    range_label?: string
    range_label_zh?: string
    trade_count_snapshot?: number
    equity_snapshot_usd: number
    stale?: boolean
    stale_reason?: string
    stale_reason_zh?: string
    highlights: Array<{
      kind?: string
      title: string
      title_zh: string
      metric: string
      amount_usd?: number
      pct?: number
      trade_count?: number
      avg_win_m?: number
      avg_loss_m?: number
      body: string
      body_zh: string
    }>
    markdown_commentary: string
    markdown_commentary_zh?: string
    ai_error?: string
    ai_error_zh?: string
    input_summary?: {
      exchanges_count: number
      fee_matrix_count: number
      top_symbols_count: number
      recent_trades_count: number
      open_positions_count: number
      spot_holdings_count: number
      has_copy_trading: boolean
      has_stocks: boolean
      stock_commodity_perp_history_count?: number
      excluded_secrets: string[]
    }
    context_preview?: Record<string, unknown>
  }
  extensions: {
    copy_trading: {
      enabled: boolean
      total_invested_usd: number
      active_equity_usd: number
      book_pnl_usd: number
      rebate_total_usd: number
      combined_pnl_usd: number
      combined_roi_pct: number
      platforms: Array<{
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        color_token: string
        status: string
        invested_usd: number
        equity_usd: number
        rebate_usd: number
        combined_pnl_usd: number
        rebate_count: number
        book_pnl_usd?: number
      }>
      transfers: Array<{
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        time_str: string
        direction: string
        direction_zh: string
        amount_usd: number
      }>
      rebates: Array<{
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        time_str: string
        destination: string
        destination_zh?: string
        est_gross_fee_usd: number
        rebate_usd: number
      }>
    }
    stocks: {
      enabled: boolean
      equity_usd: number
      unrealized_pnl_usd: number
      non_perp_fee_unconverted?: Record<string, number>
      non_perp_fees_usd: number
      stock_rebates_usd?: number
      stock_rebate_count?: number
      fee_rate_range: string
      venue_fee_rates: Array<{
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        holding_channels?: string[]
        summary: string
        summary_zh?: string
      }>
      holdings: Array<{
        underlying?: string
        stock_market?: string
        quote_currency?: string | null
        current_price_native?: number | null
        avg_cost_native?: number | null
        market_value_native?: number | null
        pnl_native?: number | null
        position_source?: string
        spot_token_index?: number
        spot_market?: SpotMarket
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        symbol: string
        name: string
        channel: string
        channel_zh: string
        shares: number
        avg_cost_usd: number | null
        current_price_usd: number | null
        market_value_usd: number | null
        pnl_usd: number | null
        pnl_pct: number | null
        gross_fee_usd?: number
        rebate_usd?: number
        rebate_count?: number
        rebate_status?: string
      }>
      cash_ledger: Array<{
        flow_id?: string
        time_ms?: number
        price_detail?: string
        fee_detail?: string
        rebate_usd?: number
        rebate_pct?: number
        rebate_status?: string
        rebate_time_str?: string
        stock_market?: string
        time_basis?: string
        settlement_detail?: string
        settlement_currency?: string
        quote_currency?: string
        settlement_fx_rate?: number | string
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        time_str: string
        type: string
        type_zh?: string
        symbol: string
        change: string
      }>
      perpetuals: Array<{
        total_fee_known?: boolean
        net_pnl_known?: boolean
        venue_id: string
        venue_name: string
        venue_name_zh?: string
        symbol: string
        category: string
        category_zh?: string
        trade_count: number
        qty: number | null
        contract_count?: number
        maker_bps: number | null
        taker_bps: number | null
        gross_fee_usd: number
        rebate_usd: number
        net_fee_usd: number
        net_pnl_usd: number
      }>
    }
  }
}

export interface CopyWatcherInferredPosition {
  leverage_estimate?: { value: number; side: string; closed_at_ms: number }
  symbol: string
  position_side: 'LONG' | 'SHORT' | string
  side_zh: string
  qty: number
  avg_entry_price: number
  notional_usd: number
  mark_price: number
  unrealized_pnl_usd: number
  unrealized_roi_pct: number
  opened_at_bj: string
  last_action_bj: string
}

export interface CopyWatcherOrderItem {
  order_time_ms: number
  time_bj: string
  symbol: string
  side: string
  position_side: string
  action_zh: string
  action_en?: string
  order_type: string
  executed_qty: number
  avg_price: number
  realized_pnl: number
}

export interface CopyWatcherClosedPosition {
  leverage?: number | null
  id: string
  symbol: string
  side: string
  closed_at_ms: number
  qty: number | null
  avg_close_price: number | null
  pnl_usd: number | null
  orders_complete: boolean
  orders: { at_ms: number; qty: number; price: number | null; pnl_usd: number | null }[]
}

export interface LeadPerformance {
  roi: number
  pnl: number
  mdd: number
  stale: boolean
  fetched_at_ms: number
  points?: [number, number, number][]
}

export interface CopyWatcherTargetItem {
  portfolio_id: string
  venue: string
  nickname: string
  status: string
  portfolio_type: string
  enabled: boolean
  slot_alert: boolean
  trade_alert: boolean
  current_copy_count: number
  max_copy_count: number
  available_slots: number
  has_open_slot: boolean
  min_copy_usd: number
  aum_usd?: number | null
  copier_assets_usd?: number | null
  leverage_lookup_failed?: boolean
  lead_margin_balance_usd?: number | null
  public_position_leverages?: { symbol: string; position_side: string; leverage: number; basis?: 'position_initial_margin' }[]
  profit_sharing_rate: string
  lead_url: string
  app_deeplink: string
  last_alert_ms: number
  inferred_positions: CopyWatcherInferredPosition[]
  close_summary?: { pnl_usd: number | null; positions: CopyWatcherClosedPosition[] } | null
  recent_orders: CopyWatcherOrderItem[]
  slot_updated_at_ms?: number
  trade_updated_at_ms?: number
  trade_stale?: boolean
  trade_error?: string
  trade_error_zh?: string
  uncertain_symbols?: string[]
  pending_alert_count?: number
  probe_error?: string
  probe_error_zh?: string
}

export interface CopyWatcherStatusPayload {
  demo_mode: boolean
  watcher_running: boolean
  interval_sec: number
  trade_poll_sec: number
  cooldown_sec: number
  updated_at_ms: number
  last_error?: string
  last_error_zh?: string
  open_slot_count: number
  channels: {
    bark: boolean
  }
  configured_targets: string[]
  items: CopyWatcherTargetItem[]
}

export type BarkAlertKind = 'watch_slot' | 'watch_open' | 'watch_reduce' | 'watch_close' | 'watch_one_way' | 'account_close' | 'sync_error'

export interface BarkNotificationPolicy {
  limit_hours: boolean
  start: string
  end: string
  kinds: BarkAlertKind[]
}

export interface UserSettings {
  locale: Locale
  theme: Theme
  polarity: Polarity
  display_currency?: CurrencyCode
  privacy_mode: boolean
  update_check_enabled?: boolean
  goal_enabled: boolean
  goal_target_usd: number | null
  goal_label: string
  ai_base_url: string
  ai_api_key: string
  ai_api_key_set?: boolean
  ai_model: string
  outbound_proxy_url?: string
  outbound_proxy_warning?: { message: string; message_zh: string } | null
  watcher_interval_sec?: number
  watcher_trade_interval_sec?: number
  watcher_cooldown_sec?: number
  copy_watcher_targets: string[]
  modules: {
    copy_watcher?: boolean
    copy_trading: boolean
    stocks: boolean
  }
  notifications: {
    bark_server_url: string
    bark_push_key: string
    bark_push_key_set?: boolean
    policy?: BarkNotificationPolicy
  }
}

export interface DiscoveredSubaccount {
  already_connected?: boolean
  name: string
  address: string
  equity_usd?: string
}

export type ExchangeSubaccountStatus = 'ok' | 'partial' | 'stale' | 'unavailable' | 'not_applicable'

export interface ExchangeSubaccountView {
  status: ExchangeSubaccountStatus
  discovery_status?: ExchangeSubaccountStatus
  transfers_status?: ExchangeSubaccountStatus
  updated_at_ms?: number | null
  unattributed_transfer_count?: number
  transfers_from_ms?: number | null
  accounts: {
    tree_key?: string
    linked_account_id?: string
    discovered?: boolean
    name: string
    masked_uid: string
    connected: boolean
    balance_scope?: string | string[] | null
    balances_status: ExchangeSubaccountStatus
    balance_asof_ms?: number | null
    balances: { account_type: string; currency: string; amount: string }[]
    equity_usd?: string | null
    transfers_status: ExchangeSubaccountStatus
    transfers: {
      record_id: string
      time_ms: number
      currency: string
      amount: string
      direction: 'to' | 'from'
    }[]
  }[]
}

interface MaskedExchangeCredential {
  venue_id: string
  account_id?: string
  adapter_id?: string
  label: string
  masked_api_key: string
  masked_uid?: string
  account_role?: string
  revision?: string
  has_passphrase: boolean
  enabled: boolean
}

export interface ExchangeAccountInstance {
  subaccounts?: ExchangeSubaccountView
  gate_subaccounts?: ExchangeSubaccountView
  account_id: string
  adapter_id: string
  label?: string
  configured: boolean
  has_archived_data?: boolean
  masked_uid?: string
  account_role?: string
  credential?: MaskedExchangeCredential | null
  poll_state?: Record<string, unknown> | null
  health?: VenueHealthState
}

export interface ExchangeAdapterInfo {
  venue_id: string
  display_name: string
  display_name_zh: string
  color_token: string
  auth_mode?: 'api_key' | 'wallet_address'
  requires_passphrase: boolean
  capabilities: Record<string, boolean>
  docs_url: string
  api_base_url: string
  configured: boolean
  has_archived_data?: boolean
  credential?: MaskedExchangeCredential | null
  poll_state?: Record<string, unknown> | null
  health?: VenueHealthState
  accounts?: ExchangeAccountInstance[]
}
