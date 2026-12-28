import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, Plus } from 'lucide-react'
import { FloatingToastViewport } from '../components/FloatingToast'
import { VenueBadge } from '../components/VenueBadge'
import { AccessPasswordCard } from '../components/settings/AccessPasswordCard'
import { AiConfigCard } from '../components/settings/AiConfigCard'
import { BarkNotifyCard } from '../components/settings/BarkNotifyCard'
import {
  ExchangeConnectModal,
  type ExchangeConnectSession,
} from '../components/settings/ExchangeConnectModal'
import {
  ExchangeDeleteModal,
  type DeletingExchangeTarget,
} from '../components/settings/ExchangeDeleteModal'
import {
  ExchangeImportModal,
  type ImportingExchangeTarget,
} from '../components/settings/ExchangeImportModal'
import {
  ExchangeRenameModal,
  type RenamingExchangeTarget,
} from '../components/settings/ExchangeRenameModal'
import { AccountFamilyList, familyChildren } from '../components/settings/AccountFamilyList'
import { ExchangeSubaccounts } from '../components/settings/ExchangeSubaccounts'
import { PreferencesAndGoalSection } from '../components/settings/PreferencesAndGoalSection'
import {
  AccountHealthAlerts,
  AccountStatusPill,
  type AccountVisualStatus,
  formatRoleLabel,
  getAccountVisualStatus,
  normalizeAdapterAccounts,
  renderMaskedErrorText,
  resolveAccountWarnings,
} from '../components/settings/settingsHelpers'
import { VersionUpgradeCard } from '../components/settings/VersionUpgradeCard'
import { useI18n } from '../i18n'
import type { ExchangeUpsertPayload } from '../lib/api'
import type {
  AuthStatusPayload,
  DashboardWarningItem,
  ExchangeAccountInstance,
  ExchangeAdapterInfo,
  UserSettings,
  VersionCheckPayload,
} from '../lib/types'

interface SettingsPageProps {
  settings: UserSettings
  adapters: ExchangeAdapterInfo[]
  dashboardWarnings?: DashboardWarningItem[]
  demoMode: boolean
  authStatus?: AuthStatusPayload
  onAuthChanged?: (next: AuthStatusPayload, receipt: string) => void
  passwordReceipt?: string
  onPasswordReceiptShown?: () => void
  onLockNow?: () => Promise<void>
  versionStatus?: VersionCheckPayload | null
  onCheckVersion?: (force?: boolean) => Promise<VersionCheckPayload | null>
  onUpdateSettings: (patch: Record<string, unknown>) => Promise<void | string>
  onUpsertExchange: (
    body: ExchangeUpsertPayload,
    onStep?: (step: 'verifying' | 'syncing' | 'done') => void,
  ) => Promise<{
    failedSubaccounts?: Array<{ address: string; name: string; error?: string; error_zh?: string }>
  } | void>
  onRenameExchange?: (venueId: string, label: string, expectedRevision?: string) => Promise<void>
  onDeleteExchange: (venueId: string, keepData?: boolean, expectedRevision?: string) => Promise<void>
  onTestExchange: (venueId: string, isRetry?: boolean) => Promise<void>
  onImportChanged?: () => Promise<void>
  onToggleDemo: (enabled: boolean) => Promise<void>
}

export function SettingsPage({
  settings,
  adapters,
  dashboardWarnings = [],
  demoMode,
  authStatus,
  onAuthChanged,
  passwordReceipt,
  onPasswordReceiptShown,
  onLockNow,
  versionStatus,
  onCheckVersion,
  onUpdateSettings: persistSettings,
  onUpsertExchange,
  onRenameExchange,
  onDeleteExchange,
  onTestExchange,
  onImportChanged,
  onToggleDemo,
}: SettingsPageProps) {
  const { locale, t } = useI18n()
  const isZh = locale === 'zh-CN'

  const [connectSession, setConnectSession] = useState<ExchangeConnectSession | null>(null)
  const [renamingTarget, setRenamingTarget] = useState<RenamingExchangeTarget | null>(null)
  const [deletingTarget, setDeletingTarget] = useState<DeletingExchangeTarget | null>(null)
  const [importingTarget, setImportingTarget] = useState<ImportingExchangeTarget | null>(null)
  const [showOtherAdapters, setShowOtherAdapters] = useState(false)
  const [busyVenue, setBusyVenue] = useState('')
  const [statusMsg, setStatusMsg] = useState('')
  const [errorMsg, setErrorMsg] = useState('')

  const statusTimerRef = useRef<number | null>(null)
  const modalSeqRef = useRef<number>(0)

  const adapterRows = useMemo(() => adapters.map(ad => {
    const accounts = normalizeAdapterAccounts(ad)
    const discoveredOnly = demoMode ? 0 : accounts.reduce((count, account) =>
      count + familyChildren(account).filter(child => !child.linked_account_id).length, 0)
    return { ad, accounts, discoveredOnly }
  }), [adapters, demoMode])
  const activeAdapterRows = useMemo(
    () => adapterRows.filter(row => row.accounts.length > 0),
    [adapterRows],
  )
  const inactiveAdapterRows = useMemo(
    () => adapterRows.filter(row => row.accounts.length === 0),
    [adapterRows],
  )
  const connectedAdapterCount = useMemo(
    () => adapterRows.filter(row => row.accounts.some(a => a.configured)).length,
    [adapterRows],
  )
  const firstLiveConnection = demoMode && connectedAdapterCount === 0

  const flashOk = useCallback((msg: string, ms = 3200) => {
    if (statusTimerRef.current !== null) {
      window.clearTimeout(statusTimerRef.current)
    }
    setErrorMsg('')
    setStatusMsg(msg)
    statusTimerRef.current = window.setTimeout(() => {
      setStatusMsg('')
      statusTimerRef.current = null
    }, ms)
  }, [])

  useEffect(() => {
    if (passwordReceipt) {
      flashOk(passwordReceipt)
      onPasswordReceiptShown?.()
    }
  }, [passwordReceipt, flashOk, onPasswordReceiptShown])

  useEffect(() => {
    return () => {
      if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current)
    }
  }, [])

  const onUpdateSettings = async (patch: Record<string, unknown>) => {
    setStatusMsg('')
    setErrorMsg('')
    try {
      const failure = await persistSettings(patch)
      if (!failure) return true
      setErrorMsg(failure)
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : isZh ? '设置保存失败' : 'Failed to save settings',
      )
    }
    return false
  }

  const openAccountForm = (
    ad: ExchangeAdapterInfo,
    opts?: { account?: ExchangeAccountInstance; createNew?: boolean },
  ) => {
    const acct = opts?.account
    const creatingNew = Boolean(opts?.createNew)
    const nextNum = normalizeAdapterAccounts(ad).length + 1
    const initialLabel = creatingNew
      ? isZh
        ? `${ad.display_name_zh || ad.display_name} 账号${nextNum}`
        : `${ad.display_name} #${nextNum}`
      : acct?.credential?.label || acct?.label || ad.display_name

    modalSeqRef.current += 1
    setConnectSession({
      seq: modalSeqRef.current,
      venueId: ad.venue_id,
      editingAccountId: creatingNew ? '' : acct?.account_id || ad.venue_id,
      isCreateNew: creatingNew,
      editingWasConfigured: Boolean(!creatingNew && acct?.configured),
      formRevision: creatingNew ? 'absent' : acct?.configured ? acct.credential?.revision : 'absent',
      initialLabel,
    })
  }

  const handleTest = async (accountId: string, displayLabel: string, isRetry = false) => {
    setBusyVenue(accountId)
    setErrorMsg('')
    try {
      await onTestExchange(accountId, isRetry)
      flashOk(
        isRetry
          ? isZh
            ? `${displayLabel} 连接与数据同步已恢复正常`
            : `${displayLabel} connection & sync restored`
          : isZh
            ? `${displayLabel} 只读连接验证正常`
            : `${displayLabel} read-only connection verified`,
      )
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Connection test failed')
    } finally {
      setBusyVenue('')
    }
  }

  function accountDetails(
    ad: ExchangeAdapterInfo,
    acct: ExchangeAccountInstance,
    { inferredRole, customLbl, passLabel }: { inferredRole?: string; customLbl?: string; passLabel?: string },
  ) {
    const vStatus = getAccountVisualStatus(acct)
    const roleBadge = formatRoleLabel(inferredRole || acct.account_role || acct.credential?.account_role, isZh)
    const uidTag = acct.masked_uid || acct.credential?.masked_uid
    const maskedKey = acct.configured && acct.credential?.masked_api_key
    const archived = passLabel === undefined
      ? (isZh ? '本地历史记录已封存' : 'Local history archived')
      : (isZh ? '本地历史记录已封存（凭证已解绑）' : 'Local history archived (unbound)')
    const errReason = isZh
      ? acct.health?.error_reason_zh || acct.health?.error_reason || ''
      : acct.health?.error_reason || acct.health?.error_reason_zh || ''
    const rawErr = acct.health?.raw_error || ''
    const acctWarnings = resolveAccountWarnings(acct, dashboardWarnings, isZh)
    return {
      vStatus,
      badges: (
        <>
          {roleBadge && (
            <span className="px-1.5 py-0.5 rounded border border-[var(--border)] bg-[var(--surface-2)] text-[11px] text-[var(--fg-2)]">
              {roleBadge}
            </span>
          )}
          <AccountStatusPill
            accountId={acct.account_id}
            status={vStatus}
            hasWarnings={acctWarnings.length > 0}
            connectedLabel={t('set_connected')}
            isZh={isZh}
          />
        </>
      ),
      credentials: (
        <div className="text-[12px] text-[var(--fg-3)] mt-0.5 truncate">
          {maskedKey && customLbl && <span className="text-[var(--fg-2)]">{customLbl} · </span>}
          {uidTag && (!maskedKey || ad.auth_mode !== 'wallet_address') && (
            <><span className="font-mono text-[var(--fg-2)] sensitive">UID {uidTag}</span>{' · '}</>
          )}
          {maskedKey ? (
            <>
              <span className="font-mono text-[var(--fg-2)] sensitive">{maskedKey}</span>
              {passLabel !== undefined && ` · ${passLabel}`}
            </>
          ) : archived}
        </div>
      ),
      alerts: (
        <AccountHealthAlerts
          accountId={acct.account_id}
          status={vStatus}
          errReason={errReason}
          rawErr={rawErr}
          warnings={acctWarnings}
        />
      ),
    }
  }

  const extractCustomLabel = (ad: ExchangeAdapterInfo, acct: ExchangeAccountInstance): string => {
    const raw = (acct.credential?.label || acct.label || '').trim()
    if (!raw) return ''
    const low = raw.toLowerCase()
    if (
      low === ad.display_name.toLowerCase() ||
      low === (ad.display_name_zh || '').toLowerCase() ||
      low === ad.venue_id.toLowerCase()
    ) {
      return ''
    }
    return raw
  }

  const openRenameForm = (
    ad: ExchangeAdapterInfo,
    acct: ExchangeAccountInstance,
    displayName: string,
  ) => {
    modalSeqRef.current += 1
    setRenamingTarget({
      seq: modalSeqRef.current,
      adapter: ad,
      accountId: acct.account_id,
      currentCustomLabel: extractCustomLabel(ad, acct),
      currentDisplayName: displayName,
      formRevision: acct.configured ? acct.credential?.revision : 'absent',
    })
  }

  const renderAccountActions = (
    ad: ExchangeAdapterInfo,
    acct: ExchangeAccountInstance,
    vStatus: AccountVisualStatus,
    acctDisplayLabel: string,
  ) => {
    const aid = acct.account_id
    const adIsWallet = ad.auth_mode === 'wallet_address'
    if (acct.configured) {
      return (
        <>
          <button
            type="button"
            data-testid={`test-adapter-${aid}`}
            disabled={busyVenue === aid}
            onClick={() => void handleTest(aid, acctDisplayLabel, vStatus === 'error')}
            className="otl-btn"
          >
            {busyVenue === aid
              ? isZh
                ? '检测中…'
                : 'Testing…'
              : vStatus === 'error'
                ? isZh
                  ? '重试连接'
                  : 'Retry'
                : t('set_test')}
          </button>

          {onRenameExchange && (
            <button
              type="button"
              data-testid={`rename-adapter-${aid}`}
              onClick={() => openRenameForm(ad, acct, acctDisplayLabel)}
              title={isZh ? '仅修改账户名称，无需重填 API 密钥' : 'Rename account without re-entering credentials'}
              className="otl-btn"
            >
              {isZh ? '改名' : 'Rename'}
            </button>
          )}

          <button
            type="button"
            data-testid={`import-adapter-${aid}`}
            onClick={() => {
              modalSeqRef.current += 1
              setImportingTarget({
                seq: modalSeqRef.current,
                adapter: ad,
                accountId: aid,
                accountLabel: acctDisplayLabel,
              })
            }}
            title={isZh ? '导入交易所网页端导出的历史 CSV / ZIP 账单' : 'Import historical CSV / ZIP exports'}
            className="otl-btn"
          >
            {isZh ? '导入账单' : 'Import'}
          </button>

          <button
            type="button"
            data-testid={`edit-adapter-${aid}`}
            onClick={() => openAccountForm(ad, { account: acct, createNew: false })}
            title={
              adIsWallet
                ? isZh
                  ? '修改备注或更新钱包地址'
                  : 'Update wallet address or label'
                : isZh
                  ? '修改或更新 API 密钥'
                  : 'Update API credentials'
            }
            className="otl-btn"
          >
            {adIsWallet ? (isZh ? '改地址' : 'Edit') : isZh ? '改密钥' : 'Edit'}
          </button>

          <button
            type="button"
            data-testid={`remove-adapter-${aid}`}
            onClick={() => {
              modalSeqRef.current += 1
              setDeletingTarget({
                seq: modalSeqRef.current,
                adapter: ad,
                accountId: aid,
                accountLabel: acctDisplayLabel,
                mode: 'choice',
                formRevision: acct.credential?.revision,
              })
            }}
            className="otl-btn text-[var(--fg-3)] hover:text-[var(--err)]"
            aria-label={t('set_remove')}
          >
            {t('set_remove')}
          </button>
        </>
      )
    }

    if (vStatus === 'archived') {
      return (
        <>
          {onRenameExchange && (
            <button
              type="button"
              data-testid={`rename-adapter-${aid}`}
              onClick={() => openRenameForm(ad, acct, acctDisplayLabel)}
              className="otl-btn"
            >
              {isZh ? '改名' : 'Rename'}
            </button>
          )}
          <button
            type="button"
            data-testid={`import-adapter-${aid}`}
            onClick={() => {
              modalSeqRef.current += 1
              setImportingTarget({
                seq: modalSeqRef.current,
                adapter: ad,
                accountId: aid,
                accountLabel: acctDisplayLabel,
              })
            }}
            className="otl-btn"
          >
            {isZh ? '导入账单' : 'Import'}
          </button>
          <button
            type="button"
            data-testid={`configure-adapter-${aid}`}
            onClick={() => openAccountForm(ad, { account: acct, createNew: false })}
            className="otl-btn"
          >
            {adIsWallet ? (isZh ? '重新绑定地址' : 'Rebind') : isZh ? '重新绑定 API' : 'Rebind API'}
          </button>
          <button
            type="button"
            data-testid={`purge-archived-${aid}`}
            title={isZh ? '彻底清空该账户封存的本地历史数据' : 'Permanently clear archived local data'}
            onClick={() => {
              modalSeqRef.current += 1
              setDeletingTarget({
                seq: modalSeqRef.current,
                adapter: ad,
                accountId: aid,
                accountLabel: acctDisplayLabel,
                mode: 'purge_archived',
                formRevision: 'absent',
              })
            }}
            className="otl-btn text-[var(--fg-3)] hover:text-[var(--err)]"
            aria-label={isZh ? '清空封存数据' : 'Purge archived data'}
          >
            {isZh ? '清空封存' : 'Purge'}
          </button>
        </>
      )
    }

    return null
  }

  const renderAdapterRow = ({
    ad,
    accounts,
    discoveredOnly,
  }: (typeof adapterRows)[number]) => {
    const adName = locale === 'en' ? ad.display_name : ad.display_name_zh || ad.display_name
    const passLabel =
      ad.auth_mode === 'wallet_address'
        ? isZh
          ? '公开 /info 零密钥只读'
          : 'Public /info Keyless Read-Only'
        : ad.venue_id === 'htx'
          ? isZh
            ? '只读签名查询 API'
            : 'Read-Only Signed API'
          : ad.requires_passphrase
            ? t('set_passphrase_req')
            : isZh
              ? '纯 GET 只读签名 API'
              : 'GET-Only Signed API'

    if (accounts.length === 0) {
      return (
        <div
          key={ad.venue_id}
          data-testid={`adapter-card-${ad.venue_id}`}
          className="py-3 space-y-2"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="flex items-center gap-2.5 flex-wrap">
                <VenueBadge strong venueId={ad.venue_id} name={adName} />
              </div>
              <div className="text-[12px] text-[var(--fg-3)] mt-0.5 truncate">
                {`${ad.api_base_url} · ${passLabel}`}
              </div>
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <button
                type="button"
                data-testid={`configure-adapter-${ad.venue_id}`}
                onClick={() => openAccountForm(ad, { createNew: false })}
                className="otl-btn"
              >
                {t('set_add_btn')}
              </button>
            </div>
          </div>
        </div>
      )
    }

    if (accounts.length === 1 && !discoveredOnly) {
      const acct = accounts[0]
      const customLbl = extractCustomLabel(ad, acct)
      const { vStatus, badges, credentials, alerts } = accountDetails(ad, acct, { customLbl, passLabel })
      const acctDisplayLabel = customLbl ? `${adName} · ${customLbl}` : adName

      return (
        <div
          key={ad.venue_id}
          data-testid={`adapter-card-${ad.venue_id}`}
          className="py-3.5 space-y-2"
        >
          <div className="flex flex-wrap items-center justify-between gap-2.5">
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <VenueBadge strong venueId={ad.venue_id} name={adName} />
                {customLbl && (
                  <span className="sensitive text-[13px] font-medium text-[var(--fg)]">
                    · {customLbl}
                  </span>
                )}
                {badges}
              </div>

              {credentials}
            </div>

            <div className="flex items-center gap-1.5 flex-wrap">
              {renderAccountActions(ad, acct, vStatus, acctDisplayLabel)}
              <button
                type="button"
                data-testid={`add-account-${ad.venue_id}`}
                onClick={() => openAccountForm(ad, { createNew: true })}
                title={
                  isZh
                    ? `添加同一交易所的子账户或另一独立账号`
                    : `Connect another ${ad.display_name} main or sub-account`
                }
                className="otl-btn inline-flex items-center gap-1"
              >
                <Plus size={12} />
                <span>{isZh ? '加账号' : 'Add Account'}</span>
              </button>
            </div>
          </div>

          {!demoMode && <ExchangeSubaccounts view={acct.subaccounts ?? acct.gate_subaccounts} platform={adName} accountLabel={acctDisplayLabel} />}
          {alerts}
        </div>
      )
    }

    // Present bound and master-discovered accounts in the same family list.
    return (
      <div
        key={ad.venue_id}
        data-testid={`adapter-card-${ad.venue_id}`}
        className="py-3.5 space-y-2.5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <VenueBadge strong venueId={ad.venue_id} name={adName} />
            <span className="text-[12px] text-[var(--fg-3)]">
              {isZh ? `已管理 ${accounts.length + discoveredOnly} 个账号` : `${accounts.length + discoveredOnly} accounts`}
            </span>
          </div>
          <button
            type="button"
            data-testid={`add-account-${ad.venue_id}`}
            onClick={() => openAccountForm(ad, { createNew: true })}
            className="otl-btn inline-flex items-center gap-1"
          >
            <Plus size={12} />
            <span>{isZh ? '添加账号' : 'Add Account'}</span>
          </button>
        </div>

        <AccountFamilyList adapter={ad} accounts={accounts} platform={adName} isZh={isZh} demoMode={demoMode}
          renderAccount={(acct, rawLbl, inferredRole) => {
            const { vStatus, badges, credentials, alerts } = accountDetails(ad, acct, { inferredRole })
            const fullDisplayLabel = rawLbl
              .toLowerCase()
              .startsWith(adName.toLowerCase())
              ? rawLbl
              : `${adName} · ${rawLbl}`

            return (
              <div
                key={acct.account_id}
                data-testid={`account-row-${acct.account_id}`}
                className="min-w-0 space-y-1.5 py-2"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="sensitive break-all text-[13px] font-medium text-[var(--fg)]">
                        {rawLbl}
                      </span>
                      {badges}
                    </div>
                    {credentials}
                  </div>

                  <div className="flex items-center gap-1.5 flex-wrap">
                    {renderAccountActions(ad, acct, vStatus, fullDisplayLabel)}
                  </div>
                </div>

                {!demoMode && <ExchangeSubaccounts view={acct.subaccounts ?? acct.gate_subaccounts} platform={adName} accountLabel={fullDisplayLabel} />}
                {alerts}
              </div>
            )
          }}
        />
      </div>
    )
  }

  const inactivePreviewNames = inactiveAdapterRows
    .slice(0, 4)
    .map(({ ad }) => (locale === 'en' ? ad.display_name : ad.display_name_zh || ad.display_name))
    .join(' / ')
  const otherAdaptersExpanded = activeAdapterRows.length === 0 || showOtherAdapters

  return (
    <div data-testid="settings-page" className="otl-stagger">
      <FloatingToastViewport
        statusMsg={statusMsg}
        errorMsg={errorMsg}
        onClearStatus={() => setStatusMsg('')}
        onClearError={() => setErrorMsg('')}
        renderError={renderMaskedErrorText}
      />

      {/* Plan B: Balanced Full-Height 7:5 Two-Column Settings Layout */}
      <div className="grid grid-cols-1 lg:grid-cols-12 lg:divide-x divide-[var(--border)]">
        {/* Left 7 Columns: Exchange Connections + Notifications & Proxy */}
        <div className="lg:col-span-7 px-5 lg:pl-5 lg:pr-8 divide-y divide-[var(--border)]">
          <section className="py-6">
            <div className="pb-4 border-b border-[var(--border)] flex flex-wrap items-baseline justify-between gap-2">
              <div>
                <h2 className="t-h2">{t('set_ex_title')}</h2>
                <p className="m-0 text-[12px] text-[var(--fg-3)] mt-0.5">{t('set_ex_sub')}</p>
              </div>
              {adapterRows.length > 0 && (
                <span className="text-[12px] text-[var(--fg-3)] shrink-0">
                  {isZh
                    ? `已连接 ${connectedAdapterCount} / 支持 ${adapterRows.length} 家`
                    : `${connectedAdapterCount} / ${adapterRows.length} connected`}
                </span>
              )}
            </div>

            {activeAdapterRows.length > 0 && (
              <div className="divide-y divide-[var(--border)]">
                {activeAdapterRows.map(renderAdapterRow)}
              </div>
            )}

            {inactiveAdapterRows.length > 0 && (
              <div className={activeAdapterRows.length > 0 ? 'pt-3.5 border-t border-[var(--border)]' : ''}>
                {activeAdapterRows.length > 0 && (
                  <button
                    type="button"
                    data-no-press="true"
                    data-testid="toggle-unconfigured-adapters-btn"
                    aria-expanded={otherAdaptersExpanded}
                    onClick={() => setShowOtherAdapters(v => !v)}
                    className="w-full py-2 px-3 rounded-md border border-[var(--border)] bg-[var(--surface-2)] hover:bg-[var(--surface-hover)] flex items-center justify-between gap-2 text-[12px] font-medium text-[var(--fg-2)] cursor-pointer text-left"
                  >
                    <span className="truncate">
                      {isZh
                        ? `其他支持接入的交易所（${inactiveAdapterRows.length} 家：${inactivePreviewNames}${inactiveAdapterRows.length > 4 ? ' …' : ''}）`
                        : `Other supported exchanges (${inactiveAdapterRows.length}: ${inactivePreviewNames}${inactiveAdapterRows.length > 4 ? ' …' : ''})`}
                    </span>
                    <span className="inline-flex items-center gap-1 shrink-0 text-[var(--fg-3)]">
                      <span>{otherAdaptersExpanded ? (isZh ? '收起' : 'Collapse') : (isZh ? '展开添加' : 'Expand')}</span>
                      <ChevronDown
                        size={13}
                        className={`transition-transform duration-150 ${otherAdaptersExpanded ? 'rotate-180' : ''}`}
                      />
                    </span>
                  </button>
                )}

                <div
                  data-testid="unconfigured-adapters-panel"
                  className={`otl-collapse-grid ${otherAdaptersExpanded ? 'is-open' : ''}`}
                >
                  <div className="otl-collapse-inner">
                    <div className={`divide-y divide-[var(--border)] ${activeAdapterRows.length > 0 ? 'pt-1' : ''}`}>
                      {inactiveAdapterRows.map(renderAdapterRow)}
                    </div>
                  </div>
                </div>
              </div>
            )}
          </section>

          <BarkNotifyCard
            settings={settings}
            onUpdateSettings={onUpdateSettings}
            flashOk={flashOk}
            setErrorMsg={setErrorMsg}
          />
        </div>

        {/* Right 5 Columns: Preferences + Version Updates + Security + AI */}
        <div className="lg:col-span-5 px-5 lg:pl-8 lg:pr-5 border-t lg:border-t-0 border-[var(--border)] divide-y divide-[var(--border)]">
          <PreferencesAndGoalSection
            settings={settings}
            demoMode={demoMode}
            onUpdateSettings={onUpdateSettings}
            onToggleDemo={onToggleDemo}
            onClearStatus={() => setStatusMsg('')}
            flashOk={flashOk}
            setErrorMsg={setErrorMsg}
          />

          <VersionUpgradeCard
            settings={settings}
            versionStatus={versionStatus}
            onCheckVersion={onCheckVersion}
            onUpdateSettings={onUpdateSettings}
            flashOk={flashOk}
            setErrorMsg={setErrorMsg}
          />

          {!demoMode && (
            <AccessPasswordCard
              authStatus={authStatus}
              onAuthChanged={onAuthChanged}
              onLockNow={onLockNow}
              flashOk={flashOk}
              setErrorMsg={setErrorMsg}
            />
          )}

          <AiConfigCard
            settings={settings}
            onUpdateSettings={onUpdateSettings}
            flashOk={flashOk}
            setErrorMsg={setErrorMsg}
          />
        </div>
      </div>

      <ExchangeConnectModal
        session={connectSession}
        adapters={adapters}
        busyVenue={busyVenue}
        firstLiveConnection={firstLiveConnection}
        onBusyVenueChange={setBusyVenue}
        onClose={() => setConnectSession(null)}
        onClearMessages={() => {
          setStatusMsg('')
          setErrorMsg('')
        }}
        flashOk={flashOk}
        setErrorMsg={setErrorMsg}
        onUpsertExchange={onUpsertExchange}
      />

      {onRenameExchange && (
        <ExchangeRenameModal
          target={renamingTarget}
          onClose={() => setRenamingTarget(null)}
          onRenameExchange={onRenameExchange}
          flashOk={flashOk}
          setErrorMsg={setErrorMsg}
        />
      )}

      <ExchangeDeleteModal
        deletingTarget={deletingTarget}
        onClose={() => setDeletingTarget(null)}
        onDeleteExchange={onDeleteExchange}
        onClearMessages={() => {
          setStatusMsg('')
          setErrorMsg('')
        }}
        flashOk={flashOk}
        setErrorMsg={setErrorMsg}
      />

      <ExchangeImportModal
        target={importingTarget}
        onClose={() => setImportingTarget(null)}
        onImportChanged={onImportChanged}
        flashOk={flashOk}
        setErrorMsg={setErrorMsg}
      />
    </div>
  )
}
