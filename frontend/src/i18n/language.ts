export const supportedLanguages = [
  'en', 'zh', 'zh-TW', 'ja', 'ko', 'es', 'pt', 'ru', 'fr', 'id', 'tr', 'vi', 'de',
  'it', 'pl', 'th', 'nl', 'uk', 'hi', 'ar', 'fa',
] as const
export type Language = typeof supportedLanguages[number]
export type LanguagePreference = Language | 'system'
export const LANGUAGE_STORAGE_KEY = 'autoclip.language'

export function resolveLanguage(preference: string | null, browserLanguages: readonly string[] = []): Language {
  if (supportedLanguages.includes(preference as Language)) return preference as Language
  for (const tag of browserLanguages) {
    const normalized = tag.toLowerCase().replace(/_/g, '-')
    if (normalized === 'zh-tw' || normalized === 'zh-hk' || normalized === 'zh-mo' || normalized.startsWith('zh-hant')) {
      return 'zh-TW'
    }
    const base = normalized.split('-')[0]
    if (base === 'in') return 'id'
    if (supportedLanguages.includes(base as Language)) return base as Language
  }
  return 'en'
}

export function readPreference(): LanguagePreference {
  try {
    const value = localStorage.getItem(LANGUAGE_STORAGE_KEY)
    if (value === 'system') return 'system'
    if (supportedLanguages.includes(value as Language)) return value as Language
    // No explicit choice yet: users who already have autoclip.* data in
    // storage keep the pre-upgrade browser-detection behavior ('system');
    // a fresh install (no non-volatile autoclip.* keys) defaults to
    // English. Volatile app-written prefixes (updater/analytics/flags/
    // sentry/crashReports/publish) are written on first launch and must not count
    // as evidence, and neither does the language key itself: an unknown
    // or corrupt stored value is treated like no stored key, so evidence
    // from other keys decides.
    const volatilePrefixes = ['autoclip.updater.', 'autoclip.analytics.', 'autoclip.flags.', 'autoclip.sentry.', 'autoclip.crashReports.', 'autoclip.publish.']
    let hasExistingData = false
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i)
      if (key?.startsWith('autoclip.') && key !== LANGUAGE_STORAGE_KEY && !volatilePrefixes.some((prefix) => key.startsWith(prefix))) { hasExistingData = true; break }
    }
    return hasExistingData ? 'system' : 'en'
  } catch { /* Storage may be unavailable. */ }
  return 'en'
}
