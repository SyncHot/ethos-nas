// EthOS NAS — native package i18n runtime (manifest i18n.catalogs).
//
// Catalogs are plain JSON `key -> string` files declared in the package
// manifest and served by the authenticated asset endpoint. A missing or
// malformed catalog only logs a warning and falls back to the package default
// locale (then the key itself) so a stale package never breaks its window.

import { getLocale, getAvailableLocales } from './i18n.js';
import { logWarn } from './logger.js';

const PLACEHOLDER_RE = /\{([A-Za-z_][A-Za-z0-9_]*)\}/g;
const _warnedMissing = new Set();

function _warnOnce(key, detail) {
    if (_warnedMissing.has(key)) return;
    _warnedMissing.add(key);
    logWarn('package-i18n: missing translation', detail);
}

function _interpolate(template, params) {
    if (!params || typeof params !== 'object') return template;
    return String(template).replace(PLACEHOLDER_RE, (match, name) =>
        Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
    );
}

function _pluralCategory(locale, count) {
    try {
        return new Intl.PluralRules(locale || 'en').select(Number(count) || 0);
    } catch {
        return Number(count) === 1 ? 'one' : 'other';
    }
}

function _lookup(catalog, key) {
    if (!catalog || !Object.prototype.hasOwnProperty.call(catalog, key)) return undefined;
    const value = catalog[key];
    return typeof value === 'string' ? value : undefined;
}

function _pluralLookup(catalog, baseKey, category) {
    const direct = _lookup(catalog, `${baseKey}.${category}`);
    if (direct !== undefined) return direct;
    return _lookup(catalog, `${baseKey}.other`);
}

export function createPackageI18n({
    pkgId = 'package',
    catalogs = {},
    locale = 'en',
    defaultLocale = 'en',
    apiFetch: _apiFetch = null,
} = {}) {
    const activeLocale = String(locale || 'en');
    const fallbackLocale = String(defaultLocale || 'en');
    const primary = catalogs[activeLocale] || catalogs[fallbackLocale] || catalogs.en || null;
    const fallback = catalogs[fallbackLocale] || catalogs.en || primary;
    const locales = getAvailableLocales();

    function t(key, params = {}) {
        const value = _lookup(primary, key) ?? _lookup(fallback, key);
        if (value === undefined) {
            _warnOnce(`t:${pkgId}:${activeLocale}:${key}`, `${pkgId}:${key} (${activeLocale})`);
            return String(key);
        }
        return _interpolate(value, params);
    }

    function tp(key, count, params = {}) {
        const value = Number(count) || 0;
        const merged = { count: value, ...params };
        const category = _pluralCategory(activeLocale, value);
        let found = _pluralLookup(primary, key, category);
        if (found === undefined) {
            const fallbackCategory = _pluralCategory(fallbackLocale, value);
            found = _pluralLookup(fallback, key, fallbackCategory);
        }
        if (found === undefined) {
            found = _lookup(primary, key) ?? _lookup(fallback, key);
        }
        if (found === undefined) {
            _warnOnce(`tp:${pkgId}:${activeLocale}:${key}`, `${pkgId}:${key} (${activeLocale})`);
            return String(key);
        }
        return _interpolate(found, merged);
    }

    return { t, tp, locale: activeLocale, locales, catalogs };
}

export async function loadPackageI18n(pkg, apiFetch) {
    const id = String(pkg?.id || 'package');
    const meta = pkg && typeof pkg.i18n === 'object' && pkg.i18n !== null ? pkg.i18n : {};
    const declared = meta.catalogs && typeof meta.catalogs === 'object' ? meta.catalogs : {};
    const locale = getLocale();
    const defaultLocale = String(meta.default || 'en');
    const wanted = [locale, defaultLocale].filter((code, idx, arr) => arr.indexOf(code) === idx && declared[code]);
    const catalogs = {};
    for (const code of wanted) {
        const rel = String(declared[code] || '').replace(/^\/+/, '');
        if (!rel) continue;
        try {
            const res = await apiFetch(`/api/packages/${encodeURIComponent(id)}/ui/${rel}`);
            if (!res.ok) {
                logWarn('package-i18n: catalog unavailable', `${id}:${code} HTTP ${res.status}`);
                continue;
            }
            const doc = await res.json();
            if (doc && typeof doc === 'object' && !Array.isArray(doc)) {
                catalogs[code] = doc;
            } else {
                logWarn('package-i18n: catalog is not an object', `${id}:${code}`);
            }
        } catch (error) {
            logWarn('package-i18n: catalog fetch failed', `${id}:${code} ${error?.message || error}`);
        }
    }
    return createPackageI18n({ pkgId: id, catalogs, locale, defaultLocale, apiFetch });
}
