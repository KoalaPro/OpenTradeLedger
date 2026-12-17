import { createContext, useContext, useMemo, type ReactNode } from 'react'
import type { Locale } from '../lib/types'
import { zhCN, type MessageKey } from './zh-CN'
import { en } from './en'

const dictionaries = {
  'zh-CN': zhCN,
  en,
} as const

interface I18nContextValue {
  locale: Locale
  t: (key: MessageKey) => string
}

const I18nContext = createContext<I18nContextValue>({
  locale: 'zh-CN',
  t: key => zhCN[key],
})

export function I18nProvider({ locale, children }: { locale: Locale; children: ReactNode }) {
  const value = useMemo(() => {
    const dict = dictionaries[locale] ?? zhCN
    return { locale, t: (key: MessageKey) => dict[key] ?? zhCN[key] }
  }, [locale])
  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>
}

export function useI18n() {
  return useContext(I18nContext)
}
