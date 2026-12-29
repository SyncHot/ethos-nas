// EthOS NAS — minimal i18n framework.
// Supports per-user language preference persisted in user settings.
// Locale files are JSON maps { "key": "translation" }.
// Fallback order: requested locale → en → key.

const DEFAULT_LOCALE = 'en';
const STORAGE_KEY = 'ethos.i18n.locale';

let _currentLocale = null;
let _catalog = null;
let _loaded = false;

async function _loadCatalog(locale) {
    try {
        const res = await fetch(`/static/locales/${locale}.json`, { credentials: 'same-origin' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        return data;
    } catch {
        // Fallback to empty catalog
        return {};
    }
}

export async function initI18n() {
    // Load user preference from settings store via API
    try {
        const res = await fetch('/api/system/user-preferences', { credentials: 'same-origin' });
        if (res.ok) {
            const json = await res.json();
            const pref = json?.locale || localStorage.getItem(STORAGE_KEY) || DEFAULT_LOCALE;
            _currentLocale = pref;
        } else {
            _currentLocale = localStorage.getItem(STORAGE_KEY) || DEFAULT_LOCALE;
        }
    } catch {
        _currentLocale = localStorage.getItem(STORAGE_KEY) || DEFAULT_LOCALE;
    }
    _catalog = await _loadCatalog(_currentLocale);
    _loaded = true;
}

export async function setLocale(locale) {
    _currentLocale = locale;
    localStorage.setItem(STORAGE_KEY, locale);
    // Persist to user preferences
    try {
        await fetch('/api/system/user-preferences', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ locale }),
        });
    } catch { /* ignore */ }
    _catalog = await _loadCatalog(locale);
}

export function t(key, params = {}) {
    if (!_loaded) return key;
    const msg = _catalog?.[key] ?? _catalog?.[key];
    if (!msg) return key;
    return Object.keys(params).reduce((str, k) => str.replace(`{${k}}`, params[k]), msg);
}

export function getLocale() {
    return _currentLocale || DEFAULT_LOCALE;
}

export function isReady() {
    return _loaded;
}