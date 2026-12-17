import { AlertTriangle, X } from 'lucide-react'
import { AnimatedCollapse } from './AnimatedCollapse'
import type { useOnboardingWarnings } from '../lib/onboardingWarnings'
import type { Locale } from '../lib/types'

export function LedgerAlerts({
  showFullPageErrorState, showFullPageLoadingState, visibleError, canRetry, handleRetryDashboard, locale, onboardingWarning, updateOnboardingWarning,
}: ReturnType<typeof useOnboardingWarnings> & {
  showFullPageErrorState: boolean
  showFullPageLoadingState: boolean
  visibleError: string
  canRetry: boolean
  handleRetryDashboard: () => void
  locale: Locale
}) {
  return (
    <>
      <AnimatedCollapse open={Boolean(visibleError)} innerClassName="pt-4">
        <div
          data-testid="global-error-banner"
          className="otl-status-err px-4 py-2.5 rounded-lg text-[13px] font-medium flex flex-wrap items-center justify-between gap-2"
        >
          <span>{visibleError}</span>
          {canRetry && (
            <button
              type="button"
              data-testid="dashboard-retry-btn"
              onClick={handleRetryDashboard}
              className="otl-btn h-7 px-2.5 shrink-0"
            >
              {locale === 'en' ? 'Retry' : '重试'}
            </button>
          )}
        </div>
      </AnimatedCollapse>

      {onboardingWarning.length > 0 && (
        <div
          role="alert"
          data-testid="onboarding-subaccount-warning-banner"
          className="otl-status-warn mt-4 px-4 py-3 rounded-lg text-[12.5px] flex items-start justify-between gap-3"
        >
          <div className="flex items-start gap-2 min-w-0">
            <AlertTriangle size={15} className="shrink-0 mt-0.5" />
            <div className="space-y-1">
              <div className="font-semibold">
                {locale === 'en'
                  ? `Main wallet connected, but ${onboardingWarning.length} sub-account(s) failed to import:`
                  : `主钱包已接入，但以下 ${onboardingWarning.length} 个子钱包未能导入：`}
              </div>
              <ul className="m-0 pl-4 list-disc space-y-0.5">
                {onboardingWarning.map(f => {
                  const shortAddr =
                    f.address.length > 12
                      ? `${f.address.slice(0, 6)}...${f.address.slice(-4)}`
                      : f.address
                  const reason =
                    locale === 'en'
                      ? f.error || f.error_zh || 'Sync failed'
                      : f.error_zh || f.error || '同步失败'
                  return (
                    <li key={f.address}>
                      <strong>{f.name}</strong> (<span className="sensitive">{shortAddr}</span>)：{reason}
                    </li>
                  )
                })}
              </ul>
            </div>
          </div>
          <button
            type="button"
            data-testid="dismiss-onboarding-warning-btn"
            aria-label={locale === 'en' ? 'Dismiss' : '关闭提示'}
            onClick={() => updateOnboardingWarning([])}
            className="otl-btn-ghost h-6 w-6 px-0 justify-center shrink-0"
          >
            <X size={14} />
          </button>
        </div>
      )}

      {showFullPageErrorState && (
        <div
          role="alert"
          data-testid="dashboard-load-error-state"
          className="py-16 text-center space-y-3"
        >
          <p className="m-0 text-[13px] text-[var(--fg-2)]">
            {locale === 'en'
              ? 'Could not load ledger dashboard right now.'
              : '当前暂时无法加载账本数据。'}
          </p>
          <button
            type="button"
            data-testid="dashboard-retry-btn"
            onClick={handleRetryDashboard}
            className="otl-btn otl-btn-primary"
          >
            {locale === 'en' ? 'Retry' : '重试'}
          </button>
        </div>
      )}

      {showFullPageLoadingState && (
        <div role="status" className="py-20 text-center text-[13px] text-[var(--fg-3)]">
          {locale === 'en' ? 'Loading…' : '加载中…'}
        </div>
      )}
    </>
  )
}
