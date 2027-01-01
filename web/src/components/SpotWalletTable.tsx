import { useEffect, useMemo, useState } from 'react'
import { ChevronRight } from 'lucide-react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import type { DashboardData, ExchangeSummary, SpotHolding, SpotWalletBalance } from '../lib/types'
import { InstrumentMark, StockMark } from './InstrumentMark'
import { SegmentedPills } from './SegmentedPills'
import { VenueBadge } from './VenueBadge'

const STABLE_ASSETS = new Set([
  'USDT',
  'USDC',
  'USD1',
  'FDUSD',
  'USDE',
  'BUSD',
  'TUSD',
  'DAI',
  'PYUSD',
  'USDD',
  'USDS',
])

const FUTURES_COVERED_WALLETS = new Set([
  'UNIFIED',
  'UTA',
  'FUTURES',
  'PERP_MARGIN',
  'SWAP',
  'CONTRACT',
  'MARGIN',
])

const KNOWN_DOT_TOKENS = new Set([
  'binance',
  'okx',
  'bybit',
  'gate',
  'bitget',
  'mexc',
  'easicoin',
  'hyperliquid',
  'kucoin',
  'bingx',
  'htx',
])

const DUST_THRESHOLD_USD = 1

export function formatWalletType(wallet: string, isEn: boolean): string {
  switch (wallet.toUpperCase()) {
    case 'UTA':
    case 'UNIFIED': return isEn ? 'Unified Account' : '统一账户'
    case 'FUTURES': return isEn ? 'Futures Account' : '合约账户'
    case 'PERP_MARGIN': return isEn ? 'Perp Margin' : '永续保证金'
    case 'SPOT': return isEn ? 'Spot Account' : '现货账户'
    case 'FUNDING': return isEn ? 'Funding Account' : '资金账户'
    case 'VAULT': return isEn ? 'Vault' : '金库'
    case 'LENDING': return isEn ? 'Lending' : '借贷账户'
    case 'STAKING': return isEn ? 'Staking' : '质押账户'
    case 'BORROW': return isEn ? 'Net debt' : '净负债'
    case 'DUAL_INVESTMENT': return isEn ? 'Dual Investment' : '双币投资'
    case 'EARN_VALUE': return isEn ? 'Other Earn · valuation only' : '其他理财 · 仅估值'
    case 'EARN':
    case 'SAVINGS':
    case 'FINANCE': return isEn ? 'Earn / Savings' : '理财账户'
    case 'MULTIPLE': return isEn ? 'Multiple wallets' : '多个账户'
    default: return wallet || '—'
  }
}

function venueDotColor(venueId: string, colorToken?: string): string {
  const key = (colorToken || venueId || 'gate').toLowerCase().split('__')[0]
  return KNOWN_DOT_TOKENS.has(key) ? `var(--dot-${key})` : 'var(--fg-3)'
}

function isStableBalance(b: SpotWalletBalance): boolean {
  if (b.wallet_type.toUpperCase() === 'EARN_VALUE') return false
  return STABLE_ASSETS.has((b.asset || '').toUpperCase())
}

function formatQtyClean(qty: number, en: boolean): string {
  if (!Number.isFinite(qty) || Math.abs(qty) < 1e-12) return '0'
  const abs = Math.abs(qty)
  if (abs < 0.0001) return '< 0.0001'
  const maxFrac = abs >= 100 ? 2 : 4
  return qty.toLocaleString(en ? 'en-US' : 'zh-CN', { maximumFractionDigits: maxFrac })
}

function formatQtyRaw(qty: number, en: boolean): string {
  if (!Number.isFinite(qty) || Math.abs(qty) < 1e-12) return '0'
  return qty.toLocaleString(en ? 'en-US' : 'zh-CN', { maximumSignificantDigits: 14 })
}

function formatMoneyClean(usd: number | null | undefined, money: (n: number) => string): string {
  if (usd == null || !Number.isFinite(usd)) return '—'
  if (Math.abs(usd) > 0 && Math.abs(usd) < 0.005) {
    return `< ${money(0.01)}`
  }
  return money(usd)
}

interface WalletEntry extends SpotWalletBalance {
  synthetic?: boolean
  hint?: string
}

interface AccountBucket {
  venueId: string
  displayName: string
  colorToken: string
  modeTag: string
  totalEquityUsd: number
  stableUsd: number
  stocksUsd: number
  stableEntries: WalletEntry[]
  nonStableEntries: WalletEntry[]
  hasSelected: boolean
}

function buildModeTag(
  entries: WalletEntry[],
  stocksUsd: number,
  en: boolean,
): string {
  const types = new Set(entries.map(e => e.wallet_type.toUpperCase()))
  if (types.has('UNIFIED') || types.has('UTA')) {
    return en ? 'Unified' : '统一账户'
  }
  const parts: string[] = []
  if (types.has('FUTURES') || types.has('PERP_MARGIN')) parts.push(en ? 'Futures' : '合约')
  if (types.has('FUNDING')) parts.push(en ? 'Funding' : '资金')
  if (types.has('SPOT')) parts.push(en ? 'Spot' : '现货')
  if (types.has('EARN') || types.has('SAVINGS') || types.has('FINANCE') || types.has('STAKING') || types.has('EARN_VALUE')) {
    parts.push(en ? 'Earn' : '理财')
  }
  if (stocksUsd >= 0.01) parts.push(en ? 'Equities' : '美股代币')
  if (parts.length === 0) return en ? 'Empty' : '零额'
  return parts.slice(0, 2).join(' + ')
}

export function SpotWalletTable({
  stocks,
  balances,
  spotTotal,
  selected,
  exchanges = [],
  equityBreakdown,
  totalEquityUsd,
}: {
  stocks: DashboardData['extensions']['stocks']['holdings']
  balances: SpotWalletBalance[]
  spotTotal: number
  selected: SpotHolding | null
  exchanges?: ExchangeSummary[]
  equityBreakdown?: DashboardData['equity_breakdown']
  totalEquityUsd?: number
}) {
  const cur = useCurrency()
  const { locale } = useI18n()
  const en = locale === 'en'

  const [viewMode, setViewMode] = useState<'account' | 'asset'>('account')
  const [hideDust, setHideDust] = useState<boolean>(true)
  const [collapsedAccounts, setCollapsedAccounts] = useState<Set<string>>(() => new Set())
  const [expandedDustAccounts, setExpandedDustAccounts] = useState<Set<string>>(() => new Set())
  const [showLowAccounts, setShowLowAccounts] = useState<boolean>(false)
  const [collapsedAssets, setCollapsedAssets] = useState<Set<string>>(() => new Set())

  useEffect(() => {
    if (selected?.venue_id) {
      setCollapsedAccounts(prev => {
        if (!prev.has(selected.venue_id)) return prev
        const next = new Set(prev)
        next.delete(selected.venue_id)
        return next
      })
    }
  }, [selected?.venue_id, selected?.asset])

  const tokenByAsset = useMemo(
    () =>
      new Map(
        stocks
          .filter(h => h.underlying)
          .map(h => [JSON.stringify([h.venue_id, h.symbol, h.spot_token_index]), h]),
      ),
    [stocks],
  )

  const walletMark = (balance: SpotWalletBalance) => {
    const { venue_id, asset, spot_token_index } = balance
    const token = tokenByAsset.get(JSON.stringify([venue_id, asset, spot_token_index]))
    return token ? (
      <StockMark holding={token} />
    ) : (
      <InstrumentMark instrument={`${asset}_USDT`} exchange={venue_id.toUpperCase()} />
    )
  }

  const isSelectedRow = (b: SpotWalletBalance) =>
    !!selected &&
    b.venue_id === selected.venue_id &&
    b.asset === selected.asset &&
    b.spot_token_index === selected.spot_token_index

  const { accounts, totalStableUsd, allEntries } = useMemo(() => {
    if (balances.length === 0) {
      return { accounts: [] as AccountBucket[], totalStableUsd: 0, allEntries: [] as WalletEntry[] }
    }

    const exchangeById = new Map<string, ExchangeSummary>()
    for (const ex of exchanges) {
      exchangeById.set(ex.venue_id, ex)
    }

    const stocksByVenue = new Map<string, number>()
    for (const st of stocks) {
      const val = st.market_value_usd ?? 0
      if (val > 0) {
        stocksByVenue.set(st.venue_id, (stocksByVenue.get(st.venue_id) ?? 0) + val)
      }
    }

    const rawByVenue = new Map<string, WalletEntry[]>()
    for (const b of balances) {
      const list = rawByVenue.get(b.venue_id) ?? []
      const wt = b.wallet_type.toUpperCase()
      const hint =
        (wt === 'UNIFIED' || wt === 'UTA') && isStableBalance(b)
          ? en ? 'Includes futures margin' : '含合约保证金'
          : undefined
      list.push({ ...b, hint })
      rawByVenue.set(b.venue_id, list)
    }

    // Supplement isolated futures USDT margin for venues that don't expose futures in spot_wallet_balances
    for (const ex of exchanges) {
      const existing = rawByVenue.get(ex.venue_id) ?? []
      const hasFuturesCovered = existing.some(
        r => isStableBalance(r) && FUTURES_COVERED_WALLETS.has(r.wallet_type.toUpperCase()),
      )
      const futEq = ex.futures_equity_usd
      if (!hasFuturesCovered && futEq != null && futEq >= 0.01) {
        existing.push({
          venue_id: ex.venue_id,
          venue_name: ex.display_name,
          venue_name_zh: ex.display_name_zh,
          color_token: ex.color_token,
          asset: 'USDT',
          qty: futEq,
          market_value_usd: futEq,
          wallet_type: 'FUTURES',
          synthetic: true,
          hint: en ? 'Futures margin & available' : '合约保证金与可用',
        })
        rawByVenue.set(ex.venue_id, existing)
      } else if (ex.connected && !rawByVenue.has(ex.venue_id)) {
        rawByVenue.set(ex.venue_id, [])
      }
    }

    const buckets: AccountBucket[] = []
    const combinedEntries: WalletEntry[] = []
    let stableGrandTotal = 0

    for (const [venueId, entries] of rawByVenue.entries()) {
      const ex = exchangeById.get(venueId)
      const sample = entries[0]
      const displayName = ex
        ? en ? ex.display_name : ex.display_name_zh || ex.display_name
        : sample
          ? en ? sample.venue_name : sample.venue_name_zh || sample.venue_name
          : venueId.toUpperCase()
      const colorToken = ex?.color_token || sample?.color_token || venueId

      const stableEntries: WalletEntry[] = []
      const nonStableEntries: WalletEntry[] = []
      let stableUsd = 0
      let nonStableUsd = 0
      let hasSelected = false

      for (const item of entries) {
        combinedEntries.push(item)
        if (isSelectedRow(item)) hasSelected = true
        const val = item.market_value_usd ?? 0
        if (isStableBalance(item)) {
          stableEntries.push(item)
          if (val > 0) stableUsd += val
        } else {
          nonStableEntries.push(item)
          if (val > 0) nonStableUsd += val
        }
      }

      stableEntries.sort((a, b) => (b.market_value_usd ?? 0) - (a.market_value_usd ?? 0))
      nonStableEntries.sort((a, b) => (b.market_value_usd ?? 0) - (a.market_value_usd ?? 0))

      const stocksUsd = stocksByVenue.get(venueId) ?? 0
      const computedSum = stableUsd + nonStableUsd + stocksUsd
      const totalEq = ex && ex.equity_usd > 0 ? ex.equity_usd : computedSum

      stableGrandTotal += stableUsd
      buckets.push({
        venueId,
        displayName,
        colorToken,
        modeTag: buildModeTag(entries, stocksUsd, en),
        totalEquityUsd: totalEq,
        stableUsd,
        stocksUsd,
        stableEntries,
        nonStableEntries,
        hasSelected,
      })
    }

    buckets.sort((a, b) => {
      if (a.hasSelected !== b.hasSelected) return a.hasSelected ? -1 : 1
      if (Math.abs(b.stableUsd - a.stableUsd) > 0.005) return b.stableUsd - a.stableUsd
      return b.totalEquityUsd - a.totalEquityUsd
    })

    return { accounts: buckets, totalStableUsd: stableGrandTotal, allEntries: combinedEntries }
  }, [balances, exchanges, stocks, en, selected])

  const assetGroups = useMemo(() => {
    const map = new Map<
      string,
      {
        key: string
        label: string
        isStable: boolean
        isEarnVal: boolean
        totalQty: number
        totalUsd: number
        rows: WalletEntry[]
        hasSelected: boolean
      }
    >()

    for (const row of allEntries) {
      const isEarnVal = row.wallet_type.toUpperCase() === 'EARN_VALUE'
      const key = isEarnVal ? '__EARN_VALUE__' : row.asset.toUpperCase()
      const label = isEarnVal ? (en ? 'Other Earn' : '其他理财') : row.asset
      const stable = isStableBalance(row)
      const val = row.market_value_usd ?? 0
      const sel = isSelectedRow(row)

      if (hideDust && !sel && val < 0.01 && !stable) continue

      const existing = map.get(key)
      if (!existing) {
        map.set(key, {
          key,
          label,
          isStable: stable,
          isEarnVal,
          totalQty: isEarnVal ? 0 : row.qty,
          totalUsd: val,
          rows: [row],
          hasSelected: sel,
        })
      } else {
        if (!isEarnVal) existing.totalQty += row.qty
        existing.totalUsd += val
        existing.rows.push(row)
        if (sel) existing.hasSelected = true
      }
    }

    const list = Array.from(map.values())
    for (const g of list) {
      g.rows.sort((a, b) => (b.market_value_usd ?? 0) - (a.market_value_usd ?? 0))
    }
    list.sort((a, b) => {
      if (a.hasSelected !== b.hasSelected) return a.hasSelected ? -1 : 1
      if (a.isStable !== b.isStable) return a.isStable ? -1 : 1
      return b.totalUsd - a.totalUsd
    })
    return list
  }, [allEntries, hideDust, en, selected])

  // Legacy snapshot fallback: never invent a coin or wallet when itemized balances are absent
  if (balances.length === 0) {
    return (
      <section className="border-t border-[var(--border)] pt-3">
        <div className="pb-2.5 flex items-center justify-between gap-2 text-[12px]">
          <span className="text-[var(--fg-2)]">
            {en ? 'Portfolio allocation · Spot, Earn & Dust' : '账本归入现货、理财与尾仓的净值'}
          </span>
          <strong className="text-[13px] text-[var(--fg)] sensitive">{cur.money(spotTotal)}</strong>
        </div>
        <p className="py-4 text-[12px] text-[var(--fg-3)]">
          {en ? 'This snapshot contains no itemized wallet balances.' : '当前快照没有逐币钱包余额。'}
        </p>
      </section>
    )
  }

  const effectiveTotalEquity =
    totalEquityUsd != null && totalEquityUsd > 0
      ? totalEquityUsd
      : (equityBreakdown
          ? equityBreakdown.futures_margin_usd +
            equityBreakdown.copy_equity_usd +
            equityBreakdown.stocks_equity_usd +
            equityBreakdown.spot_and_other_usd
          : spotTotal)

  const stableSharePct =
    effectiveTotalEquity > 0 ? Math.min(100, (totalStableUsd / effectiveTotalEquity) * 100) : 0

  const topStableAccounts = accounts.filter(a => a.stableUsd >= 0.01)
  const legendPrimary = topStableAccounts.slice(0, 2)
  const legendOthersUsd = topStableAccounts.slice(2).reduce((s, a) => s + a.stableUsd, 0)

  const mainAccounts = hideDust
    ? accounts.filter(
        a =>
          a.hasSelected ||
          a.stableUsd >= DUST_THRESHOLD_USD ||
          a.totalEquityUsd >= DUST_THRESHOLD_USD,
      )
    : accounts
  const lowAccounts = hideDust
    ? accounts.filter(
        a =>
          !a.hasSelected &&
          a.stableUsd < DUST_THRESHOLD_USD &&
          a.totalEquityUsd < DUST_THRESHOLD_USD,
      )
    : []
  const lowAccountsSum = lowAccounts.reduce((s, a) => s + a.totalEquityUsd, 0)

  const toggleAccount = (venueId: string) => {
    setCollapsedAccounts(prev => {
      const next = new Set(prev)
      if (next.has(venueId)) next.delete(venueId)
      else next.add(venueId)
      return next
    })
  }

  const toggleDustInAccount = (venueId: string) => {
    setExpandedDustAccounts(prev => {
      const next = new Set(prev)
      if (next.has(venueId)) next.delete(venueId)
      else next.add(venueId)
      return next
    })
  }

  const toggleAssetGroup = (assetKey: string) => {
    setCollapsedAssets(prev => {
      const next = new Set(prev)
      if (next.has(assetKey)) next.delete(assetKey)
      else next.add(assetKey)
      return next
    })
  }

  const renderWalletLine = (row: WalletEntry) => {
    const isSel = isSelectedRow(row)
    const isEarnVal = row.wallet_type.toUpperCase() === 'EARN_VALUE'
    const rawTip = isEarnVal
      ? undefined
      : `${en ? 'Raw qty' : '原始数量'}: ${formatQtyRaw(row.qty, en)} ${row.asset}`
    return (
      <div
        key={`${row.venue_id}-${row.wallet_type}-${row.asset}-${row.spot_token_index ?? ''}-${row.synthetic ? 'syn' : 'raw'}`}
        className={`flex items-center justify-between gap-3 py-2 text-[12px] ${
          isSel ? 'bg-[var(--accent-soft)] -mx-2 px-2 rounded' : ''
        }`}
      >
        <div className="flex items-center gap-2 min-w-0 flex-wrap">
          <span className="px-1.5 py-0.5 rounded bg-[var(--surface-2)] border border-[var(--border)] text-[var(--fg-2)] text-[11px] shrink-0">
            {formatWalletType(row.wallet_type, en)}
          </span>
          {isEarnVal ? (
            <span className="text-[var(--fg-3)]">—</span>
          ) : (
            <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--fg)] shrink-0">
              {walletMark(row)}
              <span>{row.asset}</span>
            </span>
          )}
          {row.hint && (
            <span className="text-[var(--fg-3)] text-[11.5px] truncate">· {row.hint}</span>
          )}
          {(row.supplied ?? 0) > 0 && (
            <span className="text-[var(--fg-3)] text-[11.5px] sensitive">
              {en ? 'Supplied' : '出借'} {formatQtyClean(row.supplied!, en)}
            </span>
          )}
          {(row.borrowed ?? 0) > 0 && (
            <span className="text-[var(--fg-3)] text-[11.5px] sensitive">
              {en ? 'Borrowed' : '借入'} {formatQtyClean(row.borrowed!, en)}
            </span>
          )}
        </div>
        <div
          className="flex items-center gap-3 tabular-nums shrink-0"
          title={rawTip}
        >
          {!isEarnVal && !row.synthetic && (
            <span className="text-[var(--fg-3)] sensitive">{formatQtyClean(row.qty, en)}</span>
          )}
          <span className="font-medium text-[var(--fg)] min-w-[76px] text-right sensitive">
            {formatMoneyClean(row.market_value_usd, cur.money)}
          </span>
        </div>
      </div>
    )
  }

  const renderAccountBlock = (acc: AccountBucket) => {
    const isExpanded = !collapsedAccounts.has(acc.venueId)
    const visibleStable = hideDust
      ? acc.stableEntries.filter(r => isSelectedRow(r) || (r.market_value_usd ?? 0) >= 0.01)
      : acc.stableEntries

    const majorNonStable = hideDust
      ? acc.nonStableEntries.filter(
          r => isSelectedRow(r) || (r.market_value_usd ?? 0) >= DUST_THRESHOLD_USD,
        )
      : acc.nonStableEntries

    const dustNonStable = hideDust
      ? acc.nonStableEntries.filter(
          r => !isSelectedRow(r) && (r.market_value_usd ?? 0) < DUST_THRESHOLD_USD,
        )
      : []

    const dustSum = dustNonStable.reduce((s, r) => s + (r.market_value_usd ?? 0), 0)
    const dustOpen = expandedDustAccounts.has(acc.venueId)
    const hasDetails =
      visibleStable.length > 0 ||
      majorNonStable.length > 0 ||
      acc.stocksUsd >= 0.01 ||
      dustNonStable.length > 0

    const showTotalEquitySub =
      acc.totalEquityUsd > 0 && Math.abs(acc.totalEquityUsd - acc.stableUsd) >= 0.05

    return (
      <div key={acc.venueId} className="px-4 py-3">
        <button
          type="button"
          data-no-press="true"
          onClick={() => hasDetails && toggleAccount(acc.venueId)}
          className="w-full flex items-center justify-between gap-3 text-left group"
        >
          <div className="flex items-center gap-2 min-w-0">
            <ChevronRight
              size={13}
              className={`text-[var(--fg-3)] shrink-0 transition-transform duration-150 ${
                hasDetails ? (isExpanded ? 'rotate-90' : '') : 'opacity-25'
              }`}
            />
            <VenueBadge venueId={acc.venueId} name={acc.displayName} strong />
            <span className="text-[11px] px-1.5 py-0.5 rounded border border-[var(--border)] text-[var(--fg-3)] shrink-0">
              {acc.modeTag}
            </span>
          </div>
          <div className="text-right shrink-0">
            <div className="flex items-baseline justify-end gap-1.5">
              <span className="text-[11.5px] text-[var(--fg-3)]">
                {en ? 'Stablecoins' : '稳定币'}
              </span>
              <span className="text-[14px] font-semibold tabular-nums text-[var(--fg)] sensitive">
                {formatMoneyClean(acc.stableUsd, cur.money)}
              </span>
            </div>
            {showTotalEquitySub && (
              <div className="text-[11.5px] text-[var(--fg-3)] tabular-nums mt-0.5 sensitive">
                {en ? 'Account Equity' : '账户总净值'} {cur.money(acc.totalEquityUsd)}
              </div>
            )}
          </div>
        </button>

        {isExpanded && hasDetails && (
          <div className="mt-2 ml-4 pl-3.5 border-l border-[var(--border)] divide-y divide-[var(--border)]">
            {visibleStable.map(renderWalletLine)}
            {majorNonStable.map(renderWalletLine)}

            {acc.stocksUsd >= 0.01 && (
              <div className="flex items-center justify-between gap-3 py-2 text-[12px] text-[var(--fg-3)]">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="px-1.5 py-0.5 rounded border border-[var(--border)] text-[11px] shrink-0">
                    {en ? 'Equities' : '美股代币'}
                  </span>
                  <span className="truncate">
                    {en ? 'Non-stablecoin holdings' : '非稳定币持仓'}
                  </span>
                </div>
                <span className="tabular-nums shrink-0 sensitive">{cur.money(acc.stocksUsd)}</span>
              </div>
            )}

            {dustNonStable.length > 0 && (
              <div className="py-1.5">
                <button
                  type="button"
                  data-no-press="true"
                  onClick={() => toggleDustInAccount(acc.venueId)}
                  className="w-full flex items-center justify-between gap-2 py-0.5 text-[12px] text-[var(--fg-3)] hover:text-[var(--fg)]"
                >
                  <span className="inline-flex items-center gap-1.5 min-w-0">
                    <ChevronRight
                      size={12}
                      className={`shrink-0 transition-transform duration-150 ${dustOpen ? 'rotate-90' : ''}`}
                    />
                    <span className="truncate">
                      {en
                        ? `Small tokens (${dustNonStable.map(d => d.asset).slice(0, 4).join(' / ')}${dustNonStable.length > 4 ? ` +${dustNonStable.length - 4}` : ''})`
                        : `其他小额代币（${dustNonStable.map(d => d.asset).slice(0, 4).join(' / ')}${dustNonStable.length > 4 ? ` 等 ${dustNonStable.length} 项` : ''}）`}
                    </span>
                  </span>
                  <span className="tabular-nums shrink-0 sensitive">
                    {formatMoneyClean(dustSum, cur.money)}
                  </span>
                </button>
                {dustOpen && (
                  <div className="mt-1 pl-3 border-l border-[var(--border)] divide-y divide-[var(--border)]">
                    {dustNonStable.map(renderWalletLine)}
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    )
  }

  const visibleAssetGroups = hideDust
    ? assetGroups.filter(
        g => g.hasSelected || g.isStable || g.totalUsd >= DUST_THRESHOLD_USD,
      )
    : assetGroups
  const hiddenAssetGroups = hideDust
    ? assetGroups.filter(
        g => !g.hasSelected && !g.isStable && g.totalUsd < DUST_THRESHOLD_USD,
      )
    : []
  const hiddenAssetSum = hiddenAssetGroups.reduce((s, g) => s + g.totalUsd, 0)

  const hasUnified = allEntries.some(
    b => b.wallet_type.toUpperCase() === 'UNIFIED' || b.wallet_type.toUpperCase() === 'UTA',
  )

  return (
    <section className="space-y-3">
      {/* Top Architectural Summary Strip */}
      <div className="border border-[var(--border)] rounded-md bg-[var(--surface-2)]/40 overflow-hidden">
        <div className="grid grid-cols-1 sm:grid-cols-2 divide-y sm:divide-y-0 sm:divide-x divide-[var(--border)]">
          {/* Left: Total Stablecoins */}
          <div className="p-4 space-y-2">
            <div className="flex items-center justify-between gap-2 text-[12px] text-[var(--fg-3)]">
              <span>{en ? 'Total Stablecoins (USDT / USDC)' : '稳定币合计（USDT / USDC）'}</span>
              {effectiveTotalEquity > 0 && (
                <span className="text-[var(--fg-2)] tabular-nums">
                  {en ? `${stableSharePct.toFixed(1)}% of total` : `占总资产 ${stableSharePct.toFixed(1)}%`}
                </span>
              )}
            </div>
            <div className="text-[20px] font-semibold tracking-tight tabular-nums text-[var(--fg)] sensitive">
              {cur.money(totalStableUsd)}
            </div>
            {legendPrimary.length > 0 && (
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[var(--fg-3)]">
                {legendPrimary.map(acc => (
                  <span key={acc.venueId} className="inline-flex items-center gap-1.5">
                    <span
                      aria-hidden="true"
                      className="w-2 h-2 rounded-full shrink-0"
                      style={{ background: venueDotColor(acc.venueId, acc.colorToken) }}
                    />
                    <span>
                      {acc.displayName}{' '}
                      <strong className="font-medium text-[var(--fg)] tabular-nums sensitive">
                        {cur.money(acc.stableUsd)}
                      </strong>
                    </span>
                  </span>
                ))}
                {legendOthersUsd >= 0.01 && (
                  <span>
                    {en ? 'Others' : '其余'}{' '}
                    <strong className="font-medium text-[var(--fg)] tabular-nums sensitive">
                      {cur.money(legendOthersUsd)}
                    </strong>
                  </span>
                )}
              </div>
            )}
          </div>

          {/* Right: Portfolio Allocation Breakdown */}
          <div className="p-4 space-y-2">
            <div className="flex items-center justify-between gap-2 text-[12px] text-[var(--fg-3)]">
              <span>{en ? 'Portfolio Allocation' : '账本总资产构成'}</span>
              <span className="font-semibold text-[var(--fg)] tabular-nums sensitive">
                {cur.money(effectiveTotalEquity)}
              </span>
            </div>
            <div className="space-y-1 text-[12px]">
              {equityBreakdown && equityBreakdown.futures_margin_usd > 0 && (
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[var(--fg-2)]">
                    {en ? 'Futures / Unified Margin' : '合约 / 统一保证金'}
                  </span>
                  <span className="tabular-nums text-[var(--fg)] sensitive">
                    {cur.money(equityBreakdown.futures_margin_usd)}
                  </span>
                </div>
              )}
              {equityBreakdown && equityBreakdown.copy_equity_usd > 0 && (
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[var(--fg-2)]">
                    {en ? 'Copy Trading' : '跟单资产'}
                  </span>
                  <span className="tabular-nums text-[var(--fg)] sensitive">
                    {cur.money(equityBreakdown.copy_equity_usd)}
                  </span>
                </div>
              )}
              {equityBreakdown && equityBreakdown.stocks_equity_usd > 0 && (
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[var(--fg-2)]">
                    {en ? 'Tokenized Equities' : '美股代币持仓'}
                  </span>
                  <span className="tabular-nums text-[var(--fg)] sensitive">
                    {cur.money(equityBreakdown.stocks_equity_usd)}
                  </span>
                </div>
              )}
              <div className="flex items-center justify-between gap-2">
                <span className="text-[var(--fg-2)]">
                  {en ? 'Spot, Earn & Dust' : '现货、理财与尾仓'}
                </span>
                <span className="tabular-nums text-[var(--fg)] sensitive">
                  {cur.money(equityBreakdown?.spot_and_other_usd ?? spotTotal)}
                </span>
              </div>
            </div>
          </div>
        </div>

        {/* Hairline Stablecoin Distribution Bar */}
        {totalStableUsd > 0 && topStableAccounts.length > 0 && (
          <div className="px-4 pb-3 pt-0.5">
            <div className="w-full h-1.5 rounded-full overflow-hidden flex bg-[var(--track)]">
              {topStableAccounts.map((acc, idx) => {
                const pct = (acc.stableUsd / totalStableUsd) * 100
                if (pct < 0.05 && idx >= 3) return null
                return (
                  <div
                    key={acc.venueId}
                    title={`${acc.displayName}: ${cur.money(acc.stableUsd)} (${pct.toFixed(1)}%)`}
                    style={{
                      width: `${Math.max(pct, 0.5)}%`,
                      background: venueDotColor(acc.venueId, acc.colorToken),
                    }}
                    className={`h-full ${idx > 0 ? 'border-l border-[var(--surface)]' : ''}`}
                  />
                )
              })}
            </div>
          </div>
        )}
      </div>

      {/* View Switcher & Dust Filter Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <SegmentedPills
          size="sm"
          value={viewMode}
          onChange={setViewMode}
          options={[
            { value: 'account', label: en ? 'By Account' : '按账户', testId: 'wallet-view-account' },
            { value: 'asset', label: en ? 'By Asset' : '按币种', testId: 'wallet-view-asset' },
          ]}
        />
        <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--fg-2)] hover:text-[var(--fg)] cursor-pointer select-none">
          <input
            type="checkbox"
            data-testid="wallet-hide-dust"
            checked={hideDust}
            onChange={e => setHideDust(e.target.checked)}
            className="accent-[var(--accent)] cursor-pointer"
          />
          <span>{en ? 'Hide dust (< 1 U)' : '隐藏小额 (< 1 U)'}</span>
        </label>
      </div>

      {/* Main List */}
      <div className="border border-[var(--border)] rounded-md divide-y divide-[var(--border)] overflow-hidden bg-[var(--surface)]">
        {viewMode === 'account' ? (
          <>
            {mainAccounts.map(renderAccountBlock)}
            {lowAccounts.length > 0 && (
              <div className="bg-[var(--surface-2)]/50">
                <button
                  type="button"
                  data-no-press="true"
                  data-testid="wallet-toggle-low-accounts"
                  onClick={() => setShowLowAccounts(v => !v)}
                  className="w-full px-4 py-2.5 flex items-center justify-between gap-2 text-[12px] text-[var(--fg-3)] hover:text-[var(--fg)]"
                >
                  <span className="inline-flex items-center gap-1.5 min-w-0">
                    <ChevronRight
                      size={12}
                      className={`shrink-0 transition-transform duration-150 ${showLowAccounts ? 'rotate-90' : ''}`}
                    />
                    <span className="truncate">
                      {en
                        ? `${lowAccounts.length} empty / dust accounts (${lowAccounts.map(a => a.displayName).join(' · ')})`
                        : `其余 ${lowAccounts.length} 个零额 / 微尘账户（${lowAccounts.map(a => a.displayName).join(' · ')}）`}
                    </span>
                  </span>
                  <span className="tabular-nums shrink-0 sensitive">
                    {en ? 'Total' : '合计'} {formatMoneyClean(lowAccountsSum, cur.money)}
                  </span>
                </button>
                {showLowAccounts && (
                  <div className="divide-y divide-[var(--border)] border-t border-[var(--border)] bg-[var(--surface)]">
                    {lowAccounts.map(renderAccountBlock)}
                  </div>
                )}
              </div>
            )}
          </>
        ) : (
          <>
            {visibleAssetGroups.map(group => {
              const isOpen = !collapsedAssets.has(group.key)
              const sampleRow = group.rows[0]
              return (
                <div key={group.key} className="px-4 py-3">
                  <button
                    type="button"
                    data-no-press="true"
                    onClick={() => toggleAssetGroup(group.key)}
                    className="w-full flex items-center justify-between gap-3 text-left group"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <ChevronRight
                        size={13}
                        className={`text-[var(--fg-3)] shrink-0 transition-transform duration-150 ${
                          isOpen ? 'rotate-90' : ''
                        }`}
                      />
                      {!group.isEarnVal && sampleRow && walletMark(sampleRow)}
                      <span className="text-[13.5px] font-semibold text-[var(--fg)]">{group.label}</span>
                      {group.isStable && (
                        <span className="text-[11px] px-1.5 py-0.5 rounded bg-[var(--surface-2)] border border-[var(--border)] text-[var(--fg-2)]">
                          {en ? 'Stablecoin' : '稳定币'}
                        </span>
                      )}
                      <span className="text-[11.5px] text-[var(--fg-3)]">
                        {en
                          ? `${group.rows.length} wallet${group.rows.length > 1 ? 's' : ''}`
                          : `分布在 ${group.rows.length} 个钱包`}
                      </span>
                    </div>
                    <div className="text-right tabular-nums shrink-0">
                      <div className="text-[14px] font-semibold text-[var(--fg)] sensitive">
                        {formatMoneyClean(group.totalUsd, cur.money)}
                      </div>
                      {!group.isEarnVal && (
                        <div className="text-[11.5px] text-[var(--fg-3)] sensitive">
                          {formatQtyClean(group.totalQty, en)} {group.label}
                        </div>
                      )}
                    </div>
                  </button>
                  {isOpen && (
                    <div className="mt-2 ml-4 pl-3.5 border-l border-[var(--border)] divide-y divide-[var(--border)]">
                      {group.rows.map(row => (
                        <div
                          key={`${row.venue_id}-${row.wallet_type}-${row.asset}-${row.spot_token_index ?? ''}-${row.synthetic ? 'syn' : 'raw'}`}
                          className={`flex items-center justify-between gap-3 py-2 text-[12px] ${
                            isSelectedRow(row) ? 'bg-[var(--accent-soft)] -mx-2 px-2 rounded' : ''
                          }`}
                        >
                          <div className="flex items-center gap-2 min-w-0 flex-wrap">
                            <VenueBadge
                              venueId={row.venue_id}
                              name={en ? row.venue_name : row.venue_name_zh || row.venue_name}
                            />
                            <span className="px-1.5 py-0.5 rounded bg-[var(--surface-2)] border border-[var(--border)] text-[var(--fg-2)] text-[11px]">
                              {formatWalletType(row.wallet_type, en)}
                            </span>
                            {row.hint && (
                              <span className="text-[var(--fg-3)] text-[11.5px] truncate">· {row.hint}</span>
                            )}
                          </div>
                          <div
                            className="flex items-center gap-3 tabular-nums shrink-0"
                            title={
                              group.isEarnVal
                                ? undefined
                                : `${en ? 'Raw qty' : '原始数量'}: ${formatQtyRaw(row.qty, en)} ${row.asset}`
                            }
                          >
                            {!group.isEarnVal && !row.synthetic && (
                              <span className="text-[var(--fg-3)] sensitive">
                                {formatQtyClean(row.qty, en)}
                              </span>
                            )}
                            <span className="font-medium text-[var(--fg)] min-w-[76px] text-right sensitive">
                              {formatMoneyClean(row.market_value_usd, cur.money)}
                            </span>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )
            })}
            {hiddenAssetGroups.length > 0 && (
              <div className="px-4 py-2.5 bg-[var(--surface-2)]/50 flex items-center justify-between gap-2 text-[12px] text-[var(--fg-3)]">
                <span className="truncate">
                  {en
                    ? `Hidden ${hiddenAssetGroups.length} dust assets (${hiddenAssetGroups.map(g => g.label).slice(0, 5).join(' / ')})`
                    : `已隐藏 ${hiddenAssetGroups.length} 种小额代币（${hiddenAssetGroups.map(g => g.label).slice(0, 5).join(' / ')}${hiddenAssetGroups.length > 5 ? ' 等' : ''}）`}
                </span>
                <span className="tabular-nums shrink-0 sensitive">
                  {en ? 'Total' : '合计'} {formatMoneyClean(hiddenAssetSum, cur.money)}
                </span>
              </div>
            )}
          </>
        )}
      </div>

      {/* Footer Note */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-[var(--fg-3)]">
        <span>
          {hasUnified
            ? en
              ? 'Unified wallet balances can also back futures margin. Hover quantities for full precision.'
              : '统一账户余额可能同时用于合约保证金；悬停数值可查看交易所原始精度。'
            : en
              ? 'Hover quantities for full exchange precision.'
              : '悬停数值可查看交易所原始精度。'}
        </span>
        <span className="tabular-nums">
          {en
            ? `${accounts.length} account${accounts.length > 1 ? 's' : ''}`
            : `共 ${accounts.length} 个账户`}
        </span>
      </div>
    </section>
  )
}
