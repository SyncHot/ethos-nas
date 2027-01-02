// EthOS NAS — i18n runtime (en default/fallback, pl; more locales are data-only).
//
// `frontend/static/locales/index.json` is the single source of truth for the
// available locales. Catalog files are JSON maps { "key": "translation" }.
// Fallback order: requested locale → en → key. Missing keys are logged once
// through core/logger.js — never console.*.

import { logWarn } from './logger.js';
import { getToken } from './api.js';

const DEFAULT_LOCALE = 'en';
const STORAGE_KEY = 'ethos.i18n.locale';
const CATALOG_PREFIX = 'ethos.i18n.catalog.';

let _currentLocale = null;
let _catalog = null;
let _fallbackCatalog = null;
let _index = null;
const _warned = new Set();

function _normalizeLocale(value) {
    const raw = String(value || '').trim().replace(/_/g, '-');
    if (!raw) return '';
    const lower = raw.toLowerCase();
    if (lower === 'en' || lower.startsWith('en-')) return 'en';
    if (lower === 'pl' || lower.startsWith('pl-')) return 'pl';
    const base = lower.split('-')[0];
    return base || lower;
}

function _fallbackIndex() {
    return {
        default: DEFAULT_LOCALE,
        locales: [
            { code: 'en', label: 'English', dir: 'ltr' },
            { code: 'pl', label: 'Polski', dir: 'ltr' },
        ],
    };
}

async function _loadIndex() {
    if (_index) return _index;
    const cached = _readCache('index');
    try {
        const res = await fetch('/static/locales/index.json', { credentials: 'same-origin' });
        if (res.ok) {
            const data = await res.json();
            const locales = Array.isArray(data?.locales)
                ? data.locales.filter((l) => l && typeof l.code === 'string')
                : [];
            if (locales.length) {
                _index = {
                    default: _normalizeLocale(data.default) || DEFAULT_LOCALE,
                    locales: locales.map((l) => ({
                        code: _normalizeLocale(l.code),
                        label: typeof l.label === 'string' ? l.label : l.code,
                        dir: l.dir === 'rtl' ? 'rtl' : 'ltr',
                    })).filter((l) => l.code),
                };
                _writeCache('index', _index);
                return _index;
            }
        }
    } catch {
        // Offline/PWA install — cached index or built-in defaults below.
    }
    _index = cached && Array.isArray(cached.locales) && cached.locales.length
        ? cached
        : _fallbackIndex();
    if (!_index.default) _index.default = DEFAULT_LOCALE;
    return _index;
}

function _readCache(key) {
    try {
        const raw = localStorage.getItem(CATALOG_PREFIX + key);
        return raw ? JSON.parse(raw) : null;
    } catch {
        return null;
    }
}

function _writeCache(key, value) {
    try {
        localStorage.setItem(CATALOG_PREFIX + key, JSON.stringify(value));
    } catch {
        // Storage disabled/full — catalogs still work from the network.
    }
}

async function _loadCatalog(locale) {
    const code = _normalizeLocale(locale) || DEFAULT_LOCALE;
    const cached = _readCache(code);
    try {
        const res = await fetch(`/static/locales/${code}.json`, { credentials: 'same-origin' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (data && typeof data === 'object' && !Array.isArray(data)) {
            _writeCache(code, data);
            return data;
        }
        throw new Error('Invalid catalog');
    } catch {
        return cached && typeof cached === 'object' && !Array.isArray(cached) ? cached : {};
    }
}

function _availableCodes() {
    const locales = _index?.locales || _fallbackIndex().locales;
    return locales.map((l) => l.code);
}

function _resolveLocale(preferred) {
    const codes = _availableCodes();
    const candidate = _normalizeLocale(preferred);
    if (candidate && codes.includes(candidate)) return candidate;
    const fallback = _normalizeLocale(_index?.default) || DEFAULT_LOCALE;
    if (codes.includes(fallback)) return fallback;
    return codes[0] || DEFAULT_LOCALE;
}

function _detectBrowserLocale() {
    try {
        return _normalizeLocale(navigator.language || '');
    } catch {
        return '';
    }
}

function _applyDocumentLanguage() {
    if (typeof document === 'undefined' || !document.documentElement) return;
    const dir = (_index?.locales || []).find((l) => l.code === _currentLocale)?.dir || 'ltr';
    document.documentElement.lang = _currentLocale || DEFAULT_LOCALE;
    document.documentElement.dir = dir;
}

function _lookup(catalog, key) {
    if (!catalog || typeof catalog !== 'object') return undefined;
    const value = catalog[key];
    return typeof value === 'string' ? value : undefined;
}

function _interpolate(template, params) {
    if (!template || !params || typeof params !== 'object') return template || '';
    return String(template).replace(/\{(\w+)\}/g, (match, name) => (
        Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
    ));
}

function _translate(key, params, catalog) {
    const primary = catalog || _catalog;
    const chosen = _lookup(primary, key);
    if (chosen !== undefined) return _interpolate(chosen, params);
    const en = _lookup(_fallbackCatalog, key);
    if (en !== undefined) return _interpolate(en, params);
    if (key && !_warned.has(key)) {
        _warned.add(key);
        logWarn('i18n: missing translation key', `${getLocale()}:${key}`);
    }
    return key;
}

function _pluralCategory(locale, count) {
    try {
        return new Intl.PluralRules(locale || DEFAULT_LOCALE).select(Number(count) || 0);
    } catch {
        return Number(count) === 1 ? 'one' : 'other';
    }
}

function _pluralLookup(catalog, key, category) {
    const candidates = [`${key}.${category}`, `${key}.other`];
    for (const candidate of candidates) {
        const value = _lookup(catalog, candidate);
        if (value !== undefined) return value;
    }
    return undefined;
}

export async function initI18n() {
    await _loadIndex();
    let preferred = '';
    try {
        const stored = localStorage.getItem(STORAGE_KEY);
        if (stored) preferred = stored;
    } catch {
        // localStorage unavailable — fall through
    }
    try {
        const token = getToken();
        const headers = token ? { Authorization: `Bearer ${token}` } : {};
        const res = await fetch('/api/system/user-preferences', { credentials: 'same-origin', headers });
        if (res.ok) {
            const json = await res.json();
            if (json?.locale) preferred = json.locale;
        }
    } catch {
        // Offline or unauthenticated — keep local/browser preference.
    }
    if (!preferred) preferred = _detectBrowserLocale();
    _currentLocale = _resolveLocale(preferred);
    const [primary, fallback] = await Promise.all([
        _loadCatalog(_currentLocale),
        _currentLocale === DEFAULT_LOCALE ? Promise.resolve(null) : _loadCatalog(DEFAULT_LOCALE),
    ]);
    _catalog = primary;
    _fallbackCatalog = fallback || primary;
    _warned.clear();
    _applyDocumentLanguage();
    applyI18n(typeof document !== 'undefined' ? document : null);
    if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
        window.dispatchEvent(new CustomEvent('ethos:i18n-ready'));
    }
    return _currentLocale;
}

export async function setLocale(locale) {
    await _loadIndex();
    const resolved = _resolveLocale(locale);
    const changed = resolved !== _currentLocale;
    _currentLocale = resolved;
    try {
        localStorage.setItem(STORAGE_KEY, resolved);
    } catch {
        // Storage disabled — the server preference is authoritative.
    }
    let persisted = false;
    try {
        const token = getToken();
        const headers = { 'Content-Type': 'application/json' };
        if (token) headers.Authorization = `Bearer ${token}`;
        const res = await fetch('/api/system/user-preferences', {
            method: 'POST',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({ locale: resolved }),
        });
        persisted = Boolean(res.ok);
    } catch {
        persisted = false;
    }
    const [primary, fallback] = await Promise.all([
        _loadCatalog(resolved),
        resolved === DEFAULT_LOCALE ? Promise.resolve(null) : _loadCatalog(DEFAULT_LOCALE),
    ]);
    _catalog = primary;
    _fallbackCatalog = fallback || primary;
    _warned.clear();
    _applyDocumentLanguage();
    applyI18n(typeof document !== 'undefined' ? document : null);
    if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
        window.dispatchEvent(new CustomEvent('ethos:i18n-ready'));
    }
    return { locale: resolved, changed, persisted };
}

export function t(key, params = {}) {
    return _translate(key, params, _catalog);
}

export function tp(key, count, params = {}) {
    const value = Number(count) || 0;
    const category = _pluralCategory(_currentLocale || DEFAULT_LOCALE, value);
    const merged = { count: value, ...params };
    const primary = _pluralLookup(_catalog, key, category);
    if (primary !== undefined) return _interpolate(primary, merged);
    const fallbackLocale = _currentLocale === 'en' ? 'en' : DEFAULT_LOCALE;
    const fallback = _pluralLookup(_fallbackCatalog, key, _pluralCategory(fallbackLocale, value));
    if (fallback !== undefined) return _interpolate(fallback, merged);
    const base = _lookup(_catalog, key) ?? _lookup(_fallbackCatalog, key);
    if (base !== undefined) return _interpolate(base, merged);
    return _translate(key, merged, _catalog);
}

export function getLocale() {
    return _currentLocale || DEFAULT_LOCALE;
}

export function getAvailableLocales() {
    const locales = _index?.locales || _fallbackIndex().locales;
    return locales.map((l) => ({ ...l }));
}

export function isReady() {
    return Boolean(_catalog);
}

export function applyI18n(root = null) {
    if (typeof document === 'undefined') return;
    const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
    for (const el of scope.querySelectorAll('[data-i18n]')) {
        el.textContent = t(el.getAttribute('data-i18n'));
    }
    const attrs = [
        ['data-i18n-aria-label', 'aria-label'],
        ['data-i18n-placeholder', 'placeholder'],
        ['data-i18n-title', 'title'],
    ];
    for (const [attr, target] of attrs) {
        for (const el of scope.querySelectorAll(`[${attr}]`)) {
            el.setAttribute(target, t(el.getAttribute(attr)));
        }
    }
}

export function localizePackageField(pkg, field = 'name') {
    if (!pkg || typeof pkg !== 'object') return '';
    const locale = getLocale();
    const meta = pkg.i18n && typeof pkg.i18n === 'object' ? pkg.i18n.metadata : null;
    const localized = meta && typeof meta === 'object' ? meta[locale] : null;
    const value = localized && typeof localized === 'object' ? localized[field] : '';
    if (typeof value === 'string' && value.trim()) return value;
    return typeof pkg[field] === 'string' ? pkg[field] : '';
}

// Classic (non-module) bootstrap scripts (login wizard) read this bridge.
if (typeof window !== 'undefined') {
    window.__ethosI18n = { t, tp, getLocale, getAvailableLocales, isReady };
}
