// EthOS Music PWA — Settings, diagnostics and the about sheet.
// Split 1:1 out of music.js; behaviour is unchanged.

import { getCurrentClaims } from '../core/api.js';
import { engine } from './player.js';
import { json, fmtBytes } from './api.js';
import * as offline from './offline.js';
import { $, els, esc, openSheet, sheetButton, toast } from './dom.js';
import { go } from './nav.js';
import { EQ_PRESETS } from './player-ui.js';
import { store, ui } from './state.js';
import { DL_ACTIVE, hydrateVerifyLine, storageText, verifyText } from './view-downloads.js';

export function renderSettings() {
    const runnable = offline.downloadsSnapshot().filter((row) => DL_ACTIVE.has(row.status)).length;
    const paused = offline.isPaused();
    const stats = offline.stats();
    const eq = engine.eqState();
    const eqPreset = ui.eqPreset || 'flat';
    const capMb = Math.round(offline.maxBytes() / (1024 * 1024));
    els.content.innerHTML = `
        <h1 class="mu-h1">Ustawienia</h1>
        <div class="mu-settings-card">
            <h3>Muzyka offline</h3>
            <p>Każdy utwór z playlisty jest pobierany na to urządzenie i znika, gdy usuniesz go ze wszystkich playlist.</p>
            <div class="mu-toggle-row">
                <span>Pobieraj playlisty automatycznie</span>
                <input type="checkbox" id="mu-auto-offline" ${offline.isAutoDownload() ? 'checked' : ''} aria-label="Pobieraj playlisty automatycznie">
            </div>
            <div class="mu-toggle-row">
                <span>Równoległe pobierania</span>
                <select id="mu-parallel" class="mu-select" aria-label="Ile utworów pobierać równolegle">
                    ${[1, 2, 4, 6].map((n) => `<option value="${n}" ${offline.downloadParallelism() === n ? 'selected' : ''}>${n}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Tylko Wi-Fi (pauza na LTE)</span>
                <input type="checkbox" id="mu-wifi-only" ${offline.isWifiOnly() ? 'checked' : ''} aria-label="Pobieraj tylko przez Wi-Fi">
            </div>
            <div class="mu-toggle-row">
                <span>Ile utworów z playlisty pobierać</span>
                <select id="mu-prefetch" class="mu-select" aria-label="Ile utworów z playlisty pobierać">
                    ${[0, 10, 25, 50, 100].map((n) => `<option value="${n}" ${offline.prefetchPerPlaylist() === n ? 'selected' : ''}>${n === 0 ? 'wszystkie' : `pierwsze ${n}`}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Limit miejsca na muzykę (MB, 0 = brak)</span>
                <input type="number" id="mu-cap" class="mu-select" min="0" step="250" value="${capMb}" aria-label="Limit miejsca na muzykę w megabajtach">
            </div>
            <div class="mu-meter" data-storage-meter><i></i></div>
            <p data-storage-text>${esc(storageText())}</p>
            <div class="mu-durability" data-durability>
                <p><strong>Trwałe na urządzeniu:</strong> ${esc(stats.persisted ? 'tak' : 'jeszcze nie — zainstaluj aplikację i korzystaj z niej regularnie')}</p>
                <p><strong>Magazyn:</strong> ${esc(stats.store === 'opfs' ? 'pliki OPFS' : 'IndexedDB (fallback)')} · ${stats.count} plików${stats.orphaned ? ` · ${stats.orphaned} poza playlistami` : ''}</p>
                <p data-verify-line>${esc(verifyText())}</p>
                <div class="mu-row-actions">
                    <button type="button" class="mu-btn small" data-act="verify-downloads">Sprawdź pobrane</button>
                    <button type="button" class="mu-btn small" data-act="open-maintenance">Konserwacja${stats.orphaned ? ` (${stats.orphaned})` : ''}</button>
                </div>
            </div>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="${paused ? 'resume-downloads' : 'pause-downloads'}" ${runnable || paused ? '' : 'disabled'}>${paused ? 'Wznów pobieranie' : 'Wstrzymaj pobieranie'}</button>
                <button type="button" class="mu-btn small" data-act="open-downloads">Pobrane</button>
                <button type="button" class="mu-btn small danger" data-act="clear-downloads">Wyczyść pobrane</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Korektor</h3>
            <p>Pięć pasm + normalizacja głośności (WebAudio). ${eq.supported ? '' : 'Ta przeglądarka nie ma WebAudio — korektor jest niedostępny.'}</p>
            <div class="mu-toggle-row">
                <span>Włączony</span>
                <input type="checkbox" id="mu-eq-on" ${eq.on ? 'checked' : ''} aria-label="Korektor włączony">
            </div>
            <div class="mu-toggle-row">
                <span>Preset</span>
                <select id="mu-eq-preset" class="mu-select" aria-label="Preset korektora">
                    ${Object.entries(EQ_PRESETS).map(([id, preset]) => `<option value="${id}" ${eqPreset === id ? 'selected' : ''}>${esc(preset.label)}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Normalizacja</span>
                <input type="checkbox" id="mu-eq-norm" ${eq.normalize ? 'checked' : ''} aria-label="Normalizacja głośności">
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Wygląd</h3>
            <p>Motyw jasny, ciemny albo automatyczny (z systemu) — wspólny z resztą EthOS na tym urządzeniu.</p>
            <button type="button" class="mu-btn small" data-act="toggle-theme">Zmień motyw</button>
        </div>
        <div class="mu-settings-card">
            <h3>Konto</h3>
            <p>Zalogowany jako <strong>${esc(getCurrentClaims()?.username || '')}</strong>. Wylogowanie usuwa token z tego urządzenia; pobrane pliki zostają.</p>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="install-app" ${ui.installPrompt ? '' : 'hidden'}>Zainstaluj aplikację</button>
                <button type="button" class="mu-btn small danger" data-act="logout">Wyloguj</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>O aplikacji</h3>
            <p>EthOS Music PWA — telefon korzysta z tego samego konta i biblioteki co aplikacja na komputerze. Odtwarzanie w tle działa przez Media Session; przy braku sieci grają pobrane playlisty i odcinki.</p>
        </div>
    `;
    const toggle = $('mu-auto-offline');
    if (toggle) {
        toggle.addEventListener('change', () => {
            offline.setAutoDownload(toggle.checked);
            if (toggle.checked) {
                offline.syncPlaylists(store.playlists);
                toast('Playlisty będą pobierane na to urządzenie');
            }
        });
    }
    const parallel = $('mu-parallel');
    if (parallel) {
        parallel.addEventListener('change', () => {
            const value = offline.setDownloadParallelism(Number(parallel.value));
            toast(value === 1 ? 'Pobieranie po kolei' : `Pobieranie po ${value} równolegle`);
        });
    }
    const wifi = $('mu-wifi-only');
    if (wifi) {
        wifi.addEventListener('change', () => {
            offline.setWifiOnly(wifi.checked);
            toast(wifi.checked ? 'Pobieranie tylko przez Wi-Fi' : 'Pobieranie może używać danych mobilnych');
            renderSettings();
        });
    }
    const prefetch = $('mu-prefetch');
    if (prefetch) {
        prefetch.addEventListener('change', () => {
            const value = offline.setPrefetchPerPlaylist(Number(prefetch.value));
            toast(value ? `Z playlisty pobieram pierwsze ${value} utworów` : 'Z playlisty pobieram wszystkie utwory');
            offline.syncPlaylists(store.playlists).catch(() => {});
        });
    }
    const cap = $('mu-cap');
    if (cap) {
        cap.addEventListener('change', () => {
            const value = offline.setMaxBytes(Math.max(0, Number(cap.value) || 0) * 1024 * 1024);
            toast(value ? `Limit pobierania: ${fmtBytes(value)}` : 'Limit pobierania wyłączony');
        });
    }
    const eqOn = $('mu-eq-on');
    if (eqOn) {
        eqOn.addEventListener('change', () => {
            engine.setEq({ on: eqOn.checked });
            toast(eqOn.checked ? 'Korektor włączony' : 'Korektor wyłączony');
        });
    }
    const eqPresetSelect = $('mu-eq-preset');
    if (eqPresetSelect) {
        eqPresetSelect.addEventListener('change', () => {
            const preset = EQ_PRESETS[eqPresetSelect.value] || EQ_PRESETS.flat;
            ui.eqPreset = eqPresetSelect.value;
            engine.setEq({ on: true, bands: preset.bands });
            toast(`Korektor: ${preset.label}`);
            renderSettings();
        });
    }
    const eqNorm = $('mu-eq-norm');
    if (eqNorm) {
        eqNorm.addEventListener('change', () => {
            engine.setEq({ normalize: eqNorm.checked });
            toast(eqNorm.checked ? 'Normalizacja włączona' : 'Normalizacja wyłączona');
        });
    }
    hydrateVerifyLine().catch(() => {});
}

export function bootTiming() {
    try {
        const nav = performance.getEntriesByType('navigation')[0];
        if (!nav) return null;
        return {
            domContentLoaded: Math.round(nav.domContentLoadedEventEnd || 0),
            load: Math.round(nav.loadEventEnd || 0),
        };
    } catch { return null; }
}

export function renderDiagnostics() {
    const stats = offline.stats();
    const storage = offline.storageInfo();
    const timing = bootTiming();
    const sw = 'serviceWorker' in navigator ? (navigator.serviceWorker.controller ? 'kontroluje stronę' : 'zarejestrowany, bez kontroli') : 'brak';
    const ring = ui.errors.slice(-5).reverse();
    const rows = [
        ['Aplikacja', `${location.host} · ${navigator.userAgent.includes('Android') ? 'Android' : 'desktop'} · ${screen.width}×${screen.height}`],
        ['Sieć', `${ui.net}${navigator.onLine ? '' : ' (offline)'}`],
        ['Trwałe miejsce', stats.persisted ? 'tak' : 'nie'],
        ['Magazyn', `${stats.store === 'opfs' ? 'OPFS' : 'IndexedDB'} · ${stats.count} plików · ${fmtBytes(stats.bytes)}${stats.orphaned ? ` · ${stats.orphaned} sierot` : ''}`],
        ['Quota', storage?.quota ? `${fmtBytes(storage.usage)} z ${fmtBytes(storage.quota)}` : 'brak danych'],
        ['Ostatnia weryfikacja', verifyText()],
        ['Boot', timing ? `DCL ${timing.domContentLoaded} ms · load ${timing.load} ms` : 'brak danych'],
        ['Service worker', sw],
        ['Błędy połączenia', ring.length ? ring.map((e) => `${new Date(e.at).toLocaleTimeString('pl-PL')} ${e.net}`).join(' · ') : 'brak'],
        ['Wersja', ui.appVersion || '—'],
    ];
    const report = rows.map(([label, value]) => `${label}: ${value}`).join('\n');
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Wstecz">←</button>
        <h1 class="mu-h1">Diagnostyka</h1>
        <p class="mu-muted">Stan urządzenia i aplikacji. „Kopiuj raport” wkleja go do zgłoszenia błędu.</p>
        <div class="mu-settings-card">
            ${rows.map(([label, value]) => `<div class="mu-diag-row"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('')}
        </div>
        <div class="mu-settings-card">
            <h3>Magazyn pobranych plików</h3>
            <p data-testid="diag-persist">Trwałe przechowywanie: <strong>${stats.persisted ? 'tak' : 'nie'}</strong>
                ${stats.persisted
                    ? '— system nie usunie pobranych plików przy braku miejsca.'
                    : '— przeglądarka może usunąć pobrane pliki pod presją miejsca.'}</p>
            ${stats.persisted ? '' : '<button type="button" class="mu-btn small" data-act="persist-request">Ustaw trwałe przechowywanie</button>'}
            <p class="mu-muted">Czyszczenie danych witryny usuwa pliki mimo tego ustawienia. Po nim
                „Sprawdź pobrane” odtworzy je z NAS, zanim cokolwiek poleci z YouTube.</p>
        </div>
        <div class="mu-row-actions">
            <button type="button" class="mu-btn small" data-act="copy-diagnostics">Kopiuj raport</button>
            <button type="button" class="mu-btn small" data-act="verify-downloads">Sprawdź pobrane</button>
            <button type="button" class="mu-btn small" data-act="probe-net">Sprawdź NAS</button>
        </div>
    `;
    ui.diagReport = report;
    json('/api/system/version').then((info) => {
        ui.appVersion = String(info?.version || info?.app_version || '');
        const el = document.querySelector('[data-diag-version]');
        if (el) el.textContent = ui.appVersion;
    }).catch(() => {});
}

export function openAbout() {
    const stats = offline.stats();
    const node = (text) => {
        const p = document.createElement('p');
        p.className = 'mu-muted';
        p.textContent = text;
        return p;
    };
    const nodes = [
        node(`EthOS Music PWA — ${location.host}`),
        node(`Na tym urządzeniu: ${stats.count} utworów · ${fmtBytes(stats.bytes)}`),
        node('Telefon korzysta z tego samego konta i biblioteki co aplikacja na komputerze. '
            + 'Odtwarzanie w tle działa przez Media Session, a bez sieci grają pobrane playlisty i odcinki.'),
    ];
    if (ui.installPrompt) {
        nodes.push(sheetButton('Zainstaluj aplikację', () => els.install.click()));
    }
    openSheet('O aplikacji', nodes);
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "open-maintenance": async (_target, _act, _key) => { go('maintenance'); return; 
    },
    "copy-diagnostics": async (_target, _act, _key) => {
        try {
            await navigator.clipboard.writeText(ui.diagReport || '');
            toast('Raport skopiowany do schowka');
        } catch { toast('Nie mogę skopiować — zaznacz tekst ręcznie', 'warning'); }
        return;
    
    },
};
