import '../styles/extensions.css'
import { CopyLedger, StockLedger } from '../components/ExtensionLedgers'
import { memo, useEffect, useState } from 'react'
import { PublicCopyWatcherPanel } from '../components/PublicCopyWatcherPanel'
import { UnderlineTabs } from '../components/UnderlineTabs'
import { useI18n } from '../i18n'
import type { DashboardData, ExtensionSubTab } from '../lib/types'

export const ExtensionsPage = memo(function ExtensionsPage({
  data,
  enableWatcher = true,
  enableCopy,
  enableStocks,
  requestedTab,
  onTabChange,
  onGoSettings,
}: {
  data: DashboardData
  enableWatcher?: boolean
  enableCopy: boolean
  enableStocks: boolean
  requestedTab?: ExtensionSubTab
  onTabChange?: (tab: ExtensionSubTab) => void
  onInspectSymbol?: (venueId: string, symbol: string, venueName?: string) => void
  onGoSettings?: () => void
}) {
  const { t } = useI18n()

  const pickFallbackTab = (): ExtensionSubTab => {
    if (enableWatcher) return 'watcher'
    if (enableCopy) return 'copy'
    return 'stock'
  }

  const resolveInitialTab = (req?: ExtensionSubTab): ExtensionSubTab => {
    if (req === 'watcher' && enableWatcher) return 'watcher'
    if (req === 'copy' && enableCopy) return 'copy'
    if (req === 'stock' && enableStocks) return 'stock'
    return pickFallbackTab()
  }

  const [subTab, setSubTab] = useState<ExtensionSubTab>(() => resolveInitialTab(requestedTab))

  useEffect(() => {
    if (requestedTab) {
      setSubTab(resolveInitialTab(requestedTab))
    }
  }, [requestedTab, enableWatcher, enableCopy, enableStocks])

  const activeTab: ExtensionSubTab =
    (subTab === 'watcher' && enableWatcher) ||
    (subTab === 'copy' && enableCopy) ||
    (subTab === 'stock' && enableStocks)
      ? subTab
      : pickFallbackTab()

  const handleSelectTab = (next: ExtensionSubTab) => {
    setSubTab(next)
    onTabChange?.(next)
  }

  return (
    <div data-testid="extensions-page" className="otl-stagger">
      <div className="pt-1 px-5 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3">
        <UnderlineTabs
          value={activeTab}
          onChange={handleSelectTab}
          options={[
            ...(enableWatcher ? [{ value: 'watcher' as const, label: t('ext_watcher_tab'), testId: 'ext-tab-watcher' }] : []),
            ...(enableCopy ? [{ value: 'copy' as const, label: t('ext_copy_tab'), testId: 'ext-tab-copy' }] : []),
            ...(enableStocks ? [{ value: 'stock' as const, label: t('ext_stock_tab'), testId: 'ext-tab-stock' }] : []),
          ]}
        />
        <span className="text-[12px] text-[var(--fg-3)] py-2">{t('ext_toggle_hint')}</span>
      </div>

      {activeTab === 'watcher' && enableWatcher && (
        <PublicCopyWatcherPanel onGoConfigureBark={onGoSettings} />
      )}

      {activeTab === 'copy' && enableCopy && <CopyLedger cp={data.extensions.copy_trading} />}
      {activeTab === 'stock' && enableStocks && <StockLedger st={data.extensions.stocks} />}
    </div>
  )
})
