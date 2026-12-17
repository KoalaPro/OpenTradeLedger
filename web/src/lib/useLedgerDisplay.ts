import { useEffect, useLayoutEffect, useState } from 'react'
import type { UserSettings } from './types'
import { attachVelvetRippleListener } from './velvetRipple'

export const DEFAULT_SETTINGS: UserSettings = {
  locale: 'zh-CN',
  theme: 'obsidian',
  polarity: 'cn',
  display_currency: 'USDT',
  privacy_mode: false,
  update_check_enabled: true,
  goal_enabled: false,
  goal_target_usd: null,
  goal_label: '',
  ai_base_url: '',
  ai_api_key: '',
  ai_model: '',
  outbound_proxy_url: '',
  copy_watcher_targets: [],
  modules: { copy_watcher: true, copy_trading: true, stocks: true },
  notifications: {
    bark_server_url: 'https://api.day.app',
    bark_push_key: '',
  },
}

export function useLedgerDisplay() {
  const [settings, setSettings] = useState<UserSettings>(() => {
    try {
      const savedLocale = window.localStorage.getItem('otl.locale')
      const savedTheme = window.localStorage.getItem('otl.theme')
      const savedPolarity = window.localStorage.getItem('otl.polarity')
      return {
        ...DEFAULT_SETTINGS,
        ...(savedLocale === 'en' || savedLocale === 'zh-CN' ? { locale: savedLocale } : {}),
        ...(savedTheme === 'obsidian' || savedTheme === 'ocean' || savedTheme === 'light'
          ? { theme: savedTheme }
          : {}),
        ...(savedPolarity === 'cn' || savedPolarity === 'global' ? { polarity: savedPolarity } : {}),
      }
    } catch { /* Device storage can be unavailable in private browsing. */ }
    return DEFAULT_SETTINGS
  })
  const [privacyMode, setPrivacyMode] = useState(true)

  useLayoutEffect(() => {
    document.documentElement.lang = settings.locale
    document.documentElement.dataset.theme = settings.theme
    document.documentElement.dataset.polarity = settings.polarity
    document.documentElement.dataset.privacy = privacyMode ? 'on' : 'off'
    document.documentElement.classList.toggle('privacy-active', privacyMode)
    document.title = settings.locale === 'en' ? 'OpenTradeLedger' : '交易账本 · OpenTradeLedger'
  }, [settings.theme, settings.polarity, settings.locale, privacyMode])

  useEffect(() => {
    try {
      window.localStorage.setItem('otl.locale', settings.locale)
      window.localStorage.setItem('otl.theme', settings.theme)
      window.localStorage.setItem('otl.polarity', settings.polarity)
    } catch { /* Preferences remain available for the current page. */ }
  }, [settings.locale, settings.theme, settings.polarity])

  useEffect(() => {
    return attachVelvetRippleListener()
  }, [])

  return { settings, setSettings, privacyMode, setPrivacyMode }
}
