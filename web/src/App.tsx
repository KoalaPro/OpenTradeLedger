import { exchangeActions } from './lib/exchangeActions'
import { LedgerAlerts } from './components/LedgerAlerts'
import { useLedgerCommands } from './lib/useLedgerCommands'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AuthGate } from './components/AuthGate'
import { Sidebar } from './components/Sidebar'
import { TopBar } from './components/TopBar'
import { TradeDrilldownDrawer } from './components/TradeDrilldownDrawer'
import { I18nProvider } from './i18n'
import { api, ApiError } from './lib/api'
import { collectActiveWarnings } from './lib/format'
import { useLedgerNavigation } from './lib/ledgerNavigation'
import { useOnboardingWarnings } from './lib/onboardingWarnings'
import { useLedgerSession } from './lib/ledgerSession'
import { refreshDashboard, withJournal, type SavedJournal } from './lib/dashboardRefresh'
import { CurrencyProvider, DEFAULT_FX } from './lib/currency'
import { DEFAULT_SETTINGS, useLedgerDisplay } from './lib/useLedgerDisplay'
import type {
  AuthStatusPayload,
  CurrencyCode,
  DashboardData,
  ExchangeAdapterInfo,
  ExtensionSubTab,
  FxRatesPayload,
  Locale,
  VersionCheckPayload,
} from './lib/types'
import { AnalyticsPage } from './pages/AnalyticsPage'
import { ExtensionsPage } from './pages/ExtensionsPage'
import { FeesAiPage } from './pages/FeesAiPage'
import { OverviewPage } from './pages/OverviewPage'
import { SettingsPage } from './pages/SettingsPage'
import { TradesPage } from './pages/TradesPage'

const DISPLAY_SETTINGS = new Set(['theme', 'polarity', 'display_currency', 'locale', 'privacy_mode'])

function normVenue(v?: string): string {
  return !v || v.toUpperCase() === 'ALL' ? 'ALL' : v.toLowerCase()
}

function normSymbol(s?: string): string {
  return !s || s.toUpperCase() === 'ALL' ? 'ALL' : s.toUpperCase()
}

export default function App() {
  const { settings, setSettings, privacyMode, setPrivacyMode } = useLedgerDisplay()
  const [passwordReceipt, setPasswordReceipt] = useState('')
  const clearPasswordReceipt = useCallback(() => setPasswordReceipt(''), [])
  const [preferencesReady, setPreferencesReady] = useState(false)
  const initializedPrivacyRef = useRef(false)
  const settingsWrites = useRef(Promise.resolve())
  const settingsRevision = useRef(0)
  const pendingSettingsWrites = useRef(0)
  const dashboardSettingsChanged = useRef(false)
  const currencyRequest = useRef(0)
  const [pendingCurrency, setPendingCurrency] = useState<CurrencyCode | null>(null)
  const bootstrappedRef = useRef(false)
  const observedLedger = useRef<{ accounts?: string; sync?: number; exchangeSync?: number } | null>(null)
  const bootstrapRequest = useRef(0)
  const lastRefreshCheck = useRef<AuthStatusPayload | null>(null)
  const [rangeKey, setRangeKey] = useState('all')
  const [venueFilter, setVenueFilter] = useState('ALL')
  const [symbolFilter, setSymbolFilter] = useState('ALL')
  const [data, setData] = useState<DashboardData | null>(null)
  const { page, extTab, enabledTabs, navigateTo } = useLedgerNavigation(settings.modules, data)
  const [appliedScope, setAppliedScope] = useState<{
    rangeKey: string
    venueFilter: string
    symbolFilter: string
  } | null>(null)
  const [dashboardLoading, setDashboardLoading] = useState(false)
  const [bootstrapLoading, setBootstrapLoading] = useState(false)
  const { onboardingWarning, updateOnboardingWarning } = useOnboardingWarnings()
  const authGateLocaleRef = useRef<Locale | null>(null)
  const [adapters, setAdapters] = useState<ExchangeAdapterInfo[]>([])
  const [exchangeErrorCount, setExchangeErrorCount] = useState(0)
  const [fx, setFx] = useState<FxRatesPayload>(DEFAULT_FX)
  const [versionStatus, setVersionStatus] = useState<VersionCheckPayload | null>(null)
  const [error, setError] = useState('')
  const [dashboardError, setDashboardError] = useState('')
  const [bootstrapError, setBootstrapError] = useState('')
  const [drilldown, setDrilldown] = useState<{ venueId: string; venueName?: string; symbol: string; rangeKey?: string } | null>(null)
  const [drilldownOpen, setDrilldownOpen] = useState(false)

  const applyExchangeList = (ex: { adapters: ExchangeAdapterInfo[]; error_count?: number }) => {
    setAdapters(ex.adapters)
    const computedErr =
      typeof ex.error_count === 'number'
        ? ex.error_count
        : ex.adapters.filter(a => a.configured && a.credential?.enabled !== false && a.health?.status === 'error')
            .length
    setExchangeErrorCount(computedErr)
  }

  const handlePossibleAuthError = useCallback((err: unknown): boolean =>
    err instanceof ApiError && err.status === 401 && err.authRequired, [])

  const goToSettings = useCallback(() => navigateTo('settings'), [navigateTo])
  const changeExtension = useCallback((tab: ExtensionSubTab) => navigateTo('extensions', tab), [navigateTo])
  const goToNotifications = useCallback(() => {
    navigateTo('settings')
    window.setTimeout(() => {
      const el = document.querySelector('[data-testid="notifications-card"]')
      if (el && typeof el.scrollIntoView === 'function') {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      }
    }, 120)
  }, [navigateTo])

  const effVenue = page === 'trades' ? venueFilter : 'ALL'
  const effSymbol = page === 'trades' ? symbolFilter : 'ALL'

  const currentQuery = useRef({ rangeKey, effVenue, effSymbol })
  const dashboardRequest = useRef(0)
  const ledgerEpoch = useRef(0)

  useLayoutEffect(() => {
    currentQuery.current = { rangeKey, effVenue, effSymbol }
    dashboardRequest.current++
    setDashboardError('')
  }, [rangeKey, effVenue, effSymbol])

  const invalidateDashboard = useCallback(() => {
    dashboardRequest.current++
    ledgerEpoch.current++
    observedLedger.current = null
    bootstrappedRef.current = false
    initializedPrivacyRef.current = false
    pendingSettingsWrites.current = 0
    dashboardSettingsChanged.current = false
    setSettings(prev => ({
      ...DEFAULT_SETTINGS, locale: prev.locale, theme: prev.theme, polarity: prev.polarity,
    }))
    setPreferencesReady(false)
    setPrivacyMode(true)
    setPendingCurrency(null)
    setError('')
    setVenueFilter('ALL')
    setSymbolFilter('ALL')
    resetCommands()
    setDashboardError('')
    setDashboardLoading(false)
    setBootstrapLoading(false)
    setData(null)
    setBootstrapError('')
    setAppliedScope(null)
    setDrilldown(null)
    setDrilldownOpen(false)
    setAdapters([])
    setExchangeErrorCount(0)
  }, [])

  const session = useLedgerSession(invalidateDashboard)
  const { authStatus, authChecked, allowed, generation } = session
  const isAuthLocked = Boolean(authStatus.require_setup || authStatus.authenticated === false)

  useEffect(() => {
    if (isAuthLocked || page !== 'settings') clearPasswordReceipt()
  }, [isAuthLocked, page, clearPasswordReceipt])

  const loadDashboardOnly = useCallback(async (saved?: SavedJournal) => {
    if (!allowed.current) return false
    const epoch = ledgerEpoch.current
    const id = ++dashboardRequest.current
    const query = { ...currentQuery.current }
    // Recheck a saved journal silently so editing can continue uninterrupted.
    if (!saved) {
      setDashboardLoading(true)
      setDashboardError('')
    }
    try {
      const dash = await api.getDashboard(query.rangeKey, query.effVenue, query.effSymbol)
      if (epoch !== ledgerEpoch.current || id !== dashboardRequest.current || !allowed.current) return false
      const next = saved ? withJournal(dash, saved, true) : dash
      setData(prev => refreshDashboard(prev, next))
      setAppliedScope({
        rangeKey: dash.range_key || query.rangeKey,
        venueFilter: normVenue(dash.venue_filter ?? query.effVenue),
        symbolFilter: normSymbol(dash.symbol_filter ?? query.effSymbol),
      })
      if (!saved) setDashboardError('')
      return true
    } catch (e) {
      if (id !== dashboardRequest.current || handlePossibleAuthError(e) || saved) return false
      setDashboardError(e instanceof Error ? e.message : 'Failed to load data')
      return false
    } finally {
      if (id === dashboardRequest.current) setDashboardLoading(false)
    }
  }, [allowed, handlePossibleAuthError])

  const loadAll = useCallback(async () => {
    if (!allowed.current) return false
    const epoch = ledgerEpoch.current
    const requestId = ++bootstrapRequest.current
    const revision = settingsRevision.current
    const writing = pendingSettingsWrites.current > 0
    setBootstrapLoading(true)
    try {
      const [loaded, pref, ex] = await Promise.all([loadDashboardOnly(), api.getSettings(), api.listExchanges()])
      if (epoch !== ledgerEpoch.current || requestId !== bootstrapRequest.current) return false
      const pendingAuthLocale = authGateLocaleRef.current
      const effectivePref = pendingAuthLocale ? { ...pref, locale: pendingAuthLocale } : pref
      if (pendingAuthLocale) {
        authGateLocaleRef.current = null
        void api.updateSettings({ locale: pendingAuthLocale }).catch(() => {})
      }
      if (!writing && revision === settingsRevision.current) setSettings(effectivePref)
      if (!initializedPrivacyRef.current) {
        initializedPrivacyRef.current = true
        setPrivacyMode(Boolean(effectivePref.privacy_mode))
        setPreferencesReady(true)
      }
      applyExchangeList(ex)
      setBootstrapError('')
      return loaded
    } catch (e) {
      if (epoch !== ledgerEpoch.current || requestId !== bootstrapRequest.current || handlePossibleAuthError(e)) return false
      if (!initializedPrivacyRef.current) {
        bootstrappedRef.current = false
      }
      setBootstrapError(e instanceof Error ? e.message : 'Failed to load settings')
      return false
    } finally {
      if (epoch === ledgerEpoch.current && requestId === bootstrapRequest.current) {
        setBootstrapLoading(false)
      }
    }
  }, [allowed, loadDashboardOnly, handlePossibleAuthError])

  useEffect(() => {
    if (!authChecked || isAuthLocked) {
      bootstrappedRef.current = false
      return
    }
    if (!bootstrappedRef.current) {
      bootstrappedRef.current = true
      void loadAll()
      return
    }
    void loadDashboardOnly()
  }, [authChecked, isAuthLocked, generation, rangeKey, effVenue, effSymbol, loadAll, loadDashboardOnly])

  const { account_revision: accounts, last_sync_ms: sync } = authStatus
  const watching = page === 'extensions' && extTab === 'watcher'
  const gateSettingsVisible = page === 'settings' && !authStatus.explicit_demo_mode &&
    adapters.some(adapter => adapter.venue_id === 'gate' && adapter.configured)
  useEffect(() => {
    if (!authChecked || isAuthLocked) return
    const previous = observedLedger.current
    if (!previous) {
      observedLedger.current = { accounts, sync, exchangeSync: sync }
      return
    }
    // A busy NAS can complete several syncs during a single dashboard read.
    // Consume only the newest revision once the current request has settled.
    if (bootstrapLoading || dashboardLoading || lastRefreshCheck.current === authStatus) return
    const refreshExchanges = previous.accounts !== accounts || (gateSettingsVisible && previous.exchangeSync !== sync)
    // Public positions poll independently. Leave the revision pending so the next
    // ledger view loads the newest sync once, even after a long watch session.
    if (!refreshExchanges && (watching || previous.sync === sync)) return
    lastRefreshCheck.current = authStatus
    const read = refreshExchanges ? loadAll : loadDashboardOnly
    void read().then(loaded => {
      if (loaded && observedLedger.current === previous) {
        observedLedger.current = { accounts, sync, exchangeSync: refreshExchanges ? sync : previous.exchangeSync }
      }
    })
  }, [authStatus, authChecked, isAuthLocked, accounts, sync, watching, gateSettingsVisible, bootstrapLoading, dashboardLoading, loadAll, loadDashboardOnly])

  const versionCheckedSecRef = useRef<number>(0)
  useEffect(() => {
    if (versionStatus?.checked_sec) {
      versionCheckedSecRef.current = versionStatus.checked_sec
    }
  }, [versionStatus?.checked_sec])

  useEffect(() => {
    if (!authChecked || isAuthLocked) return
    api
      .getFxRates()
      .then(res => setFx(res))
      .catch(() => {})
    api
      .getVersionCheck(false)
      .then(res => setVersionStatus(res))
      .catch(() => {})
  }, [authChecked, isAuthLocked])

  useEffect(() => {
    if (!authChecked || isAuthLocked || settings.update_check_enabled === false) return
    const CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
    const recheckIfDue = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      const nowSec = Math.floor(Date.now() / 1000)
      if (nowSec - versionCheckedSecRef.current < 6 * 60 * 60) return
      api
        .getVersionCheck(false)
        .then(res => setVersionStatus(res))
        .catch(() => {})
    }
    const timer = window.setInterval(recheckIfDue, CHECK_INTERVAL_MS)
    const handleVisibility = () => {
      if (document.visibilityState === 'visible') recheckIfDue()
    }
    document.addEventListener('visibilitychange', handleVisibility)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', handleVisibility)
    }
  }, [authChecked, isAuthLocked, settings.update_check_enabled])

  const handleCheckVersion = useCallback(
    async (force = true): Promise<VersionCheckPayload | null> => {
      try {
        const res = await api.getVersionCheck(force)
        setVersionStatus(res)
        return res
      } catch (e) {
        handlePossibleAuthError(e)
        return null
      }
    },
    [handlePossibleAuthError],
  )

  const handleUpdateSettings = useCallback(async (patch: Record<string, unknown>, showPageError = true) => {
    const epoch = ledgerEpoch.current
    const revision = ++settingsRevision.current
    const currency = patch.display_currency as CurrencyCode | undefined
    if (currency) {
      currencyRequest.current = revision
      setPendingCurrency(currency)
    }
    setError('')
    pendingSettingsWrites.current++
    const save = settingsWrites.current.then(async () => {
      if (epoch !== ledgerEpoch.current || !allowed.current) return
      const next = await api.updateSettings(patch)
      if (epoch !== ledgerEpoch.current) return
      setSettings(next)
      if (Object.keys(patch).some(key => !DISPLAY_SETTINGS.has(key))) dashboardSettingsChanged.current = true
      if (typeof patch.privacy_mode === 'boolean') {
        setPrivacyMode(next.privacy_mode)
        session.notifyOtherTabs()
      }
    })
    settingsWrites.current = save.catch(() => {})
    try {
      await save
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Failed to update settings'
      if (epoch === ledgerEpoch.current && !handlePossibleAuthError(e) && showPageError) setError(message)
      return message
    } finally {
      if (epoch === ledgerEpoch.current) pendingSettingsWrites.current--
      if (currency && currencyRequest.current === revision) setPendingCurrency(null)
      if (epoch === ledgerEpoch.current && !pendingSettingsWrites.current && dashboardSettingsChanged.current) {
        dashboardSettingsChanged.current = false
        await loadDashboardOnly()
      }
    }
  }, [allowed, handlePossibleAuthError, loadDashboardOnly, session.notifyOtherTabs])

  const { manualSyncing, lastSyncResult, generatingAi, handleSync, handleSaveJournal, handleGenerateAi, resetCommands } =
    useLedgerCommands({
      ledgerEpoch, allowed, loadAll, loadDashboardOnly, setError, handlePossibleAuthError,
      locale: settings.locale, rangeKey, demoMode: data?.demo_mode, setData,
    })

  const handleInspectSymbol = useCallback((venueId: string, symbol: string, venueName?: string, drilldownRange?: string) => {
    setDrilldown({ venueId: venueId.toLowerCase(), venueName, symbol, rangeKey: drilldownRange })
    setDrilldownOpen(true)
  }, [])

  const handleOpenInTrades = (venueId: string, symbol: string, targetRangeKey?: string) => {
    setDrilldownOpen(false)
    if (targetRangeKey) {
      setRangeKey(targetRangeKey)
    } else if (drilldown?.rangeKey) {
      setRangeKey(drilldown.rangeKey)
    }
    setVenueFilter(venueId.toLowerCase())
    setSymbolFilter(symbol)
    navigateTo('trades')
  }

  useLayoutEffect(() => {
    setDrilldown(null)
    setDrilldownOpen(false)
  }, [data?.demo_mode])

  const visibleError = error || dashboardError || bootstrapError
  const activeCurrency: CurrencyCode = pendingCurrency || settings.display_currency || 'USDT'
  const activeWarnings = useMemo(() => collectActiveWarnings(data, adapters), [data, adapters])
  const warningSummaryTitle = useMemo(
    () =>
      activeWarnings
        .map(w => {
          const name = settings.locale === 'en' ? w.display_name : w.display_name_zh || w.display_name
          const text = settings.locale === 'en' ? w.summary || w.summary_zh : w.summary_zh || w.summary
          return `${name}: ${text}`
        })
        .join(' | '),
    [activeWarnings, settings.locale],
  )

  const needsFirstAccount = !data?.demo_mode && data?.has_live_data === false
  const needsAccountSnapshot = data && !data.demo_mode && data.exchanges.length === 0 &&
    activeWarnings.length === 0 && adapters.some(adapter => adapter.configured)

  const isFilterScopeMismatch = Boolean(
    page !== 'settings' &&
      data &&
      (!appliedScope ||
        appliedScope.venueFilter !== normVenue(effVenue) ||
        appliedScope.symbolFilter !== normSymbol(effSymbol)),
  )

  const isRangeScopeMismatch = Boolean(
    page !== 'settings' &&
      data &&
      (!appliedScope || data.range_key !== rangeKey || appliedScope.rangeKey !== rangeKey),
  )

  const isScopeMismatch = isFilterScopeMismatch || isRangeScopeMismatch
  const scopeFailureMsg = dashboardError || (!preferencesReady ? bootstrapError || error : '')

  const isLoadingAny = dashboardLoading || bootstrapLoading
  const isWaitingForScope = Boolean(
    isLoadingAny ||
      (authChecked && !isAuthLocked && !bootstrappedRef.current && !scopeFailureMsg) ||
      (isScopeMismatch && !dashboardError),
  )

  const handleRetryDashboard = useCallback(() => {
    setError('')
    setBootstrapError('')
    setDashboardError('')
    if (!preferencesReady || !data) {
      bootstrappedRef.current = true
      void loadAll()
    } else {
      void loadDashboardOnly()
    }
  }, [preferencesReady, data, loadAll, loadDashboardOnly])

  const canRenderSettings = page === 'settings' && (preferencesReady || Boolean(visibleError))
  const showFullPageErrorState =
    page !== 'settings' &&
    !(page === 'trades' && preferencesReady && Boolean(data)) &&
    !isWaitingForScope &&
    Boolean(scopeFailureMsg) &&
    (!preferencesReady || !data || isScopeMismatch)
  const showFullPageLoadingState =
    page === 'settings'
      ? !canRenderSettings
      : !(page === 'trades' && preferencesReady && Boolean(data)) &&
        !showFullPageErrorState &&
        (!preferencesReady || !data || isScopeMismatch)
  const canMountDataPages =
    preferencesReady &&
    Boolean(data) &&
    (page === 'trades' || (!isFilterScopeMismatch && !showFullPageErrorState))

  return (
    <I18nProvider locale={settings.locale}>
      <CurrencyProvider currency={activeCurrency} fx={fx}>
        <div className="otl-session-check" role="status" data-testid="session-check-status">
          {settings.locale === 'en' ? 'Checking ledger access…' : '正在核对账本…'}
        </div>

        {authChecked && (
          <AuthGate
            auth={authStatus}
            authChecked={authChecked}
            locale={settings.locale}
            onToggleLocale={() =>
              setSettings(prev => {
                const nextLocale: Locale = prev.locale === 'zh-CN' ? 'en' : 'zh-CN'
                authGateLocaleRef.current = nextLocale
                return { ...prev, locale: nextLocale }
              })
            }
            lockUnconfirmed={session.lockUnconfirmed}
            onUnlocked={session.unlocked}
          />
        )}

        {session.checkError && (
          <div className="min-h-screen grid place-content-center text-center gap-3" role="alert">
            <p>{settings.locale === 'en' ? 'Could not check ledger access.' : '暂时无法确认账本访问状态。'}</p>
            <button type="button" className="otl-btn otl-btn-primary justify-self-center" onClick={() => void session.check()}>
              {settings.locale === 'en' ? 'Retry' : '重试'}
            </button>
          </div>
        )}

        {authChecked && !isAuthLocked && (
          <div
            data-testid="otl-root"
            className="min-h-screen flex flex-col md:flex-row bg-[var(--bg)] text-[var(--fg)]"
          >
            <Sidebar
              page={page}
              onNavigate={next => {
                if (next === 'trades') {
                  setVenueFilter('ALL')
                  setSymbolFilter('ALL')
                }
                navigateTo(next)
                if (next === 'settings' && versionStatus?.update_available) {
                  window.setTimeout(() => {
                    const el = document.querySelector('[data-testid="version-update-card"]')
                    if (el && typeof el.scrollIntoView === 'function') {
                      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
                    }
                  }, 120)
                }
              }}
              showExtensions={enabledTabs.length > 0}
              lastSyncMs={data?.last_sync_ms ?? 0}
              manualSyncing={manualSyncing}
              syncResult={lastSyncResult}
              syncPartialWarning={!data?.demo_mode && activeWarnings.length > 0}
              syncWarningTitle={warningSummaryTitle}
              onSync={() => void handleSync()}
              authEnabled={Boolean(authStatus.enabled)}
              onLock={() => void session.lock()}
              versionStatus={versionStatus}
            />

            <div className="flex-1 flex flex-col min-w-0">
              <TopBar
                page={page}
                demoMode={Boolean(data?.demo_mode)}
                reconciledZero={Boolean(data && !(watching && sync && sync !== data.last_sync_ms) && !needsFirstAccount && !needsAccountSnapshot && !data.summary.net_principal_incomplete && data.reconciliation.residual_verified !== false && Math.abs(data.reconciliation.residual_usd) < 0.01)}
                theme={settings.theme}
                onChangeTheme={next => void handleUpdateSettings({ theme: next })}
                polarity={settings.polarity}
                onTogglePolarity={() =>
                  void handleUpdateSettings({
                    polarity: settings.polarity === 'cn' ? 'global' : 'cn',
                  })
                }
                privacyMode={privacyMode}
                onTogglePrivacy={() => setPrivacyMode(v => !v)}
                locale={settings.locale}
                onToggleLocale={() =>
                  void handleUpdateSettings({ locale: settings.locale === 'zh-CN' ? 'en' : 'zh-CN' })
                }
                currency={activeCurrency}
                onChangeCurrency={next => void handleUpdateSettings({ display_currency: next })}
                rangeKey={rangeKey}
                onChangeRange={setRangeKey}
                exchangeErrorCount={exchangeErrorCount}
                activeWarnings={data?.demo_mode ? [] : activeWarnings}
                onInspectErrors={() => navigateTo('settings')}
              />

              <main className="flex-1 px-6 sm:px-8 lg:px-10 pb-12 max-w-[1400px] w-full mx-auto">
                <LedgerAlerts
                  visibleError={visibleError}
                  canRetry={page === 'settings' && (!data || !preferencesReady) && !isLoadingAny}
                  handleRetryDashboard={handleRetryDashboard}
                  locale={settings.locale}
                  onboardingWarning={onboardingWarning}
                  updateOnboardingWarning={updateOnboardingWarning}
                  showFullPageErrorState={showFullPageErrorState}
                  showFullPageLoadingState={showFullPageLoadingState}
                />

                {canMountDataPages && page !== 'settings' && (
                  <div
                    key={`${page}-${data?.demo_mode ? 'demo' : 'live'}`}
                    hidden={page !== 'trades' && isRangeScopeMismatch}
                    className="otl-page-enter"
                  >
                    {page === 'overview' && (needsFirstAccount || needsAccountSnapshot) && (
                      <section className="py-16 px-5 text-center space-y-4">
                        <h2 className="t-h2">
                          {needsFirstAccount
                            ? (settings.locale === 'en' ? 'No exchange connected yet' : '尚未连接交易所')
                            : (settings.locale === 'en' ? 'Waiting for account data' : '尚未获取账户数据')}
                        </h2>
                        <button
                          type="button"
                          className="otl-btn otl-btn-primary"
                          onClick={() => navigateTo('settings')}
                        >
                          {needsFirstAccount
                            ? (settings.locale === 'en' ? 'Add your first account' : '添加第一个账户')
                            : (settings.locale === 'en' ? 'Check account connection' : '检查账户连接')}
                        </button>
                      </section>
                    )}
                    {page === 'overview' && data && !needsFirstAccount && !needsAccountSnapshot && (
                      <OverviewPage
                        data={data}
                        activeWarnings={activeWarnings}
                        enableStockTab={enabledTabs.includes('stock')}
                        enableWatcherTab={enabledTabs.includes('watcher')}
                        onNavigate={navigateTo}
                        onInspectSymbol={handleInspectSymbol}
                      />
                    )}
                    {page === 'trades' && data && (
                      <TradesPage
                        data={data}
                        venueFilter={venueFilter}
                        onVenueChange={setVenueFilter}
                        symbolFilter={symbolFilter}
                        onSymbolChange={setSymbolFilter}
                        onSaveJournal={handleSaveJournal}
                        onInspectSymbol={handleInspectSymbol}
                        scopeReady={!isScopeMismatch}
                        scopeLoading={isWaitingForScope}
                        scopeError={isScopeMismatch && !isWaitingForScope ? dashboardError : ''}
                        onRetryScope={handleRetryDashboard}
                        activeWarnings={activeWarnings}
                      />
                    )}
                    {page === 'analytics' && data && (
                      <AnalyticsPage
                        data={data}
                        rangeKey={rangeKey}
                        onRangeChange={setRangeKey}
                        onInspectSymbol={handleInspectSymbol}
                        settings={settings}
                        onUpdateSettings={handleUpdateSettings}
                      />
                    )}
                    {page === 'fees' && data && (
                      <FeesAiPage
                        data={data}
                        settings={settings}
                        generating={generatingAi}
                        onGenerate={handleGenerateAi}
                        onGoConfigureAi={goToSettings}
                      />
                    )}
                    {page === 'extensions' && data && (
                      <ExtensionsPage
                        data={data}
                        enableWatcher={enabledTabs.includes('watcher')}
                        enableCopy={enabledTabs.includes('copy')}
                        enableStocks={enabledTabs.includes('stock')}
                        requestedTab={extTab}
                        onTabChange={changeExtension}
                        onInspectSymbol={handleInspectSymbol}
                        onGoSettings={goToNotifications}
                      />
                    )}
                  </div>
                )}

                {page === 'settings' && canRenderSettings && (
                  <div
                    key={`settings-${data?.demo_mode ? 'demo' : 'live'}`}
                    className="otl-page-enter"
                  >
                      <SettingsPage
                        settings={pendingCurrency ? { ...settings, display_currency: pendingCurrency } : settings}
                        adapters={adapters}
                        dashboardWarnings={activeWarnings}
                        demoMode={Boolean(
                          data?.explicit_demo_mode ??
                            authStatus.explicit_demo_mode ??
                            data?.demo_mode,
                        )}
                        authStatus={authStatus}
                        passwordReceipt={passwordReceipt}
                        onPasswordReceiptShown={clearPasswordReceipt}
                        onAuthChanged={(next, receipt) => {
                          session.changed(next)
                          setPasswordReceipt(receipt)
                        }}
                        onLockNow={session.lock}
                        versionStatus={versionStatus}
                        onCheckVersion={handleCheckVersion}
                        onUpdateSettings={async patch => {
                          const failure = await handleUpdateSettings(patch, false)
                          if (failure) return failure
                          if (typeof patch.update_check_enabled === 'boolean') {
                            void handleCheckVersion(false)
                          }
                        }}
                        {...exchangeActions({
                          locale: settings.locale, session, loadAll, updateOnboardingWarning, handlePossibleAuthError, setError,
                        })}
                      />
                  </div>
                )}
              </main>
            </div>
          </div>
        )}

        {drilldown && authChecked && preferencesReady && !isAuthLocked && (
          <TradeDrilldownDrawer
            venueId={drilldown.venueId}
            venueName={drilldown.venueName}
            symbol={drilldown.symbol}
            rangeKey={drilldown.rangeKey ?? rangeKey}
            open={drilldownOpen}
            onClose={() => setDrilldownOpen(false)}
            onOpenInTrades={handleOpenInTrades}
          />
        )}
      </CurrencyProvider>
    </I18nProvider>
  )
}
