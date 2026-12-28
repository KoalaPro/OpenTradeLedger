import { api } from './api'
import { readStoredOnboardingWarning, type useOnboardingWarnings } from './onboardingWarnings'
import type { useLedgerSession } from './ledgerSession'
import type { Locale } from './types'
import type { SettingsPage } from '../pages/SettingsPage'

import type { ComponentProps } from 'react'

type ExchangeActions = Pick<ComponentProps<typeof SettingsPage>,
  'onUpsertExchange' | 'onRenameExchange' | 'onDeleteExchange' | 'onImportChanged' | 'onTestExchange' | 'onToggleDemo'
>

export function exchangeActions({
  locale, session, loadAll, updateOnboardingWarning, handlePossibleAuthError, setError,
}: {
  locale: Locale
  session: ReturnType<typeof useLedgerSession>
  loadAll: () => Promise<boolean>
  updateOnboardingWarning: ReturnType<typeof useOnboardingWarnings>['updateOnboardingWarning']
  handlePossibleAuthError: (err: unknown) => boolean
  setError: (message: string) => void
}): ExchangeActions {
  return {
    onUpsertExchange: async (body, onStep) => {
      onStep?.('verifying')
      const verRes = await api.verifyExchange(body)
      onStep?.('syncing')
      const resolvedAccountId = verRes.account_id || body.account_id || body.venue_id
      const syncBody = verRes.account_id
        ? {
            ...body,
            account_id: verRes.account_id,
            create_new: false,
            expected_revision: body.create_new ? 'absent' : body.expected_revision,
          }
        : body
      const syncRes = await api.triggerSync(resolvedAccountId, syncBody)
      const finalAccountId = syncRes.account_id || resolvedAccountId
      const venueRes = syncRes.venues?.[finalAccountId] ?? syncRes.venues?.[body.venue_id]
      if (syncRes.ok === false || syncRes.committed === false || venueRes?.ok === false) {
        const isZh = locale === 'zh-CN'
        throw new Error(
          (isZh ? venueRes?.error_zh : venueRes?.error) ||
            venueRes?.error ||
            (isZh ? '交易所同步失败' : 'Exchange sync failed'),
        )
      }
      if (body.include_subaccounts?.length) {
        const attempted = new Set(body.include_subaccounts.map(sub => sub.address.toLowerCase()))
        const remaining = readStoredOnboardingWarning().filter(sub => !attempted.has(sub.address.toLowerCase()))
        updateOnboardingWarning([...remaining, ...(syncRes.failed_subaccounts ?? [])])
      } else if (syncRes.failed_subaccounts?.length) {
        updateOnboardingWarning(syncRes.failed_subaccounts)
      }
      if (syncRes.auth_status) {
        session.changed(syncRes.auth_status)
        if (syncRes.auth_status.require_setup || syncRes.auth_status.authenticated === false) {
          return { failedSubaccounts: syncRes.failed_subaccounts }
        }
      }
      if (syncRes.committed === undefined) await api.upsertExchange(syncBody)
      await loadAll()
      onStep?.('done')
      if (syncRes.failed_subaccounts && syncRes.failed_subaccounts.length > 0) {
        return { failedSubaccounts: syncRes.failed_subaccounts }
      }
    },
    onRenameExchange: async (vid, label, expectedRevision) => {
      await api.renameExchange(vid, label, expectedRevision)
      await loadAll()
    },
    onDeleteExchange: async (vid, keepData = false, expectedRevision) => {
      await api.deleteExchange(vid, keepData, expectedRevision)
      await loadAll()
    },
    onImportChanged: async () => {
      await loadAll()
    },
    onTestExchange: async (vid, isRetry = false) => {
      try {
        await api.testExchange(vid)
        if (isRetry) {
          const syncRes = await api.triggerSync(vid)
          const venueRes = syncRes.venues?.[vid]
          const isZh = locale === 'zh-CN'
          if (!venueRes) {
            throw new Error(isZh ? '没有可同步的账户' : 'No accounts to sync')
          }
          if (!venueRes.ok) {
            throw new Error(
              (isZh ? venueRes.error_zh : venueRes.error) ||
                venueRes.error ||
                'Exchange sync failed',
            )
          }
        }
      } finally {
        await loadAll()
      }
    },
    onToggleDemo: async enabled => {
      session.beginChange()
      try {
        await api.setDemoMode(enabled)
        if (enabled) {
          updateOnboardingWarning([])
        }
        session.notifyOtherTabs()
      } catch (e) {
        if (!handlePossibleAuthError(e)) setError(e instanceof Error ? e.message : 'Failed to switch ledger')
      } finally {
        await session.recheckAfterChange()
      }
    },
  }
}
