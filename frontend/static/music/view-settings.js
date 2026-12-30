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
        <h1 class="mu-h1">Settings</h1>
        <div class="mu-settings-card">
            <h3>Muzyka offline</h3>
            <p>Every track from the playlist is downloaded to this device and disappears when you remove it from all playlists.</p>
            <div class="mu-toggle-row">
                <span>Download playlists automatically</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-auto-offline" ${offline.isAutoDownload() ? 'checked' : ''} aria-label="Download playlists automatically"></label>
            </div>
            <div class="mu-toggle-row">
                <span>Parallel downloads</span>
                <label class="mu-hit"><select id="mu-parallel" class="mu-select" aria-label="How many tracks to download in parallel">
                    ${[1, 2, 4, 6].map((n) => `<option value="${n}" ${offline.downloadParallelism() === n ? 'selected' : ''}>${n}</option>`).join('')}
                </select></label>
            </div>
            <div class="mu-toggle-row">
                <span>Wi-Fi only (pause on LTE)</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-wifi-only" ${offline.isWifiOnly() ? 'checked' : ''} aria-label="Download only over Wi-Fi"></label>
            </div>
            <div class="mu-toggle-row">
                <span>How many tracks from a playlist to download</span>
                <label class="mu-hit"><select id="mu-prefetch" class="mu-select" aria-label="How many tracks from a playlist to download">
                    ${[0, 10, 25, 50, 100].map((n) => `<option value="${n}" ${offline.prefetchPerPlaylist() === n ? 'selected' : ''}>${n === 0 ? 'all' : `pierwsze ${n}`}</option>`).join('')}
                </select></label>
            </div>
            <div class="mu-toggle-row">
                <span>Music storage limit (MB, 0 = none)</span>
                <label class="mu-hit"><input type="number" id="mu-cap" class="mu-select" min="0" step="250" value="${capMb}" aria-label="Music storage limit in megabytes"></label>
            </div>
            <div class="mu-meter" data-storage-meter><i></i></div>
            <p data-storage-text>${esc(storageText())}</p>
            <div class="mu-durability" data-durability>
                <p><strong>Persistent on device:</strong> ${esc(stats.persisted ? 'yes' : 'not yet — install the app and use it regularly')}</p>
                <p><strong>Store:</strong> ${esc(stats.store === 'opfs' ? 'OPFS files' : 'IndexedDB (fallback)')} · ${stats.count} files${stats.orphaned ? ` · ${stats.orphaned} outside playlists` : ''}</p>
                <p data-verify-line>${esc(verifyText())}</p>
                <div class="mu-row-actions">
                    <button type="button" class="mu-btn small" data-act="verify-downloads">Check downloads</button>
                    <button type="button" class="mu-btn small" data-act="open-maintenance">Maintenance${stats.orphaned ? ` (${stats.orphaned})` : ''}</button>
                </div>
            </div>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="${paused ? 'resume-downloads' : 'pause-downloads'}" ${runnable || paused ? '' : 'disabled'}>${paused ? 'Resume download' : 'Pause downloads'}</button>
                <button type="button" class="mu-btn small" data-act="open-downloads">Downloads</button>
                <button type="button" class="mu-btn small danger" data-act="clear-downloads">Clear downloads</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Equaliser</h3>
            <p>Five bands + volume normalisation (WebAudio). ${eq.supported ? '' : 'This browser has no WebAudio — the equaliser is unavailable.'}</p>
            <div class="mu-toggle-row">
                <span>On</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-eq-on" ${eq.on ? 'checked' : ''} aria-label="Equaliser on"></label>
            </div>
            <div class="mu-toggle-row">
                <span>Preset</span>
                <label class="mu-hit"><select id="mu-eq-preset" class="mu-select" aria-label="Equaliser preset">
                    ${Object.entries(EQ_PRESETS).map(([id, preset]) => `<option value="${id}" ${eqPreset === id ? 'selected' : ''}>${esc(preset.label)}</option>`).join('')}
                </select></label>
            </div>
            <div class="mu-toggle-row">
                <span>Normalisation</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-eq-norm" ${eq.normalize ? 'checked' : ''} aria-label="Volume normalisation"></label>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Playback</h3>
            <p>Gapless, ReplayGain and crossfade settings.</p>
            <div class="mu-toggle-row">
                <span>ReplayGain</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-replaygain" ${ui.replayGain ? 'checked' : ''} aria-label="ReplayGain on"></label>
            </div>
            <div class="mu-toggle-row">
                <span>Crossfade seconds</span>
                <label class="mu-hit"><select id="mu-crossfade" class="mu-select" aria-label="Crossfade duration">
                    ${[0,1,2,3,4,5,6,8,10].map((s) => `<option value="${s}" ${ui.crossfade === s ? 'selected' : ''}>${s}s</option>`).join('')}
                </select></label>
            </div>
            <div class="mu-toggle-row">
                <span>Gapless</span>
                <label class="mu-hit mu-hit-check"><input type="checkbox" id="mu-gapless" ${ui.gapless ? 'checked' : ''} aria-label="Gapless playback"></label>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Appearance</h3>
            <p>Light, dark or automatic (from the system) theme — shared with the rest of EthOS on this device.</p>
            <button type="button" class="mu-btn small" data-act="toggle-theme">Change theme</button>
        </div>
        <div class="mu-settings-card">
            <h3>Account</h3>
            <p>Logged in as <strong>${esc(getCurrentClaims()?.username || '')}</strong>. Logging out removes the token from this device; downloaded files stay.</p>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="install-app" ${ui.installPrompt ? '' : 'hidden'}>Install the app</button>
                <button type="button" class="mu-btn small danger" data-act="logout">Log out</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>About</h3>
            <p>EthOS Music PWA — the phone uses the same account and library as the desktop app. Background playback works through Media Session; offline, downloaded playlists and episodes play.</p>
        </div>
    `;
    const toggle = $('mu-auto-offline');
    if (toggle) {
        toggle.addEventListener('change', () => {
            offline.setAutoDownload(toggle.checked);
            if (toggle.checked) {
                offline.syncPlaylists(store.playlists);
                toast('Playlists will be downloaded to this device');
            }
        });
    }
    const parallel = $('mu-parallel');
    if (parallel) {
        parallel.addEventListener('change', () => {
            const value = offline.setDownloadParallelism(Number(parallel.value));
            toast(value === 1 ? 'Downloading one by one' : `Downloading ${value} in parallel`);
        });
    }
    const wifi = $('mu-wifi-only');
    if (wifi) {
        wifi.addEventListener('change', () => {
            offline.setWifiOnly(wifi.checked);
            toast(wifi.checked ? 'Downloading only over Wi-Fi' : 'Downloads may use mobile data');
            renderSettings();
        });
    }
    const prefetch = $('mu-prefetch');
    if (prefetch) {
        prefetch.addEventListener('change', () => {
            const value = offline.setPrefetchPerPlaylist(Number(prefetch.value));
            toast(value ? `Downloading the first ${value} tracks from the playlist` : 'Downloading all tracks from the playlist');
            offline.syncPlaylists(store.playlists).catch(() => {});
        });
    }
    const cap = $('mu-cap');
    if (cap) {
        cap.addEventListener('change', () => {
            const value = offline.setMaxBytes(Math.max(0, Number(cap.value) || 0) * 1024 * 1024);
            toast(value ? `Limit pobierania: ${fmtBytes(value)}` : 'Download limit off');
        });
    }
    const eqOn = $('mu-eq-on');
    if (eqOn) {
        eqOn.addEventListener('change', () => {
            engine.setEq({ on: eqOn.checked });
            toast(eqOn.checked ? 'Equaliser on' : 'Equaliser off');
        });
    }
    const eqPresetSelect = $('mu-eq-preset');
    if (eqPresetSelect) {
        eqPresetSelect.addEventListener('change', () => {
            const preset = EQ_PRESETS[eqPresetSelect.value] || EQ_PRESETS.flat;
            ui.eqPreset = eqPresetSelect.value;
            engine.setEq({ on: true, bands: preset.bands });
            toast(`Equaliser: ${preset.label}`);
            renderSettings();
        });
    }
    const eqNorm = $('mu-eq-norm');
    if (eqNorm) {
        eqNorm.addEventListener('change', () => {
            engine.setEq({ normalize: eqNorm.checked });
            toast(eqNorm.checked ? 'Normalisation on' : 'Normalisation off');
        });
    }
    const replayGain = $('mu-replaygain');
    if (replayGain) {
        replayGain.addEventListener('change', () => {
            ui.replayGain = replayGain.checked;
            try { localStorage.setItem('ethos.music.replayGain', ui.replayGain ? '1' : '0'); } catch {}
            toast(ui.replayGain ? 'ReplayGain on' : 'ReplayGain off');
        });
    }
    const crossfade = $('mu-crossfade');
    if (crossfade) {
        crossfade.addEventListener('change', () => {
            ui.crossfade = Number(crossfade.value);
            try { localStorage.setItem('ethos.music.crossfade', String(ui.crossfade)); } catch {}
            toast(`Crossfade ${ui.crossfade}s`);
        });
    }
    const gapless = $('mu-gapless');
    if (gapless) {
        gapless.addEventListener('change', () => {
            ui.gapless = gapless.checked;
            try { localStorage.setItem('ethos.music.gapless', ui.gapless ? '1' : '0'); } catch {}
            toast(ui.gapless ? 'Gapless on' : 'Gapless off');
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
    const sw = 'serviceWorker' in navigator ? (navigator.serviceWorker.controller ? 'controlling the page' : 'registered, not controlling') : 'none';
    const ring = ui.errors.slice(-5).reverse();
    const rows = [
        ['App', `${location.host} · ${navigator.userAgent.includes('Android') ? 'Android' : 'desktop'} · ${screen.width}×${screen.height}`],
        ['Network', `${ui.net}${navigator.onLine ? '' : ' (offline)'}`],
        ['Persistent storage', stats.persisted ? 'yes' : 'no'],
        ['Store', `${stats.store === 'opfs' ? 'OPFS' : 'IndexedDB'} · ${stats.count} files · ${fmtBytes(stats.bytes)}${stats.orphaned ? ` · ${stats.orphaned} orphans` : ''}`],
        ['Quota', storage?.quota ? `${fmtBytes(storage.usage)} of ${fmtBytes(storage.quota)}` : 'no data'],
        ['Last verification', verifyText()],
        ['Boot', timing ? `DCL ${timing.domContentLoaded} ms · load ${timing.load} ms` : 'no data'],
        ['Service worker', sw],
        ['Connection errors', ring.length ? ring.map((e) => `${new Date(e.at).toLocaleTimeString('pl-PL')} ${e.net}`).join(' · ') : 'none'],
        ['Version', ui.appVersion || '—'],
    ];
    const report = rows.map(([label, value]) => `${label}: ${value}`).join('\n');
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Back">←</button>
        <h1 class="mu-h1">Diagnostics</h1>
        <p class="mu-muted">Device and app state. “Copy report” pastes it into a bug report.</p>
        <div class="mu-settings-card">
            ${rows.map(([label, value]) => `<div class="mu-diag-row"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('')}
        </div>
        <div class="mu-settings-card">
            <h3>Downloaded files store</h3>
            <p data-testid="diag-persist">Persistent storage: <strong>${stats.persisted ? 'yes' : 'no'}</strong>
                ${stats.persisted
                    ? ' — the system will not delete downloaded files when space is low.'
                    : ' — the browser may delete downloaded files under storage pressure.'}</p>
            ${stats.persisted ? '' : '<button type="button" class="mu-btn small" data-act="persist-request">Set persistent storage</button>'}
            <p class="mu-muted">Clearing site data removes the files despite this setting. After that
                “Check downloads” restores them from the NAS before anything is fetched from YouTube.</p>
        </div>
        <div class="mu-row-actions">
            <button type="button" class="mu-btn small" data-act="copy-diagnostics">Copy report</button>
            <button type="button" class="mu-btn small" data-act="verify-downloads">Check downloads</button>
            <button type="button" class="mu-btn small" data-act="probe-net">Check NAS</button>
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
        node(`On this device: ${stats.count} tracks · ${fmtBytes(stats.bytes)}`),
        node('The phone uses the same account and library as the desktop app. '
            + 'Background playback works through Media Session; offline, downloaded playlists and episodes play.'),
    ];
    if (ui.installPrompt) {
        nodes.push(sheetButton('Install the app', () => els.install.click()));
    }
    openSheet('About', nodes);
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "open-maintenance": async (_target, _act, _key) => { go('maintenance'); return;
    },
    "copy-diagnostics": async (_target, _act, _key) => {
        try {
            await navigator.clipboard.writeText(ui.diagReport || '');
            toast('Report copied to clipboard');
        } catch { toast('Cannot copy — select the text manually', 'warning'); }
        return;

    },
};
