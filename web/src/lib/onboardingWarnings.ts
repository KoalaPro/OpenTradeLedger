import { useCallback, useEffect, useState } from 'react'

const ONBOARDING_WARNING_STORAGE_KEY = 'otl_onboarding_warning_v1'

type OnboardingFailedSubaccount = {
  address: string
  name: string
  error?: string
  error_zh?: string
}

export function readStoredOnboardingWarning(): OnboardingFailedSubaccount[] {
  try {
    const local = window.localStorage
    const legacy = window.sessionStorage?.getItem(ONBOARDING_WARNING_STORAGE_KEY)
    const stored = local?.getItem(ONBOARDING_WARNING_STORAGE_KEY)
    if (legacy && local) {
      if (!stored) local.setItem(ONBOARDING_WARNING_STORAGE_KEY, legacy)
      window.sessionStorage.removeItem(ONBOARDING_WARNING_STORAGE_KEY)
    }
    const raw = stored || legacy
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (item): item is OnboardingFailedSubaccount =>
        Boolean(
          item &&
            typeof item === 'object' &&
            typeof item.address === 'string' &&
            typeof item.name === 'string',
        ),
    )
  } catch {
    return []
  }
}

function writeStoredOnboardingWarning(items: OnboardingFailedSubaccount[]): void {
  try {
    const storage = window.localStorage ?? window.sessionStorage
    if (items.length > 0) {
      storage.setItem(ONBOARDING_WARNING_STORAGE_KEY, JSON.stringify(items))
    } else {
      storage.removeItem(ONBOARDING_WARNING_STORAGE_KEY)
      window.sessionStorage?.removeItem(ONBOARDING_WARNING_STORAGE_KEY)
    }
  } catch {
    /* Storage may be unavailable in restricted environments. */
  }
}

export function useOnboardingWarnings() {
  const [onboardingWarning, setOnboardingWarningState] = useState<OnboardingFailedSubaccount[]>(
    () => (typeof window !== 'undefined' ? readStoredOnboardingWarning() : []),
  )
  const updateOnboardingWarning = useCallback((next: OnboardingFailedSubaccount[]) => {
    setOnboardingWarningState(next)
    writeStoredOnboardingWarning(next)
  }, [])
  useEffect(() => {
    const syncWarning = (event: StorageEvent) => {
      if (event.key === ONBOARDING_WARNING_STORAGE_KEY || event.key === null) {
        setOnboardingWarningState(readStoredOnboardingWarning())
      }
    }
    window.addEventListener('storage', syncWarning)
    return () => window.removeEventListener('storage', syncWarning)
  }, [])
  return { onboardingWarning, updateOnboardingWarning }
}
