import { useCallback, useEffect, useState } from 'react'
import type { DashboardData, ExtensionSubTab, NavPage, UserSettings } from './types'

const VALID_PAGES: NavPage[] = ['overview', 'trades', 'analytics', 'fees', 'extensions', 'settings']

function enabledExtensionTabs(modules: UserSettings['modules']): ExtensionSubTab[] {
  const tabs: ExtensionSubTab[] = []
  if (modules.copy_watcher !== false) tabs.push('watcher')
  if (modules.copy_trading) tabs.push('copy')
  if (modules.stocks) tabs.push('stock')
  return tabs
}

function parseHashRoute(
  hash: string,
  enabledTabs: ExtensionSubTab[],
): { page: NavPage; extTab?: ExtensionSubTab; redirectToOverview?: boolean } {
  const cleaned = hash.replace(/^#\/?/, '').trim()
  if (!cleaned) return { page: 'overview' }
  const [seg0, ...rest] = cleaned.replace(/\/+$/, '').split('/')
  const matched = VALID_PAGES.find(p => p === seg0)
  if (!matched) return { page: 'overview' }
  if (matched === 'extensions') {
    const requestedTab = rest.join('/')
    const extTab = requestedTab ? enabledTabs.find(tab => tab === requestedTab) : enabledTabs[0]
    return extTab ? { page: matched, extTab } : { page: 'overview', redirectToOverview: true }
  }
  return { page: matched }
}

function buildHashRoute(page: NavPage, extTab?: ExtensionSubTab): string {
  if (page === 'extensions' && extTab) {
    return `#/extensions/${extTab}`
  }
  return `#/${page}`
}

export function useLedgerNavigation(modules: UserSettings['modules'], data: DashboardData | null) {
  const [hash, setHash] = useState(() => typeof window !== 'undefined' ? window.location.hash : '')
  const enabledTabs = enabledExtensionTabs(modules)
  const { page, extTab, redirectToOverview } = parseHashRoute(hash, enabledTabs)

  useEffect(() => {
    const onHashChange = () => setHash(window.location.hash)
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
  }, [])

  const navigateTo = useCallback(
    (nextPage: NavPage, nextExtTab?: ExtensionSubTab) => {
      const targetHash = buildHashRoute(nextPage, nextExtTab)
      setHash(targetHash)
      if (typeof window !== 'undefined') {
        if (window.location.hash !== targetHash) {
          window.location.hash = targetHash
        }
        if (window.scrollY) window.scrollTo(0, 0)
      }
    },
    [],
  )

  useEffect(() => {
    if (!data || !redirectToOverview || window.location.hash !== hash) return
    window.history.replaceState(window.history.state, '', '#/overview')
    setHash('#/overview')
  }, [data, hash, redirectToOverview])

  return { page, extTab, enabledTabs, navigateTo }
}
