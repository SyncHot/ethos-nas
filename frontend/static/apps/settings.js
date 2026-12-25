// EthOS NAS — Settings window
//
// Rail shell: Health · Updates · Maintenance · Power · Users · Groups ·
// Security · Appearance · About (docs/app-ui.md). Every section loads lazily into the
// shared `core/ui-shell.js` view; no inline styles, no window globals, no raw fetch.
import { escapeAttr, escapeHtml, formatBytes } from '../core/utils.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { apiRequest, notifySessionEnd } from '../core/api.js';
import { notify } from '../core/notification-center.js';
import { showAlert, showConfirm, showFormModal } from '../core/modal.js';
import { showRestartOverlay } from '../core/window-manager.js';
import { startTask } from '../core/progress.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError, logInfo } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';
import { consumeContext } from '../core/app-links.js';
import { pickFolder } from '../core/file-picker.js';
import {
    fetchIncoming, fetchOutgoing, incomingTableHtml, outgoingTableHtml,
    wireSharingActions, openGrantApp,
} from '../core/sharing-ui.js';
import { openShareDialog } from '../core/share-dialog.js';
import { getShellVariant, setShellVariant, SHELL_VARIANTS } from '../core/shell-variant.js';  // issue 152
import { openLogs } from './logs.js';
import {
    WALLPAPER_IDS, CUSTOM_ID, DEFAULT_WALLPAPER,
    saveWallpaper, uploadCustomWallpaper, resetWallpaper, customImageUrl,
} from '../core/wallpaper.js';

const SECTION_KEY = 'ethos-settings-section';

const SECTIONS = [
    { id: 'overview', label: 'Health', title: 'System Health', subtitle: 'Health checks and system alerts at a glance.' },
    { id: 'updates', label: 'Updates', title: 'Updates', subtitle: 'Core releases and the phone apps.' },
    { id: 'system', label: 'System', title: 'System', subtitle: 'Ubuntu release, package updates and reboot state.' },
    { id: 'packages', label: 'Packages', title: 'Packages', subtitle: 'Default data folder for apps that keep data in Docker.' },
    { id: 'maintenance', label: 'Maintenance', title: 'Maintenance', subtitle: 'Caches, health thresholds and the danger zone.' },
    // Central task registry (issue 454): backups + cron jobs in one view.
    { id: 'tasks', label: 'Tasks', title: 'Task Scheduler', subtitle: 'Scheduled backups and cron jobs — next run, last result and on/off.', adminOnly: true },
    { id: 'power', label: 'Power', title: 'Power & Wake-on-LAN', subtitle: 'Persisted power entries and Wake-on-LAN magic packets.' },
    { id: 'users', label: 'Users', title: 'User Accounts', subtitle: 'Create accounts, roles and passwords. Each account is a Linux user.' },
    // Admin-only (ticket 184): the rail never shows this section to other roles.
    { id: 'groups', label: 'Groups', title: 'Linux Groups', subtitle: 'Group membership for accounts. Changes land in /etc/group immediately.', adminOnly: true },
    { id: 'sharing', label: 'Sharing', title: 'Sharing', subtitle: 'Resources you share, and resources other accounts share with you.' },
    { id: 'security', label: 'Security', title: 'Security', subtitle: 'Your session, API key and hardening notes.' },
    // Secure SignIn (ticket 453): persistent brute-force guard — allowlist, blocks, unlock.
    { id: 'secure-signin', label: 'Sign-in', title: 'Secure SignIn', subtitle: 'Brute-force protection for sign-ins: trusted IPs, temporary blocks and manual unlock.', adminOnly: true },
    // Off-device delivery (ticket 140): SMTP + webhook for events that matter while away.
    { id: 'notifications', label: 'Alerts', title: 'Off-device alerts', subtitle: 'Deliver system events by email and webhook.', adminOnly: true },
    // Remote access (ticket 146 / F-07): built-in DDNS updater for dynamic home IPs.
    { id: 'remote', label: 'Remote', title: 'Remote access', subtitle: 'Keep a DNS record pointed at the current public IP (DDNS).', adminOnly: true },
    { id: 'appearance', label: 'Appearance', title: 'Appearance', subtitle: 'Desktop wallpaper for this account.' },
    { id: 'about', label: 'About', title: 'About', subtitle: 'Build identity and environment self-check.' },
];

// Android APK downloads: the server resolves the file and exposes an
// app-scoped URL (`/api/app/download?app=…`), so no host path is baked in.
const APK_APPS = [
    { id: 'moments', label: 'EthOS Photos', icon: 'phone', linkTestId: 'apk-link-moments' },
    { id: 'video', label: 'EthOS Video', icon: 'video', linkTestId: 'apk-link-video' },
];

const CACHE_LABELS = {
    temp_chunks: 'Abandoned uploads',
    transcodes: 'Playback transcodes',
    trash: 'Recycle bin',
    thumbnails: 'Image thumbnails',
    video_thumbs: 'Video thumbnails',
};

let shell = null;
let navToken = 0;
// Set by degradeSection() when a renderer catches an API error inline and draws
// its own card (ticket 256) — renderSection then must not overwrite the pill with Ready.
let _sectionDegraded = false;

// ════════════════════════════════════════════════════════════════════════════
// Shell + section routing
// ════════════════════════════════════════════════════════════════════════════

export async function renderSettingsPage(body) {
    shell?.destroy();
    // Admin-only sections (Groups, ticket 184) never enter the rail for other roles.
    const visible = _visibleSections();
    shell = mountShell(body, {
        idPrefix: 'settings',
        title: 'Settings',
        subtitle: SECTIONS[0].subtitle,
        icon: 'wrench',
        sections: visible,
        note: 'EthOS core configuration. Changes apply immediately.',
    });
    shell.setPill('starting', 'Loading…');
    shell.onSection((id) => { renderSection(id); });
    // The command palette deep-links a section (core/app-links.js); otherwise
    // open whatever the user last visited.
    const requested = consumeContext('settings')?.section;
    const remembered = _rememberedSection();
    const target = visible.some((section) => section.id === requested)
        ? requested
        : (visible.some((section) => section.id === remembered) ? remembered : 'overview');
    shell.setActive(target);
}

function _visibleSections() {
    return _isAdmin() ? SECTIONS : SECTIONS.filter((section) => !section.adminOnly);
}

async function renderSection(id) {
    const section = SECTIONS.find((item) => item.id === id);
    if (!shell || !section) return;
    if (section.adminOnly && !_isAdmin()) {
        // Deep link or stale remembered section for a role that may not see it
        // (the API refuses anyway — this only keeps the UI honest).
        logError(`Settings: ${id} is admin-only`, 'redirecting to overview');
        shell.setActive('overview', { silent: true });
        renderSection('overview');
        return;
    }
    _rememberSection(id);

    const token = ++navToken;
    const isCurrent = () => token === navToken && shell && shell.root.isConnected;

    shell.view.innerHTML = skeletonRows(5);
    shell.setStatus('Loading…');
    shell.setPill('starting', 'Loading…');

    _sectionDegraded = false;
    try {
        await RENDERERS[id](isCurrent);
        if (!isCurrent()) return;
        // A renderer that degraded inline already set status + pill (ticket 256).
        if (!_sectionDegraded) shell.setPill('ready', 'Ready');
    } catch (err) {
        if (!isCurrent()) return;
        const detail = err?.detail || err?.message || 'Unknown error';
        shell.view.innerHTML = errorState({ detail });
        wireStateActions(shell.view, { retry: () => renderSection(id) });
        shell.setStatus('Could not load this section', 'error');
        shell.setPill('offline', 'Error');
        logError(`Settings: could not load ${id}`, detail);
    }
}

// Inline-degraded sections keep the shell honest (ticket 256): the renderer caught an
// API error itself and drew an inline card, so the pill must not claim "Ready".
function degradeSection(text, tone = 'warn') {
    _sectionDegraded = true;
    shell.setStatus(text, tone);
    shell.setPill('offline', 'Degraded');
}

function _rememberSection(id) {
    try { sessionStorage.setItem(SECTION_KEY, id); } catch (err) {
        logError('Settings: could not persist the active section', err?.message || String(err));
    }
}

function _rememberedSection() {
    try { return sessionStorage.getItem(SECTION_KEY); } catch (err) {
        logError('Settings: could not read the active section', err?.message || String(err));
        return null;
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Overview
// ════════════════════════════════════════════════════════════════════════════

async function renderHealth(isCurrent) {
    const health = await apiRequest('/api/health/status').catch((err) => {
        logError('Settings: health status unavailable', err?.detail || err?.message);
        return null;
    });
    if (!isCurrent()) return;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-health-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Health monitor</h2>
                    <p class="ui-muted">${_healthSummary(health)}</p>
                </div>
                <button class="ui-btn small" data-action="health-run">${uiIcon('play', ICON_SIZES.sm)} Run check now</button>
            </div>
            <div class="ui-panel-body ui-list">${_healthRows(health)}</div>
        </section>`;

    shell.view.querySelector('[data-action="health-run"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const result = await apiRequest('/api/health/check-now', { method: 'POST' });
            const count = (result?.emitted || []).length;
            notify({
                kind: count ? 'warning' : 'success',
                title: 'Health check',
                message: count ? `${count} new alert(s)` : 'All checks passed',
            });
            renderSection('overview');
        } catch (err) {
            logError('Settings: manual health check failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Health check failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    if (health) shell.setStatus(`Updated ${_clock()}`, 'ok');
    else degradeSection('Health monitor is not reporting.');
}

function _healthSummary(health) {
    if (!health) return 'Health monitor is not reporting.';
    const monitor = health.monitor || {};
    return `Checks every ${monitor.interval_seconds ?? '—'} s · last check ${_relTime(monitor.last_check_at)} · `
        + `${monitor.checks_run ?? 0} run(s)`;
}

function _healthRows(health) {
    if (!health) {
        return `<div class="ui-list-row"><span class="ui-tag is-warn">offline</span>`
            + `<span class="ui-list-row-main">No health data — the monitor did not answer.</span></div>`;
    }
    const monitor = health.monitor || {};
    const rows = [];

    for (const unit of health.failed_units || []) {
        rows.push(_healthRow('bad', 'unit', `${unit.name} — ${unit.description || 'failed'}`));
    }

    const hot = (health.disks || []).filter((item) => Number(item.percent) >= (monitor.disk_warn_percent ?? 90));
    for (const disk of hot) {
        rows.push(_healthRow('warn', 'disk',
            `${disk.mount} — ${Math.round(Number(disk.percent) || 0)}% used (${formatBytes(disk.free || 0)} free)`));
    }

    if (!rows.length) {
        rows.push(_healthRow('ok', 'all', 'All disks below the warning threshold · no failed services'));
    }

    const memory = health.memory;
    if (memory && memory.total > 0) {
        const warn = monitor.memory_warn_percent ?? 90;
        const tone = Number(memory.percent) >= warn ? 'bad' : 'ok';
        rows.push(_healthRow(tone, 'memory',
            `${Math.round(Number(memory.percent) || 0)}% used (${formatBytes(memory.used || 0)} of ${formatBytes(memory.total || 0)})`));
    }

    const temps = health.temps || [];
    if (temps.length) {
        const hottest = temps.reduce((a, b) => (b.current > a.current ? b : a));
        const warn = monitor.temp_warn_celsius ?? 85;
        rows.push(_healthRow(hottest.current >= warn ? 'bad' : 'ok', 'temp',
            `${hottest.label} — ${hottest.current}°C (hottest of ${temps.length} sensors)`));
    }

    const smart = health.smart;
    if (smart && Array.isArray(smart.results)) {
        for (const entry of smart.results) {
            if (!entry.ok) rows.push(_healthRow('warn', 'smart', `${entry.device} — SMART unavailable`));
            else if (entry.passed) rows.push(_healthRow('ok', 'smart', `${entry.device} — SMART OK${entry.model ? ` (${entry.model})` : ''}`));
            else rows.push(_healthRow('bad', 'smart', `${entry.device} — SMART FAILING`));
        }
    }

    return rows.join('');
}

function _healthRow(tone, kind, text) {
    return `<div class="ui-list-row"><span class="ui-tag is-${tone}">${escapeHtml(kind)}</span>`
        + `<span class="ui-list-row-main">${escapeHtml(text)}</span></div>`;
}

// ════════════════════════════════════════════════════════════════════════════
// Updates
// ════════════════════════════════════════════════════════════════════════════

async function renderUpdates(isCurrent) {
    const isAdmin = _isAdmin();
    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="core-update-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('download', ICON_SIZES.md)} EthOS NAS <span class="ui-tag" data-testid="core-version">…</span></h2>
                    <p class="ui-muted" data-testid="core-update-status">Loading update status…</p>
                </div>
                <div class="ui-row">
                    <a class="ui-btn small" data-testid="core-update-download"
                       target="_blank" rel="noopener" hidden></a>
                    ${isAdmin
                        ? `<button class="ui-btn small" data-action="update-check" data-testid="core-update-check">${uiIcon('refresh', ICON_SIZES.sm)} Check for updates</button>
                           <button class="ui-btn small primary" data-action="update-apply" data-testid="core-update-apply" hidden>${uiIcon('download', ICON_SIZES.sm)} Update now</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-callout info" data-testid="core-update-notes" hidden></div>
            <p class="ui-muted" data-testid="core-update-result" hidden></p>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('phone', ICON_SIZES.md)} Android apps</h2>
                    <p class="ui-muted">APK versions come from the same endpoint the apps poll for self-updates.</p>
                </div>
                <span class="ui-tag is-info">APK</span>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>App</th><th>Version</th><th class="actions">Download</th></tr></thead>
                    <tbody id="settings-apk-rows"><tr><td colspan="3" class="ui-muted">Loading…</td></tr></tbody>
                </table>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('network', ICON_SIZES.md)} Browser extension</h2>
                    <p class="ui-muted">EthOS NAS Downloader for Chrome, Edge, Brave and Vivaldi —
                        right-click links and magnets into the Download Manager.</p>
                </div>
                <span class="ui-tag is-info" data-testid="extension-version">ZIP</span>
            </div>
            <div class="ui-panel-body ui-row">
                <a class="ui-btn small primary" data-testid="extension-download"
                   target="_blank" rel="noopener" hidden>${uiIcon('download', ICON_SIZES.sm)} Download</a>
                <span class="ui-muted" data-testid="extension-hint">Unpack the zip, open
                    <code>chrome://extensions</code>, enable Developer mode and choose
                    <em>Load unpacked</em>.</span>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('music', ICON_SIZES.md)} Music on your phone</h2>
                    <p class="ui-muted">Music has no APK any more — the phone player is an installable web app
                        with the same account, playlists and offline downloads.</p>
                </div>
                <span class="ui-tag is-ok">PWA</span>
            </div>
            <div class="ui-panel-body ui-row">
                <a class="ui-btn small primary" data-testid="music-pwa-link" href="/music"
                   target="_blank" rel="noopener">${uiIcon('music', ICON_SIZES.sm)} Open /music</a>
                <span class="ui-muted">Install it from the browser menu (“Add to Home screen”).
                    Every track in a playlist downloads to the device (needs HTTPS).</span>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('book', ICON_SIZES.md)} Books on your phone</h2>
                    <p class="ui-muted">Audiobooks play with the screen off and downloaded EPUB/PDF titles open
                        without a network — same library, progress and reader settings as the desktop window.</p>
                </div>
                <span class="ui-tag is-ok">PWA</span>
            </div>
            <div class="ui-panel-body ui-row">
                <a class="ui-btn small primary" data-testid="books-pwa-link" href="/books"
                   target="_blank" rel="noopener">${uiIcon('book', ICON_SIZES.sm)} Open /books</a>
                <span class="ui-muted">Add books and folders in the Books window first; the phone app reads the
                    same per-account library. Downloads need HTTPS.</span>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('terminal', ICON_SIZES.md)} Terminal on your phone</h2>
                    <p class="ui-muted">An installable terminal — host, container and AI agent sessions with the
                        same tmux persistence as the desktop window, plus a notification when a long command or
                        the session finishes.</p>
                </div>
                <span class="ui-tag is-ok">PWA</span>
            </div>
            <div class="ui-panel-body ui-row">
                <a class="ui-btn small primary" data-testid="terminal-pwa-link" href="/terminal"
                   target="_blank" rel="noopener">${uiIcon('terminal', ICON_SIZES.sm)} Open /terminal</a>
                <span class="ui-muted">Admin accounts only — a shell bypasses file permissions. Install it from
                    the browser menu (“Add to Home screen”).</span>
            </div>
        </section>`;

    await Promise.all([
        _fillCoreUpdate(isCurrent),
        _fillApkRows(isCurrent),
        _fillExtension(isCurrent),
    ]);

    shell.view.querySelector('[data-action="update-check"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/system/update/check', { method: 'POST' });
            renderSection('updates');
        } catch (err) {
            logError('Settings: update check failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Update check failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });
    shell.view.querySelector('[data-action="update-apply"]')?.addEventListener('click', () => { _applyUpdate(); });

    shell.setStatus('Release status loaded', 'ok');
}

async function _fillCoreUpdate(isCurrent) {
    const versionEl = shell.view.querySelector('[data-testid="core-version"]');
    const statusEl = shell.view.querySelector('[data-testid="core-update-status"]');
    const notesEl = shell.view.querySelector('[data-testid="core-update-notes"]');
    const resultEl = shell.view.querySelector('[data-testid="core-update-result"]');
    const applyBtn = shell.view.querySelector('[data-action="update-apply"]');
    if (!versionEl || !statusEl) return;

    const status = await apiRequest('/api/system/update/status').catch((err) => {
        logError('Settings: update status unavailable', err?.detail || err?.message);
        return null;
    });
    const data = await apiRequest('/api/system/update');
    if (!isCurrent()) return;

    const current = data.current || {};
    versionEl.textContent = `v${current.version || '?'}${current.git_sha ? ` · ${current.git_sha}` : ''}`;

    // Every release is tagged v<version>, so its source archive is a real
    // download. Prefer the published release; fall back to the running one
    // when the cached check predates this field (or was never run).
    const downloadEl = shell.view.querySelector('[data-testid="core-update-download"]');
    const downloadTarget = (data.latest && data.latest.download_url) ? data.latest : current;
    const downloadUrl = downloadTarget?.download_url || '';
    if (downloadEl) {
        if (downloadUrl) {
            const targetVersion = downloadTarget.version || current.version || '';
            downloadEl.href = downloadUrl;
            downloadEl.innerHTML = `${uiIcon('download', ICON_SIZES.sm)} Download v${escapeHtml(targetVersion)}`;
            downloadEl.title = `Download the v${targetVersion} source archive from GitHub`;
            downloadEl.hidden = false;
        } else {
            downloadEl.hidden = true;
        }
    }

    const latest = data.latest || null;
    const checked = data.checked_at_iso ? `last checked ${_fmtDate(data.checked_at_iso)}` : 'never checked';
    let tone = '';
    if (data.enabled === false) {
        statusEl.textContent = 'Update checks are disabled on this server';
    } else if (data.error) {
        statusEl.textContent = `Check failed — ${data.error} (${checked})`;
        tone = 'error';
    } else if (data.update_available === true && latest) {
        statusEl.textContent = `Update available: v${latest.version || '?'}${latest.git_sha ? ` · ${latest.git_sha}` : ''} — ${checked}`;
        tone = 'warn';
    } else if (data.update_available === false) {
        statusEl.textContent = `Up to date — ${checked}`;
    } else {
        statusEl.textContent = `Not checked yet — ${checked}`;
    }
    statusEl.className = `ui-muted${tone ? ` ${tone}` : ''}`;

    notesEl.textContent = (data.update_available === true && latest && latest.notes) ? latest.notes : '';
    notesEl.hidden = !notesEl.textContent;

    if (applyBtn) {
        applyBtn.hidden = !(data.enabled !== false && data.update_available === true);
    }

    const result = status?.result;
    if (result && result.status) {
        const when = result.at ? ` (${_fmtDate(result.at)})` : '';
        const labels = {
            ok: 'Last update succeeded',
            up_to_date: 'Already up to date',
            rolled_back: 'Last update failed — previous version restored',
            failed: 'Last update failed',
        };
        resultEl.textContent = `${labels[result.status] || `Last update: ${result.status}`}`
            + `${result.version ? ` → ${result.version}` : ''}${when}`
            + `${result.detail ? ` — ${result.detail}` : ''}`;
        resultEl.hidden = false;
    }
}

async function _fillApkRows(isCurrent) {
    const tbody = shell.view.querySelector('#settings-apk-rows');
    if (!tbody) return;

    const results = await Promise.all(APK_APPS.map(async (app) => {
        try {
            return { app, data: await apiRequest(`/api/app/version?app=${app.id}`), missing: false };
        } catch (err) {
            if (err?.status === 404) {
                // APK not deployed on this server — an expected deployment
                // state, not a failure (ticket 393): render a neutral disabled row
                // and stay quiet instead of logging an error per open.
                return { app, data: null, missing: true };
            }
            logError(`Settings: version for ${app.id} unavailable`, err?.detail || err?.message);
            return { app, data: null, missing: false };
        }
    }));
    if (!isCurrent()) return;

    tbody.innerHTML = results.map(({ app, data, missing }) => {
        let version;
        if (data) {
            version = `<span class="ui-tag is-ok">v${escapeHtml(data.version_name || '?')} · code ${escapeHtml(String(data.version_code ?? '?'))}</span>`;
        } else if (missing) {
            version = '<span class="ui-tag" title="No APK is deployed on this server — build and publish it to enable downloads">Not deployed</span>';
        } else {
            version = '<span class="ui-tag is-warn">Unavailable</span>';
        }
        const link = data
            ? `<a class="ui-btn small" data-testid="${escapeAttr(app.linkTestId)}"
                    href="${escapeAttr(_withToken(data.url || `/api/app/download?app=${app.id}`))}">${uiIcon('download', ICON_SIZES.sm)} Download</a>`
            : `<span class="ui-btn small" aria-disabled="true" data-testid="${escapeAttr(app.linkTestId)}"${missing ? ' title="No APK is deployed on this server"' : ''}>${uiIcon('download', ICON_SIZES.sm)} Download</span>`;
        return `<tr>
            <td>${uiIcon(app.icon, ICON_SIZES.md)} ${escapeHtml(app.label)}</td>
            <td>${version}</td>
            <td class="actions">${link}</td>
        </tr>`;
    }).join('');
}

async function _fillExtension(isCurrent) {
    const link = shell.view.querySelector('[data-testid="extension-download"]');
    const tag = shell.view.querySelector('[data-testid="extension-version"]');
    const hint = shell.view.querySelector('[data-testid="extension-hint"]');
    if (!link || !tag) return;

    // Prefer a zip deployed on this server (works offline and shows its exact
    // version, same contract as the APK rows); fall back to the public GitHub
    // release asset when the NAS has none.
    const [local, update] = await Promise.all([
        apiRequest('/api/app/version?app=extension').catch(() => null),
        apiRequest('/api/system/update').catch((err) => {
            logError('Settings: update info unavailable for the extension link', err?.detail || err?.message);
            return null;
        }),
    ]);
    if (!isCurrent()) return;

    if (local?.version_name) {
        tag.className = 'ui-tag is-ok';
        tag.textContent = `v${local.version_name}`;
        link.href = _withToken(local.url || '/api/app/download?app=extension');
        link.title = `Download EthOS NAS Downloader v${local.version_name} from this server`;
        link.hidden = false;
        return;
    }

    if (update?.extension_download_url) {
        tag.className = 'ui-tag is-info';
        tag.textContent = 'Latest';
        link.href = update.extension_download_url;
        link.title = 'Download the latest EthOS NAS Downloader release from GitHub';
        link.hidden = false;
        return;
    }

    tag.className = 'ui-tag is-warn';
    tag.textContent = 'Unavailable';
    if (hint) {
        hint.textContent = 'No extension package is reachable — check the NAS connection, or copy '
            + 'ethos-nas-downloader-<version>.zip into apks/extension/.';
    }
}

async function _applyUpdate() {
    const latest = (await apiRequest('/api/system/update').catch((err) => {
        logError('Settings: could not read the target version', err?.detail || err?.message);
        return {};
    })).latest || {};
    const target = `v${latest.version || '?'}${latest.git_sha ? ` · ${latest.git_sha}` : ''}`;
    const ok = await showConfirm(
        'Update EthOS NAS',
        `Install ${target} now?\n\nA data snapshot is taken first, the service restarts and this page reloads. `
        + 'If the new version does not come up, the previous version is restored automatically.',
    );
    if (!ok) return;

    try {
        await apiRequest('/api/system/update', { method: 'POST' });
    } catch (err) {
        logError('Settings: update could not start', err?.detail || err?.message);
        showAlert('Update failed to start', err?.detail || err?.message || 'Unknown error');
        return;
    }

    const task = startTask({
        appId: 'system',
        title: 'Updating EthOS NAS',
        detail: 'starting the helper…',
        percent: null,
        testIdPrefix: 'sys-update',
    });
    const stepPct = { fetch: 10, apply: 30, deps: 55, restart: 75, verify: 90, done: 100 };

    const tick = async () => {
        let state;
        try {
            state = await apiRequest('/api/system/update/status');
        } catch (err) {
            logError('Settings: update status lost during restart', err?.detail || err?.message);
            task.update({ percent: 95, detail: 'service restarting…' });
            showRestartOverlay();
            return;
        }
        const job = state.job || {};
        const result = state.result || {};
        // `stale` means the helper is gone but its job file still said
        // "running" (it died before writing a result). Polling that forever was
        // the "update spins, no progress" bug — treat it as a failure.
        if (job.status === 'running' && state.stale !== true) {
            task.update({ percent: stepPct[job.step] ?? 20, detail: `${job.step}${job.detail ? ` — ${job.detail}` : ''}` });
            setTimeout(tick, 2000);
            return;
        }
        const finalStatus = result.status || job.status;
        const finalDetail = result.detail || job.detail || finalStatus;
        if (finalStatus === 'ok' || finalStatus === 'up_to_date') {
            task.finish('done', { percent: 100, detail: finalDetail });
            showRestartOverlay();
        } else if (finalStatus === 'rolled_back' || finalStatus === 'failed') {
            task.finish('failed', { percent: 100, detail: finalDetail });
            showAlert('Update failed', finalDetail || 'The previous version was restored.');
        } else {
            setTimeout(tick, 2000);
        }
    };
    setTimeout(tick, 1500);
}

// ════════════════════════════════════════════════════════════════════════════
// System — Ubuntu OS package updates
// ════════════════════════════════════════════════════════════════════════════

const OS_TABLE_ROWS = 40;

// One background watch per job. Settings re-renders (and the navToken bump that
// comes with them) must reuse the running task row — starting a second watcher
// used to add an identical “Updating Ubuntu” row on every visit to System.
const _osWatches = new Map();

function _beginWatch(key, makeTask) {
    if (_osWatches.has(key)) return null;
    const watch = { task: makeTask(), timer: null };
    _osWatches.set(key, watch);
    return watch;
}

function _endWatch(key, watch) {
    if (watch.timer) clearTimeout(watch.timer);
    watch.timer = null;
    if (_osWatches.get(key) === watch) _osWatches.delete(key);
}

// Refresh the System cards after a job only when the user is still looking at
// them; the task row itself lives in the global panel.
function _refreshSystemIfVisible() {
    if (shell?.active === 'system' && shell.root.isConnected) renderSection('system');
}

async function renderSystem(isCurrent) {
    const isAdmin = _isAdmin();
    const [data, applyState, imageData] = await Promise.all([
        apiRequest('/api/system/os-update').catch((err) => {
            logError('Settings: OS update status unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/system/os-update/status').catch((err) => {
            logError('Settings: OS update job unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/system/os-image').catch((err) => {
            logError('Settings: OS image status unavailable', err?.detail || err?.message);
            return null;
        }),
    ]);
    if (!isCurrent()) return;

    const os = data?.os || {};
    const packages = Array.isArray(data?.packages) ? data.packages : [];
    const count = Number(data?.update_count) || 0;
    const security = Number(data?.security_count) || 0;
    const checked = data?.checked_at_iso ? `last checked ${_relTime(data.checked_at_iso)}` : 'never checked';
    let statusText = 'Loading update status…';
    let tone = '';
    if (!data) {
        statusText = 'OS update status is unavailable — check the Logs app.';
        tone = 'error';
    } else if (data.enabled === false) {
        statusText = 'OS update checks are disabled on this server (ETHOS_OS_UPDATE_ENABLED=0).';
    } else if (!data.helper) {
        statusText = 'The privileged helper is not installed. Run “sudo bash setup_scripts/setup_service.sh” once on the server.';
        tone = 'warn';
    } else if (data.error) {
        statusText = `Check failed — ${data.error}${data.attempted_at_iso ? ` (${_relTime(data.attempted_at_iso)})` : ''}`;
        tone = 'error';
    } else if (count > 0) {
        statusText = `${count} package update${count === 1 ? '' : 's'} available`
            + `${security ? ` · ${security} security` : ''} — ${checked}`;
        tone = 'warn';
    } else if (data.checked_at) {
        statusText = `Ubuntu is up to date — ${checked}`;
    } else {
        statusText = 'Not checked yet — run a check to ask the Ubuntu archive.';
    }

    const auto = data?.auto_upgrades || 'unknown';
    const autoTag = auto === 'enabled'
        ? '<span class="ui-tag is-ok">enabled</span>'
        : (auto === 'disabled' ? '<span class="ui-tag">disabled</span>' : '<span class="ui-tag is-info">unknown</span>');
    const reboot = data?.reboot_required === true;
    const rebootNames = Array.isArray(data?.reboot_packages) ? data.reboot_packages : [];
    const keptBack = Number(data?.kept_back) || 0;
    const canApply = isAdmin && data?.helper === true && data?.enabled !== false && count > 0;

    const imageIdentity = imageData?.identity || {};
    const imageLatest = imageData?.latest || null;
    const imageDownload = imageData?.download || {};
    const imageInstall = imageData?.install || {};
    const imageRootfs = imageLatest?.rootfs || {};
    const imageAb = imageData?.ab_supported === true;
    const imageReady = imageData?.downloaded?.ready === true;
    const imageAvailable = imageData?.update_available === true;
    const imageSlot = imageData?.slots?.active || '';
    const imageSlotInfo = (imageData?.slots?.slots || {})[imageSlot] || {};
    const imageStaged = imageInstall.result?.status === 'ok';
    const imageBusy = imageDownload.status === 'downloading' || imageInstall.running === true;
    const imageSize = Number(imageRootfs.size_bytes) || 0;
    let imageStatus = 'Loading EthOS OS status…';
    let imageTone = '';
    if (!imageData) {
        imageStatus = 'EthOS OS image status is unavailable — check the Logs app.';
        imageTone = 'error';
    } else if (imageData.enabled === false) {
        imageStatus = 'OS image checks are disabled (ETHOS_OS_IMAGE_ENABLED=0).';
    } else if (!imageAb) {
        imageStatus = 'This server uses the single-slot layout. Reflash with an A/B image to update the OS in place.';
        imageTone = 'warn';
    } else if (imageData.error) {
        imageStatus = `Image check failed — ${imageData.error}`;
        imageTone = 'error';
    } else if (!imageData.helper) {
        imageStatus = 'The privileged image helper is not installed — run "sudo bash setup_scripts/setup_service.sh" once.';
        imageTone = 'warn';
    } else if (imageStaged) {
        imageStatus = `EthOS OS ${escapeHtml(imageInstall.result.version || '')} is staged in slot ${(imageInstall.result.slot || '').toUpperCase()} — reboot to apply.`;
        imageTone = 'warn';
    } else if (imageAvailable && imageLatest) {
        imageStatus = `EthOS OS ${imageLatest.version} is available${imageReady ? ' · downloaded' : ''} — ${imageData.checked_at_iso ? _relTime(imageData.checked_at_iso) : 'not checked'}`;
        imageTone = 'warn';
    } else if (imageData.checked_at) {
        imageStatus = `EthOS OS is up to date — ${_relTime(imageData.checked_at_iso)}`;
    } else {
        imageStatus = 'Not checked yet.';
    }

    const tableRows = packages.slice(0, OS_TABLE_ROWS).map((pkg) => `<tr>
            <td>${escapeHtml(pkg.name)}${pkg.security ? ' <span class="ui-tag is-warn">security</span>' : ''}</td>
            <td class="path">${escapeHtml(pkg.from || '—')}</td>
            <td class="path">${escapeHtml(pkg.to || '—')}</td>
            <td class="path">${escapeHtml(pkg.origin || '')}</td>
        </tr>`).join('');
    const more = packages.length > OS_TABLE_ROWS
        ? `<p class="ui-muted">and ${packages.length - OS_TABLE_ROWS} more package(s)…</p>` : '';

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-os-image-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('disk', ICON_SIZES.md)} EthOS OS <span class="ui-tag" data-testid="settings-os-image-version">${escapeHtml(imageIdentity.version || 'unknown')}</span></h2>
                    <p class="ui-muted${imageTone ? ` ${imageTone}` : ''}" data-testid="settings-os-image-status">${escapeHtml(imageStatus)}</p>
                </div>
                <div class="ui-row">
                    ${isAdmin
                        ? `<button class="ui-btn small" data-action="os-image-check" data-testid="settings-os-image-check">${uiIcon('refresh', ICON_SIZES.sm)} Check</button>
                           <button class="ui-btn small" data-action="os-image-download" data-testid="settings-os-image-download" ${imageAb && imageAvailable && !imageReady && !imageBusy ? '' : 'hidden'}>${uiIcon('download', ICON_SIZES.sm)} Download</button>
                           <button class="ui-btn small primary" data-action="os-image-install" data-testid="settings-os-image-install" ${imageAb && imageReady && !imageBusy && !imageStaged ? '' : 'hidden'}>${uiIcon('disk', ICON_SIZES.sm)} Install to standby</button>
                           <button class="ui-btn small danger" data-action="os-image-reboot" data-testid="settings-os-image-reboot" ${imageStaged ? '' : 'hidden'}>${uiIcon('refresh', ICON_SIZES.sm)} Reboot to apply</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-list">
                <div class="ui-list-row"><span class="ui-tag is-info">slot</span><span class="ui-list-row-main">${imageAb
                    ? `running from slot ${escapeHtml((imageSlot || '?').toUpperCase())}${imageSlotInfo.status ? ` · ${escapeHtml(imageSlotInfo.status)}` : ''}`
                    : 'single-slot layout (no standby partition)'}</span></div>
                ${imageLatest
                    ? `<div class="ui-list-row"><span class="ui-tag is-info">image</span><span class="ui-list-row-main">${escapeHtml(imageLatest.version)}${imageSize ? ` · ${formatBytes(imageSize)} compressed` : ''}${imageLatest.notes ? ` — ${escapeHtml(imageLatest.notes)}` : ''}</span></div>`
                    : ''}
                ${imageData?.slots?.last_result?.status
                    ? `<div class="ui-list-row"><span class="ui-tag ${imageData.slots.last_result.status === 'rolled_back' ? 'is-warn' : 'is-ok'}">last</span><span class="ui-list-row-main">${escapeHtml(imageData.slots.last_result.status)}${imageData.slots.last_result.at ? ` · ${_relTime(imageData.slots.last_result.at)}` : ''}</span></div>`
                    : ''}
            </div>
        </section>

        <section class="ui-panel" data-testid="settings-system-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('download', ICON_SIZES.md)} Ubuntu <span class="ui-tag" data-testid="settings-os-version">${escapeHtml(os.pretty || 'Linux')}</span></h2>
                    <p class="ui-muted${tone ? ` ${tone}` : ''}" data-testid="settings-os-status">${escapeHtml(statusText)}</p>
                </div>
                <div class="ui-row">
                    ${isAdmin
                        ? `<button class="ui-btn small" data-action="os-check" data-testid="settings-os-check">${uiIcon('refresh', ICON_SIZES.sm)} Check for updates</button>
                           <button class="ui-btn small primary" data-action="os-apply" data-testid="settings-os-apply" ${canApply ? '' : 'hidden'}>${uiIcon('download', ICON_SIZES.sm)} Install updates</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-list">
                <div class="ui-list-row"><span class="ui-tag is-info">kernel</span><span class="ui-list-row-main">${escapeHtml(os.kernel || 'unknown')}${os.ethos_os ? ` · EthOS OS ${escapeHtml(os.ethos_os)}` : ''}</span></div>
                <div class="ui-list-row"><span class="ui-tag is-info">auto</span><span class="ui-list-row-main">${autoTag} unattended-upgrades installs security packages in the background when enabled — this page installs everything that is left</span></div>
                ${keptBack > 0
                    ? `<div class="ui-list-row"><span class="ui-tag is-warn">held</span><span class="ui-list-row-main">${keptBack} package(s) kept back by apt (phased updates or dependency changes)</span></div>`
                    : ''}
            </div>
        </section>

        ${packages.length
            ? `<section class="ui-panel">
                    <div class="ui-toolbar">
                        <div>
                            <h2>${uiIcon('download', ICON_SIZES.md)} Available updates</h2>
                            <p class="ui-muted">${count} package(s)${security ? ` · ${security} security` : ''} · apt installs them without removing anything</p>
                        </div>
                        <span class="ui-tag">apt</span>
                    </div>
                    <div class="ui-panel-body ui-table-wrap">
                        <table class="ui-table" data-testid="settings-os-table">
                            <thead><tr><th>Package</th><th>Installed</th><th>Available</th><th>Origin</th></tr></thead>
                            <tbody>${tableRows}</tbody>
                        </table>
                        ${more}
                    </div>
                </section>`
            : ''}

        ${reboot
            ? `<section class="ui-panel" data-testid="settings-os-reboot-card">
                    <div class="ui-toolbar">
                        <div>
                            <h2>${uiIcon('alert', ICON_SIZES.md)} Reboot required</h2>
                            <p class="ui-muted">Ubuntu installed updates that need a restart${rebootNames.length ? ` (${escapeHtml(rebootNames.join(', '))})` : ''}. Nothing restarts on its own.</p>
                        </div>
                        ${isAdmin
                            ? `<button class="ui-btn danger" data-action="os-reboot" data-testid="settings-os-reboot">${uiIcon('refresh', ICON_SIZES.sm)} Restart now</button>`
                            : '<span class="ui-tag">Admin required</span>'}
                    </div>
                </section>`
            : ''}`;

    shell.view.querySelector('[data-action="os-check"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/system/os-update/check', { method: 'POST' });
        } catch (err) {
            logError('Settings: OS update check failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Update check failed', message: err?.detail || err?.message || 'Unknown error' });
        }
        renderSection('system');
    });

    shell.view.querySelector('[data-action="os-apply"]')?.addEventListener('click', () => { _applyOsUpdate(count, security); });
    shell.view.querySelector('[data-action="os-reboot"]')?.addEventListener('click', () => { _rebootServer(); });

    shell.view.querySelector('[data-action="os-image-check"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/system/os-image/check', { method: 'POST' });
        } catch (err) {
            logError('Settings: OS image check failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Image check failed', message: err?.detail || err?.message || 'Unknown error' });
        }
        renderSection('system');
    });
    shell.view.querySelector('[data-action="os-image-download"]')?.addEventListener('click', async () => {
        try {
            await apiRequest('/api/system/os-image/download', { method: 'POST' });
        } catch (err) {
            logError('Settings: OS image download failed to start', err?.detail || err?.message);
            showAlert('Download failed', err?.detail || err?.message || 'Unknown error');
            return;
        }
        _watchOsImageDownload();
    });
    shell.view.querySelector('[data-action="os-image-install"]')?.addEventListener('click', () => { _installOsImage(); });
    shell.view.querySelector('[data-action="os-image-reboot"]')?.addEventListener('click', () => { _rebootServer(); });

    if (imageDownload.status === 'downloading') _watchOsImageDownload();
    if (imageInstall.running) _watchOsImageInstall();

    if (applyState?.running) {
        logInfo('Settings: reattaching to a running OS update', applyState?.job?.step || 'running');
        _watchOsUpdate();
    }

    const systemText = data ? `${count} package update(s) · ${auto} auto updates` : 'OS update status unavailable';
    if (data && !data.error && data.helper) shell.setStatus(systemText, 'ok');
    else degradeSection(systemText);
}

async function _installOsImage() {
    const ok = await showConfirm(
        'Install EthOS OS image',
        'Write the downloaded image into the standby slot now?\n\n'
        + 'The current system keeps running; nothing is removed and the data partition is never touched. '
        + 'The switch happens only after a reboot, and the previous slot stays available for automatic rollback.',
    );
    if (!ok) return;
    try {
        await apiRequest('/api/system/os-image/install', { method: 'POST' });
    } catch (err) {
        logError('Settings: OS image install failed to start', err?.detail || err?.message);
        showAlert('Install failed', err?.detail || err?.message || 'Unknown error');
        return;
    }
    _watchOsImageInstall();
}

function _watchOsImageDownload() {
    const watch = _beginWatch('os-image-download', () => startTask({
        appId: 'system', title: 'Downloading EthOS OS', detail: 'starting the download…',
        percent: null, testIdPrefix: 'os-image-download',
    }));
    if (!watch) return;
    const { task } = watch;
    const tick = async () => {
        let state;
        try {
            state = await apiRequest('/api/system/os-image');
        } catch (err) {
            logError('Settings: OS image download status lost', err?.detail || err?.message);
            watch.timer = setTimeout(tick, 3000);
            return;
        }
        const download = state?.download || {};
        if (download.status === 'downloading') {
            const total = Number(download.bytes_total) || 0;
            const done = Number(download.bytes_done) || 0;
            task.update({
                percent: Number.isFinite(Number(download.percent)) ? Number(download.percent) : null,
                detail: total ? `${formatBytes(done)} of ${formatBytes(total)}` : 'downloading…',
            });
            watch.timer = setTimeout(tick, 1500);
            return;
        }
        if (download.status === 'downloaded') {
            _endWatch('os-image-download', watch);
            task.finish('done', { percent: 100, detail: 'image verified and ready' });
            _refreshSystemIfVisible();
        } else if (download.status === 'failed') {
            _endWatch('os-image-download', watch);
            task.finish('failed', { percent: 100, detail: download.detail || 'download failed' });
            showAlert('Download failed', download.detail || 'The image could not be downloaded.');
            _refreshSystemIfVisible();
        } else {
            watch.timer = setTimeout(tick, 2000);
        }
    };
    watch.timer = setTimeout(tick, 1000);
}

function _watchOsImageInstall() {
    const watch = _beginWatch('os-image-install', () => startTask({
        appId: 'system', title: 'Installing EthOS OS to standby',
        detail: 'writing the standby slot…', percent: null, testIdPrefix: 'os-image-install',
    }));
    if (!watch) return;
    const { task } = watch;
    const tick = async () => {
        let state;
        try {
            state = await apiRequest('/api/system/os-image/status');
        } catch (err) {
            logError('Settings: OS image install status lost', err?.detail || err?.message);
            watch.timer = setTimeout(tick, 3000);
            return;
        }
        const install = state?.install || {};
        if (install.running) {
            const job = install.job || {};
            task.update({ percent: Number.isFinite(Number(job.percent)) ? Number(job.percent) : null,
                          detail: `${job.step || 'writing'}${job.detail ? ` — ${job.detail}` : ''}` });
            watch.timer = setTimeout(tick, 2000);
            return;
        }
        const result = install.result || {};
        if (result.status === 'ok') {
            _endWatch('os-image-install', watch);
            task.finish('done', { percent: 100, detail: result.detail || 'staged' });
            notify({ kind: 'warning', title: 'Reboot to apply', message: result.detail || 'Reboot to boot the new slot.' });
            _refreshSystemIfVisible();
        } else if (result.status === 'failed') {
            _endWatch('os-image-install', watch);
            task.finish('failed', { percent: 100, detail: result.detail || 'install failed' });
            showAlert('OS image install failed', result.detail || 'The helper reported a failure.');
            _refreshSystemIfVisible();
        } else {
            watch.timer = setTimeout(tick, 2000);
        }
    };
    watch.timer = setTimeout(tick, 1000);
}

async function _applyOsUpdate(count, security) {
    const ok = await showConfirm(
        'Install Ubuntu updates',
        `Install ${count} package update${count === 1 ? '' : 's'}${security ? ` (${security} security)` : ''} now?\n\n`
        + 'apt installs the upgrades without removing packages and the NAS keeps running, but services may be '
        + 'restarted. A reboot can be required afterwards — nothing restarts on its own.',
    );
    if (!ok) return;

    try {
        await apiRequest('/api/system/os-update', { method: 'POST' });
    } catch (err) {
        logError('Settings: OS update could not start', err?.detail || err?.message);
        showAlert('Could not start the update', err?.detail || err?.message || 'Unknown error');
        return;
    }

    _watchOsUpdate();
}

function _watchOsUpdate() {
    const watch = _beginWatch('os-update', () => startTask({
        appId: 'system',
        title: 'Updating Ubuntu',
        detail: 'starting the helper…',
        percent: null,
        testIdPrefix: 'os-update',
    }));
    // Already watching (Settings re-render, revisit, another window) — reuse
    // the row instead of stacking a duplicate.
    if (!watch) return;
    const { task } = watch;

    const tick = async () => {
        let state;
        try {
            state = await apiRequest('/api/system/os-update/status');
        } catch (err) {
            logError('Settings: OS update status lost', err?.detail || err?.message);
            watch.timer = setTimeout(tick, 3000);
            return;
        }
        const job = state?.job || {};
        if (job.status === 'running' || job.status === 'queued') {
            const percent = Number.isFinite(Number(job.percent)) ? Number(job.percent) : null;
            const detail = `${job.step || 'working'}`
                + `${job.upgraded ? ` · ${job.upgraded} upgraded` : ''}`
                + `${job.detail ? ` — ${job.detail}` : ''}`;
            task.update({ percent, detail });
            watch.timer = setTimeout(tick, 2000);
            return;
        }
        const result = state?.result || {};
        if (result.status === 'ok') {
            _endWatch('os-update', watch);
            task.finish('done', { percent: 100, detail: result.detail || 'updates installed' });
            notify({
                kind: result.reboot_required ? 'warning' : 'success',
                title: result.reboot_required ? 'Reboot required' : 'Ubuntu updated',
                message: result.reboot_required
                    ? 'Updates need a restart — open Settings → System.'
                    : (result.detail || 'All updates installed'),
            });
            _refreshSystemIfVisible();
        } else if (result.status === 'up_to_date') {
            _endWatch('os-update', watch);
            task.finish('done', { percent: 100, detail: result.detail || 'already up to date' });
            _refreshSystemIfVisible();
        } else if (result.status === 'failed') {
            _endWatch('os-update', watch);
            task.finish('failed', { percent: 100, detail: result.detail || 'update failed' });
            showAlert('Ubuntu update failed', result.detail || 'The helper reported a failure.');
            _refreshSystemIfVisible();
        } else {
            watch.timer = setTimeout(tick, 2000);
        }
    };
    watch.timer = setTimeout(tick, 1200);
}

async function _rebootServer() {
    const ok = await showConfirm('Reboot server',
        'Reboot the whole server now? This disconnects all users.', { danger: true });
    if (!ok) return;
    try {
        await apiRequest('/api/system/shutdown', { method: 'POST', body: { action: 'reboot', confirm: true } });
        notify({ kind: 'info', title: 'Reboot', message: 'The server is rebooting…' });
        showRestartOverlay({ title: 'Rebooting the server…', waitTimeout: 240, waitForDown: true });
    } catch (err) {
        logError('Settings: reboot failed', err?.detail || err?.message);
        showAlert('Reboot failed', err?.detail || err?.message || 'Could not reach the server');
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Maintenance
// ════════════════════════════════════════════════════════════════════════════

async function renderMaintenance(isCurrent) {
    const [usage, health, policy] = await Promise.all([
        apiRequest('/api/system/storage-usage').catch((err) => {
            logError('Settings: cache usage unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/health/status').catch((err) => {
            logError('Settings: health thresholds unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/system/retention/policy').catch((err) => {
            logError('Settings: retention policy unavailable', err?.detail || err?.message);
            return null;
        }),
    ]);
    if (!isCurrent()) return;

    const isAdmin = _isAdmin();
    const monitor = health?.monitor || {};
    const areas = Object.entries(usage?.areas || {})
        .sort((a, b) => (Number(b[1]?.bytes) || 0) - (Number(a[1]?.bytes) || 0));

    // Retention policy card body (ticket 155): admin gets an editable field, others a tag.
    // NOTE: no '#NNN' tokens here — the app-UI guard scans this whole file for hex colours.
    const retentionHint = policy?.source === 'env'
        ? `Currently the server-environment default (${Number(policy?.env_default) || 30} day(s)).`
        : 'Stored — survives restarts.';
    const retentionBody = isAdmin
        ? `<div class="ui-fields">
                ${_numberField('trashRetentionDays', 'Trash retention (days)', policy?.trash_retention_days ?? policy?.env_default, 1, 3650)}
            </div>
            <p class="ui-muted">${escapeHtml(retentionHint)}</p>
            <div class="ui-form-actions">
                <button class="ui-btn primary" data-testid="retention-save" data-action="retention-save">${uiIcon('check', ICON_SIZES.sm)} Save</button>
            </div>`
        : '<span class="ui-tag">Admin required</span>';

    const cacheRows = areas.length
        ? areas.map(([name, area]) => `<tr>
                <td>${escapeHtml(CACHE_LABELS[name] || name)}</td>
                <td class="num">${escapeHtml(formatBytes(area.bytes || 0))}</td>
                <td class="num">${Number(area.files) || 0}</td>
            </tr>`).join('')
        : `<tr><td colspan="3">${emptyState({ title: 'Nothing cached', hint: 'Caches and the recycle bin are empty.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-caches-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('disk', ICON_SIZES.md)} Caches &amp; recycle bin</h2>
                    <p class="ui-muted">${usage
                        ? `${escapeHtml(formatBytes(usage.total_bytes || 0))} in ${Number(usage.total_files) || 0} file(s) — swept automatically`
                        : 'Cache usage is unavailable.'}</p>
                </div>
                <div class="ui-row">
                    ${isAdmin
                        ? `<button class="ui-btn small" data-action="cache-sweep">${uiIcon('trash', ICON_SIZES.sm)} Clean now</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Area</th><th class="num">Size</th><th class="num">Files</th></tr></thead>
                    <tbody>${usage ? cacheRows : `<tr><td colspan="3">${emptyState({ title: 'Storage usage unavailable', hint: 'Check the Logs app for the backend error.' })}</td></tr>`}</tbody>
                </table>
            </div>
            <div class="ui-panel-body" data-testid="retention-policy-row">
                <p class="ui-muted">Recycle-bin items older than the retention below are removed automatically by the sweeper.</p>
                ${retentionBody}
            </div>
        </section>

        <section class="ui-panel" data-testid="health-config-row">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Health thresholds</h2>
                    <p class="ui-muted">Warnings are raised and cleared at these values. Cooldown suppresses repeats.</p>
                </div>
            </div>
            <div class="ui-panel-body">
                <div class="ui-fields">
                    ${_numberField('healthCfgWarn', 'Disk warn %', monitor.disk_warn_percent, 1, 100)}
                    ${_numberField('healthCfgRecover', 'Disk recover %', monitor.disk_recover_percent, 0, 100)}
                    ${_numberField('healthCfgMemWarn', 'Memory warn %', monitor.memory_warn_percent, 1, 100)}
                    ${_numberField('healthCfgMemRecover', 'Memory recover %', monitor.memory_recover_percent, 0, 100)}
                    ${_numberField('healthCfgTempWarn', 'Temperature warn °C', monitor.temp_warn_celsius, 40, 125)}
                    ${_numberField('healthCfgCooldown', 'Alert cooldown (s)', monitor.alert_cooldown_seconds, 60, 604800, 60)}
                    ${_numberField('healthCfgInterval', 'Check interval (s)', monitor.interval_seconds, 30, 86400, 30)}
                </div>
                <div class="ui-form-actions">
                    <button class="ui-btn" data-action="health-reset">${uiIcon('refresh', ICON_SIZES.sm)} Reset to defaults</button>
                    <button class="ui-btn primary" data-testid="health-cfg-save" data-action="health-save">${uiIcon('check', ICON_SIZES.sm)} Save</button>
                </div>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('alert', ICON_SIZES.md)} Danger zone</h2>
                    <p class="ui-muted">These actions interrupt everyone using the NAS. Settings stay saved.</p>
                </div>
                ${isAdmin ? '' : '<span class="ui-tag">Admin required</span>'}
            </div>
            <div class="ui-panel-body ui-row">
                <button class="ui-btn" data-action="restart" ${isAdmin ? '' : 'disabled'}>${uiIcon('refresh', ICON_SIZES.sm)} Restart application</button>
                <button class="ui-btn danger" data-action="reboot" ${isAdmin ? '' : 'disabled'}>${uiIcon('refresh', ICON_SIZES.sm)} Reboot server</button>
            </div>
        </section>`;

    shell.view.querySelector('[data-action="cache-sweep"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const summary = await apiRequest('/api/system/retention/sweep', { method: 'POST' });
            notify({
                kind: 'success',
                title: 'Caches cleaned',
                message: `Freed ${formatBytes(summary?.freed_bytes || 0)} (${summary?.removed_files || 0} item(s))`,
            });
            renderSection('maintenance');
        } catch (err) {
            logError('Settings: cache sweep failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Cleanup failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="retention-save"]')?.addEventListener('click', async (event) => {
        const input = document.getElementById('trashRetentionDays');
        const days = Number(input?.value);
        if (!Number.isFinite(days) || days < 1 || days > 3650) {
            notify({ kind: 'error', title: 'Invalid retention', message: 'Enter a whole number of days between 1 and 3650.' });
            return;
        }
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/system/retention/policy', { method: 'PUT', body: { trash_retention_days: days } });
            notify({ kind: 'success', title: 'Retention policy', message: `Trash items are kept for ${days} day(s)` });
            renderSection('maintenance');
        } catch (err) {
            logError('Settings: retention policy save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="health-save"]')?.addEventListener('click', async (event) => {
        const body = _healthConfigBody();
        if (!Object.keys(body).length) {
            notify({ kind: 'info', message: 'Nothing to save' });
            return;
        }
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/health/config', { method: 'PUT', body });
            notify({ kind: 'success', title: 'Health monitor', message: 'Thresholds saved' });
            renderSection('maintenance');
        } catch (err) {
            logError('Settings: health thresholds save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="health-reset"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/health/config', { method: 'DELETE' });
            notify({ kind: 'success', title: 'Health monitor', message: 'Reset to defaults' });
            renderSection('maintenance');
        } catch (err) {
            logError('Settings: health thresholds reset failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Reset failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="restart"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Restart EthOS NAS', 'Restart the web server? This page reconnects automatically.');
        if (!ok) return;
        try {
            await apiRequest('/api/system/restart', { method: 'POST' });
            showRestartOverlay();
        } catch (err) {
            logError('Settings: restart failed', err?.detail || err?.message);
            showAlert('Restart failed', err?.detail || err?.message || 'Could not reach the server');
        }
    });

    shell.view.querySelector('[data-action="reboot"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Reboot server', 'Reboot the entire server? This disconnects all users.', { danger: true });
        if (!ok) return;
        try {
            await apiRequest('/api/system/shutdown', { method: 'POST', body: { action: 'reboot', confirm: true } });
            notify({ kind: 'info', title: 'Reboot', message: 'The server is rebooting…' });
        } catch (err) {
            logError('Settings: reboot failed', err?.detail || err?.message);
            showAlert('Reboot failed', err?.detail || err?.message || 'Could not reach the server');
        }
    });

    const maintenanceText = `Caches are ${usage ? 'reported' : 'unavailable'} · thresholds ${health ? 'loaded' : 'unavailable'}`;
    if (usage && health) shell.setStatus(maintenanceText, 'ok');
    else degradeSection(maintenanceText);
}

// ════════════════════════════════════════════════════════════════════════════
// Power / Wake-on-LAN
// ════════════════════════════════════════════════════════════════════════════

const WOL_MAC_RE = /^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$/;
const WOL_SCHEDULE_RE = /^([01]\d|2[0-3]):[0-5]\d$/;

function _powerEntryRow(entry, isAdmin) {
    const sent = entry.last_sent_at ? escapeHtml(String(entry.last_sent_at).replace('T', ' ').slice(0, 16)) : '—';
    const resultTag = entry.last_result
        ? ` <span class="ui-tag" title="${escapeAttr(entry.last_result)}">${String(entry.last_result).startsWith('Magic packet sent') ? 'sent' : 'failed'}</span>`
        : '';
    const actions = isAdmin
        ? `<td class="num">
                <button class="ui-btn small" data-action="power-send" data-id="${escapeAttr(entry.id)}" data-testid="settings-power-send">${uiIcon('play', ICON_SIZES.sm)} Send now</button>
                <button class="ui-btn small" data-action="power-edit" data-id="${escapeAttr(entry.id)}" data-testid="settings-power-edit">${uiIcon('edit', ICON_SIZES.sm)} Edit</button>
                <button class="ui-btn small danger" data-action="power-delete" data-id="${escapeAttr(entry.id)}" data-testid="settings-power-delete">${uiIcon('trash', ICON_SIZES.sm)} Delete</button>
           </td>`
        : '';
    return `<tr>
        <td>${escapeHtml(entry.name || '—')}</td>
        <td><span class="ui-tag">Wake-on-LAN</span></td>
        <td class="num">${escapeHtml(entry.mac || '—')}</td>
        <td>${escapeHtml(entry.ip || '—')}</td>
        <td>${entry.schedule ? escapeHtml(entry.schedule) : '—'}</td>
        <td>${sent}${resultTag}</td>
        ${actions}
    </tr>`;
}

async function renderTasks(isCurrent) {
    let data = null;
    try {
        data = await apiRequest('/api/tasks');
    } catch (err) {
        logError('Settings: task registry unavailable', err?.detail || err?.message);
    }
    if (!isCurrent()) return;

    const tasks = Array.isArray(data?.tasks) ? data.tasks : [];
    const bodyRows = !data
        ? `<tr><td colspan="8">${emptyState({ title: 'Task registry unavailable', hint: 'Check the Logs app for the backend error.' })}</td></tr>`
        : tasks.length
            ? tasks.map((task) => _taskRow(task)).join('')
            : `<tr><td colspan="8">${emptyState({ title: 'No scheduled tasks', hint: 'Add a backup schedule or a cron job to see it here.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-tasks-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Task Scheduler</h2>
                    <p class="ui-muted">Backup schedules and EthOS-managed cron jobs in one place. Toggles persist across restarts; the existing schedulers keep firing them.</p>
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Task</th><th>Source</th><th>Schedule</th><th>Next run</th><th>Last result</th><th>Duration</th><th>Last run</th><th>State</th></tr></thead>
                    <tbody>${bodyRows}</tbody>
                </table>
            </div>
        </section>`;

    shell.view.querySelectorAll('[data-action="task-toggle"]').forEach((btn) => {
        btn.addEventListener('click', async () => { await _toggleTask(btn, isCurrent); });
    });

    if (!data) degradeSection('Task registry unavailable');
}

function _taskRow(task) {
    // Fresh backup schedules carry last_status="never" until their first run.
    const hasResult = task.last_result && task.last_result !== 'never';
    const result = !hasResult
        ? '<span class="ui-muted">never run</span>'
        : task.last_result === 'success'
            ? '<span class="ui-pill ok">success</span>'
            : `<span class="ui-pill error" title="${escapeAttr(task.detail || '')}">${escapeHtml(String(task.last_result))}</span>`;
    return `<tr data-testid="task-row-${escapeAttr(task.id)}">
        <td>${escapeHtml(task.name || task.id)}</td>
        <td><span class="ui-tag">${escapeHtml(task.source)}</span></td>
        <td class="mono">${escapeHtml(task.schedule || '—')}</td>
        <td>${task.next_run ? escapeHtml(_fmtDate(task.next_run)) : '<span class="ui-muted">—</span>'}</td>
        <td>${result}</td>
        <td>${_fmtDuration(task.duration_s)}</td>
        <td>${escapeHtml(_relTime(task.last_run_at))}</td>
        <td><button class="ui-btn small ${task.enabled ? '' : 'primary'}" data-action="task-toggle"
            data-id="${escapeAttr(task.id)}" data-enabled="${task.enabled ? 'true' : 'false'}"
            data-testid="task-toggle-${escapeAttr(task.id)}">${task.enabled ? 'Disable' : 'Enable'}</button></td>
    </tr>`;
}

async function _toggleTask(btn, isCurrent) {
    const id = btn.dataset.id;
    const enabled = btn.dataset.enabled !== 'true';
    btn.disabled = true;
    try {
        await apiRequest(`/api/tasks/${encodeURIComponent(id)}`, { method: 'PUT', body: { enabled } });
        logInfo(`Settings: task ${id} ${enabled ? 'enabled' : 'disabled'}`);
        if (isCurrent()) await renderTasks(isCurrent);
    } catch (err) {
        btn.disabled = false;
        logError('Settings: could not toggle the task', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Task toggle failed', message: err?.detail || err?.message || String(err) });
    }
}

async function renderPower(isCurrent) {
    const isAdmin = _isAdmin();
    let data = null;
    try {
        data = await apiRequest('/api/power/entries');
    } catch (err) {
        logError('Settings: power entries unavailable', err?.detail || err?.message);
    }
    // Auto-shutdown policy (ticket 181) — admin-only endpoint, so fetch it for admins only.
    let policyView = null;
    if (isAdmin) {
        try {
            policyView = await apiRequest('/api/system/shutdown-policy');
        } catch (err) {
            logError('Settings: shutdown policy unavailable', err?.detail || err?.message);
        }
    }
    if (!isCurrent()) return;

    const entries = Array.isArray(data?.items) ? data.items : [];
    const bodyRows = !data
        ? `<tr><td colspan="7">${emptyState({ title: 'Power entries unavailable', hint: 'Check the Logs app for the backend error.' })}</td></tr>`
        : entries.length
            ? entries.map((entry) => _powerEntryRow(entry, isAdmin)).join('')
            : `<tr><td colspan="7">${emptyState({ title: 'No power entries', hint: isAdmin ? 'Add a Wake-on-LAN entry to wake a machine on your network.' : 'An admin has not added any power entries yet.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-power-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Power &amp; Wake-on-LAN</h2>
                    <p class="ui-muted">Entries persist across restarts. "Send now" fires the magic packet immediately; a scheduled time is stored for a future trigger.</p>
                </div>
                <div class="ui-row">
                    ${isAdmin
                        ? `<button class="ui-btn small primary" data-action="power-add" data-testid="settings-power-add">${uiIcon('plus', ICON_SIZES.sm)} Add entry</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Name</th><th>Type</th><th>MAC</th><th>IP</th><th>Schedule</th><th>Last sent</th>${isAdmin ? '<th>Actions</th>' : ''}</tr></thead>
                    <tbody>${bodyRows}</tbody>
                </table>
            </div>
        </section>
        ${_shutdownPolicySection(policyView, isAdmin)}`;

    if (!isAdmin) return;
    shell.view.querySelector('[data-action="power-add"]')?.addEventListener('click', () => { _openPowerEditor(null); });
    shell.view.querySelectorAll('[data-action="power-send"]').forEach((btn) => {
        btn.addEventListener('click', async () => { await _sendPowerNow(btn.dataset.id, btn); });
    });
    shell.view.querySelectorAll('[data-action="power-edit"]').forEach((btn) => {
        btn.addEventListener('click', () => { _openPowerEditor(entries.find((item) => item.id === btn.dataset.id) || null); });
    });
    shell.view.querySelectorAll('[data-action="power-delete"]').forEach((btn) => {
        btn.addEventListener('click', async () => { await _deletePowerEntry(btn.dataset.id, entries); });
    });
    _wireShutdownPolicy(policyView);

    // Inline-catch degradation (ticket 256): keep the pill off "Ready" when a primary
    // endpoint failed and the card below already reports it.
    if (!data) degradeSection('Power entries unavailable');
    else if (isAdmin && !policyView) degradeSection('Shutdown policy unavailable');
}

// ── Auto-shutdown policy card (ticket 181) ─────────────────────────────────

function _shutdownPolicySection(policyView, isAdmin) {
    const policy = policyView?.policy || null;
    const lastEval = policyView?.last_evaluation;
    const lastText = !policy
        ? ''
        : lastEval
            ? `Last evaluation: ${escapeHtml(lastEval.triggered ? `TRIGGERED — would ${escapeHtml(String(lastEval.action || '?'))}` : 'no action')} (${escapeHtml((lastEval.reasons || []).join('; ') || 'n/a')}) at ${escapeHtml(String(lastEval.evaluated_at || ''))}`
            : 'Last evaluation: never — the checker records one every minute while the policy is enabled.';
    return `
        <section class="ui-panel" data-testid="settings-shutdown-policy-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Auto-shutdown policy</h2>
                    <p class="ui-muted">While the UPS discharges past these thresholds for the delay period, EthOS gracefully shuts down. Dry-run evaluates and reports without powering off.</p>
                </div>
                <div class="ui-row">
                    ${isAdmin && policy
                        ? `<button class="ui-btn small" data-action="shutdown-policy-test" data-testid="settings-shutdown-policy-test">${uiIcon('activity', ICON_SIZES.sm)} Test run</button>
                           <button class="ui-btn small primary" data-action="shutdown-policy-save" data-testid="settings-shutdown-policy-save">Save policy</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body">
                ${policy
                    ? `<div class="ui-row">
                            <label class="ui-field"><input type="checkbox" id="shutdownPolicyEnabled" data-testid="settings-shutdown-policy-enabled" aria-label="Policy enabled" ${policy.enabled ? 'checked' : ''}> Enabled</label>
                            <label class="ui-field"><input type="checkbox" id="shutdownPolicyDryRun" data-testid="settings-shutdown-policy-dryrun" aria-label="Dry-run mode" ${policy.dry_run ? 'checked' : ''}> Dry-run (never power off)</label>
                        </div>
                        <div class="ui-row">
                            ${_numberField('shutdownPolicyBattery', 'Battery threshold %', policy.battery_threshold_percent, 0, 100)}
                            ${_numberField('shutdownPolicyLoad', 'Load threshold % (empty = off)', policy.load_threshold_percent, 0, 100)}
                            ${_numberField('shutdownPolicyDelay', 'Delay (seconds)', policy.delay_seconds, 0, 3600)}
                        </div>
                        <div class="ui-field">
                            <label for="shutdownPolicyAction">Action</label>
                            <select class="ui-input" id="shutdownPolicyAction" aria-label="Shutdown action" data-testid="settings-shutdown-policy-action">
                                <option value="shutdown" ${policy.action === 'reboot' ? '' : 'selected'}>Shutdown</option>
                                <option value="reboot" ${policy.action === 'reboot' ? 'selected' : ''}>Reboot</option>
                            </select>
                        </div>
                        <p class="ui-muted" data-testid="settings-shutdown-policy-last">${lastText}</p>
                        <p class="ui-muted" data-testid="settings-shutdown-policy-result" hidden></p>`
                    : `<p class="ui-muted">${emptyState({ title: 'Shutdown policy unavailable', hint: isAdmin ? 'Check the Logs app for the backend error.' : 'An admin can configure the low-power auto-shutdown policy.' })}</p>`}
            </div>
        </section>`;
}

function _wireShutdownPolicy(policyView) {
    const policy = policyView?.policy || null;
    if (!policy) return;

    shell.view.querySelector('[data-action="shutdown-policy-save"]')?.addEventListener('click', async () => {
        const readNum = (id) => {
            const input = document.getElementById(id);
            if (!input || input.value === '') return null;
            const value = Number(input.value);
            return Number.isFinite(value) ? value : null;
        };
        const body = {
            enabled: Boolean(document.getElementById('shutdownPolicyEnabled')?.checked),
            dry_run: Boolean(document.getElementById('shutdownPolicyDryRun')?.checked),
            battery_threshold_percent: readNum('shutdownPolicyBattery'),
            load_threshold_percent: readNum('shutdownPolicyLoad'),
            delay_seconds: readNum('shutdownPolicyDelay'),
            action: document.getElementById('shutdownPolicyAction')?.value || 'shutdown',
        };
        try {
            await apiRequest('/api/system/shutdown-policy', { method: 'PUT', body });
            notify({ kind: 'success', title: 'Shutdown policy saved', message: 'The low-power auto-shutdown policy was updated.' });
            renderSection('power');
        } catch (err) {
            logError('Settings: shutdown policy save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Could not save the policy.' });
        }
    });

    shell.view.querySelector('[data-action="shutdown-policy-test"]')?.addEventListener('click', async () => {
        const result = shell.view.querySelector('[data-testid="settings-shutdown-policy-result"]');
        const btn = shell.view.querySelector('[data-action="shutdown-policy-test"]');
        if (btn) btn.disabled = true;
        try {
            const out = await apiRequest('/api/system/shutdown-policy/test', { method: 'POST', body: {} });
            const ev = out?.evaluation || {};
            if (result) {
                result.hidden = false;
                result.textContent = `Test run (dry-run, nothing executed): ${ev.triggered ? `would ${ev.action} the server` : 'no action would be taken'} — ${(ev.reasons || []).join('; ') || 'n/a'}`;
            }
        } catch (err) {
            logError('Settings: shutdown policy test failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Test run failed', message: err?.detail || err?.message || 'The request did not reach the server.' });
        } finally {
            if (btn?.isConnected) btn.disabled = false;
        }
    });
}

async function _openPowerEditor(entry) {
    const isEdit = Boolean(entry?.id);
    await showFormModal({
        title: isEdit ? `Edit power entry — ${entry.name}` : 'Add power entry',
        confirmLabel: isEdit ? 'Save changes' : 'Add entry',
        bodyHtml: `
            <div class="ui-field">
                <label>Name</label>
                <input class="ui-input" type="text" name="name" maxlength="64" value="${escapeAttr(entry?.name || '')}" placeholder="Living room PC" aria-label="Entry name" data-testid="settings-power-name-input">
            </div>
            <div class="ui-field">
                <label>MAC address</label>
                <input class="ui-input" type="text" name="mac" maxlength="29" value="${escapeAttr(entry?.mac || '')}" placeholder="AA:BB:CC:DD:EE:FF" aria-label="MAC address" data-testid="settings-power-mac-input">
            </div>
            <div class="ui-field">
                <label>IP address (optional)</label>
                <input class="ui-input" type="text" name="ip" maxlength="45" value="${escapeAttr(entry?.ip || '')}" placeholder="Directed-send fallback" aria-label="IP address, optional" data-testid="settings-power-ip-input">
            </div>
            <div class="ui-field">
                <label>Scheduled time HH:MM (optional)</label>
                <input class="ui-input" type="text" name="schedule" maxlength="5" value="${escapeAttr(entry?.schedule || '')}" placeholder="07:30" aria-label="Scheduled time, optional" data-testid="settings-power-schedule-input">
            </div>
            <div class="ui-field">
                <label><input type="checkbox" name="enabled" aria-label="Enabled" ${entry?.enabled === false ? '' : 'checked'}> Enabled</label>
            </div>
            <p class="ui-muted">The schedule is stored for a future trigger; "Send now" always fires immediately. WoL packets are UDP broadcasts, so delivery cannot be confirmed.</p>`,
        validate(values) {
            if (!String(values.name ?? '').trim()) return 'Give the entry a name.';
            if (!WOL_MAC_RE.test(String(values.mac ?? '').trim())) return 'MAC address must look like AA:BB:CC:DD:EE:FF.';
            const schedule = String(values.schedule ?? '').trim();
            if (schedule && !WOL_SCHEDULE_RE.test(schedule)) return 'Schedule must be HH:MM in 24-hour form.';
            return '';
        },
        async onSubmit(values, { setError }) {
            const body = {
                name: String(values.name ?? '').trim(),
                mac: String(values.mac ?? '').trim(),
                ip: String(values.ip ?? '').trim(),
                schedule: String(values.schedule ?? '').trim(),
                enabled: Boolean(values.enabled),
            };
            try {
                if (isEdit) {
                    await apiRequest(`/api/power/entries/${encodeURIComponent(entry.id)}`, { method: 'PATCH', body });
                } else {
                    await apiRequest('/api/power/entries', { method: 'POST', body });
                }
                renderSection('power');
            } catch (err) {
                logError('Settings: power entry save failed', err?.detail || err?.message);
                setError(err?.detail || err?.message || 'Could not save the entry.');
                return false;
            }
            return true;
        },
    });
}

async function _sendPowerNow(entryId, btn) {
    if (btn) btn.disabled = true;
    try {
        await apiRequest(`/api/power/entries/${encodeURIComponent(entryId)}/send`, { method: 'POST' });
        // Success and failure are both reported through the notification center
        // by the backend event — no bespoke toast here.
        renderSection('power');
    } catch (err) {
        logError('Settings: WoL send failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Wake-on-LAN failed', message: err?.detail || err?.message || 'The request did not reach the server.' });
    } finally {
        if (btn?.isConnected) btn.disabled = false;
    }
}

async function _deletePowerEntry(entryId, entries) {
    const entry = entries.find((item) => item.id === entryId);
    const ok = await showConfirm(
        'Delete power entry',
        `Remove "${entry?.name || entryId}"? This cannot be undone.`,
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/power/entries/${encodeURIComponent(entryId)}`, { method: 'DELETE' });
        renderSection('power');
    } catch (err) {
        logError('Settings: power entry delete failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete the entry.' });
    }
}

function _numberField(id, label, value, min, max, step = 1) {
    const text = value == null ? '' : escapeAttr(String(value));
    return `<div class="ui-field">
        <label for="${escapeAttr(id)}">${escapeHtml(label)}</label>
        <input class="ui-input" id="${escapeAttr(id)}" type="number" min="${min}" max="${max}" step="${step}" value="${text}">
    </div>`;
}

function _healthConfigBody() {
    const read = (id, field) => {
        const input = document.getElementById(id);
        if (!input || input.value === '') return null;
        const value = Number(input.value);
        return Number.isFinite(value) ? { [field]: value } : null;
    };
    const body = {};
    for (const part of [
        read('healthCfgWarn', 'disk_warn_percent'),
        read('healthCfgRecover', 'disk_recover_percent'),
        read('healthCfgMemWarn', 'memory_warn_percent'),
        read('healthCfgMemRecover', 'memory_recover_percent'),
        read('healthCfgTempWarn', 'temp_warn_celsius'),
        read('healthCfgCooldown', 'alert_cooldown_seconds'),
        read('healthCfgInterval', 'check_interval_seconds'),
    ]) {
        if (part) Object.assign(body, part);
    }
    return body;
}

// ════════════════════════════════════════════════════════════════════════════
// Users
// ════════════════════════════════════════════════════════════════════════════

async function renderUsers(isCurrent) {
    let data;
    try {
        data = await apiRequest('/api/users');
    } catch (err) {
        logError('Settings: user accounts unavailable', err?.detail || err?.message);
        if (!isCurrent()) return;
        shell.view.innerHTML = `
            <section class="ui-panel">
                <h2>${uiIcon('users', ICON_SIZES.md)} Accounts</h2>
                <div class="ui-panel-body">
                    <p class="ui-muted">Could not load accounts — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>
                </div>
            </section>`;
        degradeSection('Accounts unavailable', 'error');
        return;
    }
    if (!isCurrent()) return;

    const users = data.users || [];
    const me = _tokenInfo().username;
    const rows = users.length
        ? users.map((user) => _userRow(user, me)).join('')
        : `<tr><td colspan="8">${emptyState({ title: 'No accounts', hint: 'Create the first account with “Add user”.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('users', ICON_SIZES.md)} Accounts</h2>
                    <p class="ui-muted">${users.length} account${users.length === 1 ? '' : 's'} · Linux accounts authenticated through PAM</p>
                </div>
                <div class="ui-row">
                    <button class="ui-btn small" data-action="users-refresh" data-testid="settings-users-refresh">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                    <button class="ui-btn small primary" data-action="users-add" data-testid="settings-users-add">${uiIcon('plus', ICON_SIZES.sm)} Add user</button>
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table" data-testid="settings-users-table">
                    <thead><tr><th>User</th><th>Role</th><th>Status</th><th>Home</th><th>Samba</th><th>Last login</th><th>Quota</th><th>Actions</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        </section>

        <section class="ui-panel">
            <h2>${uiIcon('info', ICON_SIZES.md)} How accounts work</h2>
            <div class="ui-panel-body ui-list">
                <div class="ui-list-row"><span class="ui-tag is-info">linux</span><span class="ui-list-row-main">Every EthOS account is a Linux account. PAM authenticates it, its home directory is <code class="ui-code">/home/&lt;user&gt;</code>, and the same name is reused for Samba shares.</span></div>
                <div class="ui-list-row"><span class="ui-tag is-warn">roles</span><span class="ui-list-row-main"><code class="ui-code">admin</code> has full system access. <code class="ui-code">user</code> is limited to its own home plus <code class="ui-code">/mnt</code> and <code class="ui-code">/media</code>.</span></div>
                <div class="ui-list-row" data-testid="settings-users-helper-note"><span class="ui-tag is-warn">setup</span><span class="ui-list-row-main">On a server updated from an older release, run <code class="ui-code">sudo bash setup_scripts/setup_service.sh</code> once so the root-owned account helper is installed.</span></div>
            </div>
        </section>`;

    shell.view.querySelector('[data-action="users-add"]')?.addEventListener('click', () => _openCreateUser());
    shell.view.querySelector('[data-action="users-refresh"]')?.addEventListener('click', () => renderSection('users'));

    shell.view.querySelectorAll('[data-user-action]').forEach((button) => {
        button.addEventListener('click', () => {
            const user = users.find((item) => item.username === button.dataset.user);
            if (!user) return;
            const action = button.dataset.userAction;
            if (action === 'role') _openRoleEditor(user);
            else if (action === 'quota') _openQuotaEditor(user);
            else if (action === 'password') _openPasswordReset(user);
            else if (action === 'status') _toggleUserStatus(user);
            else if (action === 'samba') _openSambaPassword(user);
            else if (action === 'delete') _openDeleteUser(user);
        });
    });

    shell.setStatus(`${users.length} account(s)`, 'ok');
}

function _userRow(user, me) {
    const name = String(user.username || '');
    const isMe = name === me;
    const status = String(user.status || 'active');
    const statusTone = status === 'active' ? 'is-ok' : (status === 'deleted' ? 'is-bad' : 'is-warn');
    const roleTone = user.role === 'admin' ? 'is-warn' : 'is-info';
    const samba = user.samba === true
        ? '<span class="ui-tag is-ok">enabled</span>'
        : (user.samba === false ? '<span class="ui-tag">none</span>' : '<span class="ui-muted">n/a</span>');
    const home = user.home ? escapeHtml(user.home) : '<span class="ui-muted">no Linux account</span>';
    const disabled = status !== 'active';
    return `<tr data-testid="settings-users-row-${escapeAttr(name)}">
        <td>${uiIcon('users', ICON_SIZES.md)} ${escapeHtml(name)} ${isMe ? '<span class="ui-tag is-info">you</span>' : ''}</td>
        <td><span class="ui-tag ${roleTone}">${escapeHtml(user.role || 'user')}</span></td>
        <td><span class="ui-tag ${statusTone}">${escapeHtml(status)}</span></td>
        <td class="path">${home}</td>
        <td>${samba}</td>
        <td>${user.last_login ? escapeHtml(_fmtDate(user.last_login)) : '<span class="ui-muted">never</span>'}</td>
        <td class="num" data-testid="settings-users-quota-${escapeAttr(name)}">${quotaCell(user)}</td>
        <td class="ui-row">
            ${isMe ? '' : `<button class="ui-btn small" data-user-action="role" data-user="${escapeAttr(name)}" data-testid="settings-users-role-${escapeAttr(name)}">Role</button>`}
            <button class="ui-btn small" data-user-action="quota" data-user="${escapeAttr(name)}" data-testid="settings-users-quota-edit-${escapeAttr(name)}">Quota</button>
            <button class="ui-btn small" data-user-action="password" data-user="${escapeAttr(name)}" data-testid="settings-users-password-${escapeAttr(name)}">Password</button>
            ${isMe ? '' : `<button class="ui-btn small" data-user-action="status" data-user="${escapeAttr(name)}" data-testid="settings-users-status-${escapeAttr(name)}">${disabled ? 'Enable' : 'Disable'}</button>`}
            <button class="ui-btn small" data-user-action="samba" data-user="${escapeAttr(name)}" data-testid="settings-users-samba-${escapeAttr(name)}">Samba</button>
            ${isMe ? '' : `<button class="ui-btn small danger" data-user-action="delete" data-user="${escapeAttr(name)}" data-testid="settings-users-delete-${escapeAttr(name)}">Delete</button>`}
        </td>
    </tr>`;
}

function quotaCell(user) {
    const quota = Number(user.quota_bytes) || 0;
    return quota > 0
        ? `<span class="ui-tag is-info" title="Storage limit for this account">${escapeHtml(formatBytes(quota))}</span>`
        : '<span class="ui-muted">unlimited</span>';
}

async function _openQuotaEditor(user) {
    const currentGb = (Number(user.quota_bytes) || 0) / (1024 ** 3);
    await showFormModal({
        title: `Storage quota — ${user.username}`,
        confirmLabel: 'Save quota',
        bodyHtml: `
            <div class="ui-field">
                <label>Quota (GiB)</label>
                <input class="ui-input" type="number" name="gib" min="0" step="0.5" value="${currentGb ? Number(currentGb.toFixed(2)) : ''}" placeholder="0 = unlimited" aria-label="Storage quota in GiB" data-testid="settings-users-quota-input">
            </div>
            <p class="ui-muted">0 leaves the account unlimited. The limit covers the home directory and the recycle bin; uploads, copies and chunked writes beyond it are refused.</p>`,
        validate(values) {
            const raw = String(values.gib ?? '').trim();
            if (raw === '') return '';
            const gib = Number(raw);
            if (!Number.isFinite(gib) || gib < 0) return 'Enter a non-negative number of GiB.';
            if (gib > 1024 * 1024) return 'That quota is larger than 1 PiB.';
            return '';
        },
        async onSubmit(values, { setError }) {
            const raw = String(values.gib ?? '').trim();
            const gib = raw === '' ? 0 : Number(raw);
            try {
                await apiRequest(`/api/users/${encodeURIComponent(user.username)}`, {
                    method: 'PATCH', body: { quota_bytes: Math.round(gib * 1024 ** 3) },
                });
                notify({ kind: 'success', title: 'Quota updated', message: gib > 0 ? `${user.username} is limited to ${gib} GiB` : `${user.username} is unlimited again` });
                renderSection('users');
            } catch (err) {
                logError('Settings: quota update failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

function _passwordFieldsHtml() {
    return `
        <div class="ui-field full"><label>Password</label>
            <input class="ui-input" type="password" name="password" autocomplete="new-password" aria-label="Password" data-testid="settings-users-password-input"></div>
        <div class="ui-field full"><label>Confirm password</label>
            <input class="ui-input" type="password" name="confirm" autocomplete="new-password" aria-label="Confirm password" data-testid="settings-users-password-confirm"></div>`;
}

function _passwordProblem(values) {
    const password = String(values.password || '');
    if (password.length < 10) return 'Use at least 10 characters.';
    if (password !== values.confirm) return 'The passwords do not match.';
    if (password.trim() !== password) return 'Do not start or end the password with whitespace.';
    if (password.includes(':')) return 'The password must not contain a colon.';
    if (!/[A-Za-z]/.test(password) || !/[^A-Za-z]/.test(password)) {
        return 'Mix letters with digits or symbols — one character class is not enough.';
    }
    return '';
}

function _usernameProblem(value) {
    const name = String(value || '').trim();
    if (!/^[a-z_][a-z0-9_-]{0,31}$/.test(name)) {
        return 'Use lowercase letters, digits, - and _ (max 32 characters).';
    }
    if (name.endsWith('-')) return 'The username must not end with "-".';
    return '';
}

function _userError(err) {
    return err?.detail || err?.message || 'The operation failed.';
}

async function _openCreateUser() {
    await showFormModal({
        title: 'Add user',
        width: '520px',
        confirmLabel: 'Create user',
        bodyHtml: `
            <div class="ui-fields">
                <div class="ui-field full"><label>Username</label>
                    <input class="ui-input" name="username" autocomplete="off" aria-label="Username" data-testid="settings-users-username" autofocus></div>
                <div class="ui-field"><label>Role</label>
                    <select class="ui-select" name="role" aria-label="Role" data-testid="settings-users-role-select">
                        <option value="user">User</option>
                        <option value="admin">Admin</option>
                    </select></div>
                <div class="ui-field"><label>Home directory</label>
                    <input class="ui-input" readonly disabled aria-label="Home directory (fixed)" value="/home/username"></div>
                ${_passwordFieldsHtml()}
                <label class="ui-check full"><input type="checkbox" name="samba" checked aria-label="Also set the Samba password"> Also set the Samba password</label>
            </div>`,
        validate(values) {
            return _usernameProblem(values.username) || _passwordProblem(values);
        },
        async onSubmit(values, { setError }) {
            try {
                const result = await apiRequest('/api/users', {
                    method: 'POST',
                    body: {
                        username: String(values.username || '').trim(),
                        password: values.password,
                        role: values.role,
                        samba_password: values.samba ? values.password : '',
                    },
                });
                if (result?.samba_error) {
                    notify({ kind: 'warning', title: 'Samba password', message: result.samba_error });
                } else {
                    notify({ kind: 'success', title: 'Account created', message: String(values.username || '').trim() });
                }
                renderSection('users');
            } catch (err) {
                logError('Settings: create user failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

async function _openRoleEditor(user) {
    const options = ['user', 'admin'].map((role) => (
        `<option value="${role}"${user.role === role ? ' selected' : ''}>${role[0].toUpperCase() + role.slice(1)}</option>`
    )).join('');
    await showFormModal({
        title: `Role — ${user.username}`,
        confirmLabel: 'Save role',
        bodyHtml: `
            <div class="ui-field">
                <label>Role</label>
                <select class="ui-select" name="role" aria-label="Role" data-testid="settings-users-role-editor">${options}</select>
            </div>
            <p class="ui-muted">Admins have full system access. Users are limited to their home plus /mnt and /media.</p>`,
        async onSubmit(values, { setError }) {
            try {
                await apiRequest(`/api/users/${encodeURIComponent(user.username)}`, {
                    method: 'PATCH', body: { role: values.role },
                });
                notify({ kind: 'success', title: 'Role updated', message: `${user.username} is now ${values.role}` });
                renderSection('users');
            } catch (err) {
                logError('Settings: role update failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

async function _openPasswordReset(user) {
    await showFormModal({
        title: `Reset password — ${user.username}`,
        confirmLabel: 'Set password',
        bodyHtml: `<div class="ui-fields">${_passwordFieldsHtml()}</div>
            <p class="ui-muted">The new password is written directly to the Linux account.</p>`,
        validate(values) { return _passwordProblem(values); },
        async onSubmit(values, { setError }) {
            try {
                await apiRequest(`/api/users/${encodeURIComponent(user.username)}/password`, {
                    method: 'POST', body: { password: values.password },
                });
                notify({ kind: 'success', title: 'Password set', message: user.username });
            } catch (err) {
                logError('Settings: password reset failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

async function _toggleUserStatus(user) {
    const disabling = String(user.status || 'active') === 'active';
    const ok = await showConfirm(
        disabling ? 'Disable account' : 'Enable account',
        disabling
            ? `${user.username} will not be able to sign in (web, SSH or Samba). Its files stay untouched.`
            : `${user.username} will be able to sign in again.`,
        { danger: disabling },
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/users/${encodeURIComponent(user.username)}`, {
            method: 'PATCH', body: { status: disabling ? 'disabled' : 'active' },
        });
        notify({ kind: 'success', title: disabling ? 'Account disabled' : 'Account enabled', message: user.username });
        renderSection('users');
    } catch (err) {
        logError('Settings: status update failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Status update failed', message: _userError(err) });
    }
}

async function _openSambaPassword(user) {
    await showFormModal({
        title: `Samba password — ${user.username}`,
        confirmLabel: 'Set Samba password',
        bodyHtml: `<div class="ui-fields">${_passwordFieldsHtml()}</div>
            <p class="ui-muted">Creates or updates only the Samba credentials for this Linux account.</p>`,
        validate(values) { return _passwordProblem(values); },
        async onSubmit(values, { setError }) {
            try {
                await apiRequest(`/api/shares/accounts/${encodeURIComponent(user.username)}/password`, {
                    method: 'PUT', body: { password: values.password },
                });
                notify({ kind: 'success', title: 'Samba password set', message: user.username });
                renderSection('users');
            } catch (err) {
                logError('Settings: Samba password failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

async function _openDeleteUser(user) {
    await showFormModal({
        title: `Delete ${user.username}`,
        confirmLabel: 'Delete account',
        danger: true,
        bodyHtml: `
            <p class="ui-muted">This removes the Linux account and its Samba credentials. Signing in stops immediately.</p>
            <div class="ui-list ui-panel-body">
                <label class="ui-check"><input type="checkbox" name="remove_home" aria-label="Delete the home directory as well"> Delete the home directory as well</label>
                <label class="ui-check"><input type="checkbox" name="remove_ethos_state" checked aria-label="Delete this account's EthOS data"> Delete this account's EthOS data (libraries, trash, wallpaper, favorites, share links)</label>
            </div>`,
        async onSubmit(values, { setError }) {
            const query = `?remove_home=${values.remove_home ? 'true' : 'false'}`
                + `&remove_ethos_state=${values.remove_ethos_state ? 'true' : 'false'}`;
            try {
                const result = await apiRequest(`/api/users/${encodeURIComponent(user.username)}${query}`, {
                    method: 'DELETE',
                });
                if (result?.samba_error) {
                    notify({ kind: 'warning', title: 'Samba credentials', message: result.samba_error });
                } else {
                    notify({ kind: 'success', title: 'Account deleted', message: user.username });
                }
                renderSection('users');
            } catch (err) {
                logError('Settings: account deletion failed', err?.detail || err?.message);
                setError(_userError(err));
                return false;
            }
            return true;
        },
    });
}

// ════════════════════════════════════════════════════════════════════════════
// Security
// ════════════════════════════════════════════════════════════════════════════

async function renderSecurity(isCurrent) {
    const session = _tokenInfo();
    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel">
                <h2>${uiIcon('lock', ICON_SIZES.md)} Session</h2>
                <div class="ui-panel-body">
                    ${_kv([
                        ['Authenticated', `<span class="ui-tag ${session.valid ? 'is-ok' : 'is-bad'}">${session.valid ? 'Yes' : 'No'}</span>`],
                        ['User', escapeHtml(session.username)],
                        ['Role', escapeHtml(session.role)],
                        ['Token expires', escapeHtml(session.expires)],
                    ])}
                </div>
            </section>

            <section class="ui-panel">
                <h2>${uiIcon('phone', ICON_SIZES.md)} API keys</h2>
                <div class="ui-panel-body" data-testid="api-key-card">
                    <p class="ui-muted">Loading…</p>
                </div>
            </section>

            <section class="ui-panel">
                <h2>${uiIcon('lock', ICON_SIZES.md)} Two-factor authentication</h2>
                <div class="ui-panel-body" data-testid="totp-card">
                    <p class="ui-muted">Loading…</p>
                </div>
            </section>

            <section class="ui-panel">
                <h2>${uiIcon('users', ICON_SIZES.md)} Active sessions</h2>
                <div class="ui-panel-body" data-testid="sessions-card">
                    <p class="ui-muted">Loading…</p>
                </div>
            </section>
        </div>

        <section class="ui-panel">
            <h2>${uiIcon('alert', ICON_SIZES.md)} Security notes</h2>
            <div class="ui-panel-body ui-list">
                <div class="ui-list-row"><span class="ui-tag is-warn">secret</span><span class="ui-list-row-main">Set <code class="ui-code">ETHOS_JWT_SECRET</code> to a strong random value in production.</span></div>
                <div class="ui-list-row"><span class="ui-tag is-info">cors</span><span class="ui-list-row-main">Restrict origins with <code class="ui-code">ETHOS_CORS_ORIGINS</code>.</span></div>
                <div class="ui-list-row"><span class="ui-tag is-info">tls</span><span class="ui-list-row-main">Never expose the NAS to the public internet without TLS.</span></div>
                <div class="ui-list-row"><span class="ui-tag is-ok">paths</span><span class="ui-list-row-main">File operations are validated by <code class="ui-code">path_scope.sanitize()</code>.</span></div>
            </div>
        </section>`;

    await _fillApiKey(isCurrent);
    await _fillTotp(isCurrent);
    await _fillSessions(isCurrent);
    shell.setStatus(`Signed in as ${session.username}`, session.valid ? 'ok' : 'warn');
}

// ════════════════════════════════════════════════════════════════════════════
// Active sessions (issue 187)
// ════════════════════════════════════════════════════════════════════════════

/** Short human label for a stored User-Agent ("Firefox · Linux"). */
function _deviceLabel(ua) {
    const s = String(ua || '');
    if (!s) return 'Unknown device';
    let browser = '';
    if (/Edg\//.test(s)) browser = 'Edge';
    else if (/OPR\//.test(s)) browser = 'Opera';
    else if (/Firefox\//.test(s)) browser = 'Firefox';
    else if (/Chrome\//.test(s)) browser = 'Chrome';
    else if (/Safari\//.test(s) && /Version\//.test(s)) browser = 'Safari';
    let os = '';
    if (/Windows/.test(s)) os = 'Windows';
    else if (/Android/.test(s)) os = 'Android';
    else if (/iPhone|iPad|iPod/.test(s)) os = 'iOS';
    else if (/Mac OS X|Macintosh/.test(s)) os = 'macOS';
    else if (/Linux/.test(s)) os = 'Linux';
    return [browser, os].filter(Boolean).join(' · ') || s.slice(0, 40);
}

/** Relative "last seen" text for an ISO timestamp. */
function _formatSeen(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 90) return 'just now';
    if (diff < 3600) return `${Math.max(1, Math.round(diff / 60))} min ago`;
    if (diff < 86400) return `${Math.round(diff / 3600)} h ago`;
    return d.toLocaleDateString();
}

function _sessionRow(s) {
    const label = _deviceLabel(s.device);
    const seen = _formatSeen(s.last_seen || s.created_at);
    const action = `<button class="ui-btn small danger" data-action="session-revoke" data-session-id="${escapeAttr(s.id || '')}" data-current="${s.current ? '1' : ''}">${uiIcon('trash', ICON_SIZES.sm)} Revoke</button>`;
    return `<div class="ui-list-row" data-testid="session-row">
        <span class="ui-tag ${s.current ? 'is-ok' : 'is-info'}">${s.current ? 'This device' : 'Session'}</span>
        <span class="ui-list-row-main">${escapeHtml(label)}${seen ? ` <span class="ui-muted">· last seen ${escapeHtml(seen)}</span>` : ''}${s.ip ? ` <span class="ui-muted mono">${escapeHtml(s.ip)}</span>` : ''}</span>
        ${action}
    </div>`;
}

async function _fillSessions(isCurrent) {
    const card = shell.view.querySelector('[data-testid="sessions-card"]');
    if (!card) return;

    let data;
    try {
        data = await apiRequest('/api/auth/sessions');
    } catch (err) {
        logError('Settings: sessions unavailable', err?.detail || err?.message);
        if (isCurrent()) card.innerHTML = `<p class="ui-muted">Could not load the sessions — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>`;
        return;
    }
    if (!isCurrent()) return;

    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    card.innerHTML = `
        <p class="ui-muted">Devices signed in with your account. Revoking a session ends it immediately —
            that device must sign in again. Changing your password or rotating the API key still revokes
            everything at once.</p>
        <div class="ui-list" data-testid="sessions-list">
            ${sessions.length ? sessions.map(_sessionRow).join('') : '<p class="ui-muted">No active sessions recorded.</p>'}
        </div>`;

    card.querySelectorAll('[data-action="session-revoke"]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const id = btn.getAttribute('data-session-id') || '';
            const wasCurrent = btn.getAttribute('data-current') === '1';
            const ok = await showConfirm('Revoke session',
                wasCurrent
                    ? 'This is the session you are using right now. It ends immediately and you will be signed out.'
                    : 'That device stops working immediately and must sign in again.',
                { danger: true });
            if (!ok) return;
            try {
                await apiRequest(`/api/auth/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' });
                notify({ kind: 'success', title: 'Sessions', message: 'Session revoked' });
                if (wasCurrent) {
                    // Our own JWT is dead server-side — sign out like the topbar logout does.
                    notifySessionEnd();
                    localStorage.removeItem('token');
                    localStorage.removeItem('user');
                    const overlay = document.getElementById('loginOverlay');
                    if (overlay) overlay.style.display = 'flex';
                    return;
                }
                renderSection('security');
            } catch (err) {
                logError('Settings: session revocation failed', err?.detail || err?.message);
                showAlert('Revoke failed', err?.detail || err?.message || 'Unknown error');
            }
        });
    });
}

// ════════════════════════════════════════════════════════════════════════════
// TOTP two-factor enrollment (issue 188)
// ════════════════════════════════════════════════════════════════════════════

async function _fillTotp(isCurrent) {
    const card = shell.view.querySelector('[data-testid="totp-card"]');
    if (!card) return;

    let data;
    try {
        data = await apiRequest('/api/auth/totp/status');
    } catch (err) {
        logError('Settings: TOTP status unavailable', err?.detail || err?.message);
        if (isCurrent()) card.innerHTML = `<p class="ui-muted">Could not load the 2FA state — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>`;
        return;
    }
    if (!isCurrent()) return;

    const enabled = Boolean(data.enabled);
    card.innerHTML = `
        <p class="ui-muted">TOTP second factor (RFC 6238) for password sign-in.
            With it enabled, <code class="ui-code">POST /api/auth/login</code> also requires a current
            code from your authenticator app — or one of the single-use recovery codes.</p>
        <div class="ui-list-row" data-testid="totp-status-row">
            <span class="ui-tag ${enabled ? 'is-ok' : 'is-bad'}">${enabled ? 'Enabled' : 'Disabled'}</span>
            <span class="ui-list-row-main">${enabled ? `${Number(data.recovery_remaining) || 0} recovery code(s) left` : 'No second factor configured'}</span>
            ${enabled
                ? `<button class="ui-btn small danger" data-action="totp-disable">${uiIcon('trash', ICON_SIZES.sm)} Disable…</button>`
                : `<button class="ui-btn small" data-action="totp-start">${uiIcon('plus', ICON_SIZES.sm)} Enable…</button>`}
        </div>
        <div data-testid="totp-enroll"></div>`;

    card.querySelector('[data-action="totp-start"]')?.addEventListener('click', () => _totpEnrollFlow(card));
    card.querySelector('[data-action="totp-disable"]')?.addEventListener('click', () => _totpDisableFlow());
}

async function _totpEnrollFlow(card) {
    const box = card.querySelector('[data-testid="totp-enroll"]');
    if (!box) return;
    let material;
    try {
        material = await apiRequest('/api/auth/totp/enroll', { method: 'POST' });
    } catch (err) {
        logError('Settings: TOTP enrollment start failed', err?.detail || err?.message);
        showAlert('Enable 2FA failed', err?.detail || err?.message || 'Unknown error');
        return;
    }
    box.innerHTML = `
        <div class="ui-qr-box" data-testid="totp-qr">${material.qr_svg || ''}</div>
        <p class="ui-muted">Scan with any authenticator app, or enter the secret manually:
            <span class="ui-code mono" data-testid="totp-secret">${escapeHtml(material.secret || '')}</span></p>
        <div class="ui-row ui-panel-body">
            <input class="ui-input" data-testid="totp-code" inputmode="numeric" maxlength="6" placeholder="6-digit code from the app" aria-label="TOTP code">
            <button class="ui-btn small" data-action="totp-confirm">${uiIcon('lock', ICON_SIZES.sm)} Confirm &amp; enable</button>
        </div>
        <p class="ui-muted" data-testid="totp-enroll-error"></p>`;

    const codeInput = box.querySelector('[data-testid="totp-code"]');
    const errEl = box.querySelector('[data-testid="totp-enroll-error"]');
    const confirm = async () => {
        const code = (codeInput?.value || '').trim();
        if (!code) { if (errEl) errEl.textContent = 'Enter the 6-digit code from your authenticator app.'; return; }
        try {
            const result = await apiRequest('/api/auth/totp/enable', { method: 'POST', body: { code } });
            notify({ kind: 'success', title: 'Two-factor enabled', message: 'Save the recovery codes — each works exactly once' });
            _totpRecoveryPanel(box, result);
        } catch (err) {
            logError('Settings: TOTP confirmation failed', err?.detail || err?.message);
            if (errEl) errEl.textContent = err?.detail || err?.message || 'Confirmation failed';
        }
    };
    box.querySelector('[data-action="totp-confirm"]')?.addEventListener('click', confirm);
    codeInput?.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); confirm(); } });
    codeInput?.focus();
}

function _totpRecoveryPanel(box, result) {
    const codes = Array.isArray(result.recovery_codes) ? result.recovery_codes : [];
    box.innerHTML = `
        <p class="ui-muted"><strong>Recovery codes</strong> — shown once, each usable exactly once
            (e.g. when your phone is lost):</p>
        <div class="ui-list" data-testid="totp-recovery">
            ${codes.map((c) => `<div class="ui-list-row"><span class="ui-list-row-main mono">${escapeHtml(c)}</span></div>`).join('')}
        </div>
        <div class="ui-row ui-panel-body">
            <button class="ui-btn small" data-action="totp-copy-recovery">${uiIcon('edit', ICON_SIZES.sm)} Copy all</button>
        </div>`;
    box.querySelector('[data-action="totp-copy-recovery"]')?.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(codes.join('\n'));
            notify({ kind: 'success', message: 'Recovery codes copied to the clipboard' });
        } catch (err) {
            logError('Settings: clipboard copy failed', err?.message || String(err));
            showAlert('Could not copy', 'Select the codes and copy them manually.');
        }
    });
    // Flip the status row in place — a full renderSection() here would destroy
    // the once-panel before the user can copy the recovery codes.
    const card = box.closest('[data-testid="totp-card"]');
    const statusRow = card?.querySelector('[data-testid="totp-status-row"]');
    if (statusRow) {
        statusRow.innerHTML = `<span class="ui-tag is-ok">Enabled</span>
            <span class="ui-list-row-main">${codes.length} recovery code(s) left — save them now</span>`;
    }
}

async function _totpDisableFlow() {
    await showFormModal({
        title: 'Disable two-factor authentication',
        confirmLabel: 'Disable 2FA',
        danger: true,
        bodyHtml: `
            <p class="ui-muted">Confirm your password to remove the TOTP secret and all recovery
                codes. Password sign-in will work without a second factor again.</p>
            <div class="ui-fields"><div class="ui-field full"><label>Password</label>
                <input class="ui-input" type="password" name="password" autocomplete="current-password" aria-label="Password"></div></div>`,
        validate(values) { return values.password ? '' : 'Enter your password'; },
        async onSubmit(values, { setError }) {
            try {
                await apiRequest('/api/auth/totp/disable', { method: 'POST', body: { password: values.password } });
                notify({ kind: 'success', title: 'Two-factor', message: 'TOTP disabled' });
                renderSection('security');
            } catch (err) {
                logError('Settings: TOTP disable failed', err?.detail || err?.message);
                setError(err?.detail || err?.message || 'Unknown error');
                return false;
            }
            return true;
        },
    });
}

function _apiKeyRow(key) {
    const revoked = Boolean(key.revoked_at);
    const hint = key.key_hint ? ` <span class="ui-muted mono">${escapeHtml(key.key_hint)}</span>` : '';
    const created = key.created_at ? escapeHtml(String(key.created_at).slice(0, 10)) : '';
    const action = revoked
        ? `<span class="ui-muted">revoked</span>`
        : `<button class="ui-btn small danger" data-action="api-revoke" data-key-id="${escapeAttr(key.id || '')}">${uiIcon('trash', ICON_SIZES.sm)} Revoke</button>`;
    return `<div class="ui-list-row" data-testid="api-key-row">
        <span class="ui-tag ${revoked ? 'is-bad' : 'is-ok'}">${revoked ? 'Revoked' : 'Active'}</span>
        <span class="ui-list-row-main">${escapeHtml(key.name || 'API key')}${hint}${created ? ` <span class="ui-muted">· ${created}</span>` : ''}</span>
        ${action}
    </div>`;
}

async function _fillApiKey(isCurrent) {
    const card = shell.view.querySelector('[data-testid="api-key-card"]');
    if (!card) return;

    let data;
    try {
        data = await apiRequest('/api/auth/keys');
    } catch (err) {
        logError('Settings: API keys unavailable', err?.detail || err?.message);
        if (isCurrent()) card.innerHTML = `<p class="ui-muted">Could not load the API keys — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>`;
        return;
    }
    if (!isCurrent()) return;

    const keys = Array.isArray(data.keys) ? data.keys : [];
    card.innerHTML = `
        <p class="ui-muted">Named API keys for the EthOS Photos/Moments Android apps
            (Settings → Server → API key). A key value is shown <strong>once</strong>, at creation.
            The Music phone app at <code class="ui-code">/music</code> signs in with your normal
            NAS login, so it needs no key.</p>
        <div class="ui-list" data-testid="api-keys-list">
            ${keys.length ? keys.map(_apiKeyRow).join('') : '<p class="ui-muted">No API keys yet — create one below.</p>'}
        </div>
        <div class="ui-row ui-panel-body">
            <input class="ui-input" data-testid="api-key-name" maxlength="64" placeholder="Key name (e.g. Phone)" aria-label="API key name">
            <button class="ui-btn small" data-action="api-create">${uiIcon('plus', ICON_SIZES.sm)} Create key</button>
        </div>
        <div data-testid="api-key-new"></div>`;

    const nameInput = card.querySelector('[data-testid="api-key-name"]');
    const newBox = card.querySelector('[data-testid="api-key-new"]');

    card.querySelector('[data-action="api-create"]')?.addEventListener('click', async () => {
        const name = (nameInput?.value || '').trim();
        try {
            const created = await apiRequest('/api/auth/keys', { method: 'POST', body: { name } });
            notify({ kind: 'success', title: 'API key', message: `Key “${created.name}” created — copy it now` });
            if (newBox) {
                newBox.innerHTML = `
                    <div class="ui-list-row"><span class="ui-tag is-warn">secret</span>
                        <span class="ui-list-row-main mono" data-testid="api-key-once">${escapeHtml(created.api_key || '')}</span></div>
                    <p class="ui-muted">Copy it now — this value is not shown again.</p>
                    <div class="ui-row ui-panel-body">
                        <button class="ui-btn small" data-action="api-copy-new">${uiIcon('edit', ICON_SIZES.sm)} Copy</button>
                    </div>`;
                newBox.querySelector('[data-action="api-copy-new"]')?.addEventListener('click', async () => {
                    try {
                        await navigator.clipboard.writeText(created.api_key || '');
                        notify({ kind: 'success', message: 'API key copied to the clipboard' });
                    } catch (err) {
                        logError('Settings: clipboard copy failed', err?.message || String(err));
                        showAlert('Could not copy', 'Select the key and copy it manually.');
                    }
                });
            }
            if (nameInput) nameInput.value = '';
            // Refresh the list so the new key appears (without losing the once-panel).
            const refreshed = await apiRequest('/api/auth/keys').catch(() => null);
            const listEl = card.querySelector('[data-testid="api-keys-list"]');
            if (listEl && refreshed && Array.isArray(refreshed.keys)) {
                listEl.innerHTML = refreshed.keys.length ? refreshed.keys.map(_apiKeyRow).join('')
                    : '<p class="ui-muted">No API keys yet — create one below.</p>';
                _wireRevokeButtons(card);
            }
        } catch (err) {
            logError('Settings: API key creation failed', err?.detail || err?.message);
            showAlert('Create key failed', err?.detail || err?.message || 'Unknown error');
        }
    });

    _wireRevokeButtons(card);
}

function _wireRevokeButtons(card) {
    card.querySelectorAll('[data-action="api-revoke"]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const keyId = btn.getAttribute('data-key-id') || '';
            const ok = await showConfirm('Revoke API key',
                'The key stops working immediately. Clients using it will get 401.', { danger: true });
            if (!ok) return;
            try {
                await apiRequest(`/api/auth/keys/${encodeURIComponent(keyId)}/revoke`, { method: 'POST' });
                notify({ kind: 'success', title: 'API key', message: 'Key revoked' });
                renderSection('security');
            } catch (err) {
                logError('Settings: API key revocation failed', err?.detail || err?.message);
                showAlert('Revoke failed', err?.detail || err?.message || 'Unknown error');
            }
        });
    });
}

function _tokenInfo() {
    const token = localStorage.getItem('token') || '';
    const fallback = { valid: false, username: '—', role: '—', expires: '—' };
    if (!token) return fallback;
    try {
        const payload = JSON.parse(atob(token.split('.')[1] || ''));
        return {
            valid: true,
            username: payload.username || '—',
            role: payload.role || 'user',
            expires: payload.exp ? new Date(payload.exp * 1000).toLocaleString() : '—',
        };
    } catch (err) {
        logError('Settings: could not decode the session token', err?.message || String(err));
        return fallback;
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Packages
// ════════════════════════════════════════════════════════════════════════════

async function renderPackagesConfig(isCurrent) {
    const admin = _isAdmin();
    const data = admin
        ? await apiRequest('/api/packages/settings').catch((err) => {
            logError('Settings: package defaults unavailable', err?.detail || err?.message);
            return null;
        })
        : null;
    if (!isCurrent()) return;

    const current = data?.data_root || '';
    const fallback = data?.default_data_root || '';
    const custom = Boolean(data?.custom);
    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel">
                <h2>${uiIcon('folder', ICON_SIZES.md)} Default data folder</h2>
                <p class="ui-muted">Used for <strong>new</strong> installs of packages that keep data in Docker
                (Grafana, databases, …). Installed packages keep the folder recorded at install — change it
                per package in Package Center → Installed → Settings.</p>
                <div class="ui-panel-body ui-list">
                    <div class="ui-field">
                        <label class="ui-label" for="pkg-data-root">Folder for new package data</label>
                        <div class="ui-row ui-row-stretch">
                            <input class="ui-input ui-grow" id="pkg-data-root" type="text" data-testid="pkg-data-root"
                                   value="${escapeAttr(custom ? current : '')}" placeholder="${escapeAttr(fallback)}"
                                   spellcheck="false" autocomplete="off">
                            <button type="button" class="ui-btn small" data-action="pkg-data-browse" data-testid="pkg-data-browse">${uiIcon('folder', ICON_SIZES.sm)} Choose…</button>
                        </div>
                        <span class="ui-muted ui-hint">Pick any folder under /home, /mnt or /media, or type a path. Leave empty for the built-in location.</span>
                    </div>
                    <div class="ui-row">
                        <button class="ui-btn small primary" data-action="pkg-data-save" data-testid="pkg-data-save"${admin ? '' : ' disabled'}>${uiIcon('check', ICON_SIZES.sm)} Save</button>
                        <button class="ui-btn small" data-action="pkg-data-reset" data-testid="pkg-data-reset"${admin && custom ? '' : ' disabled'}>Reset to default</button>
                    </div>
                    <p class="ui-muted ui-note">Current default: <span class="mono">${escapeHtml(current || '—')}</span>${custom ? '' : ' (built-in)'}${data?.default_data_root ? ` · built-in: <span class="mono">${escapeHtml(data.default_data_root)}</span>` : ''}</p>
                </div>
            </section>
            <section class="ui-panel">
                <h2>${uiIcon('info', ICON_SIZES.md)} How it works</h2>
                <p class="ui-muted">Every folder is a normal directory: it shows up in Files, can live on a data
                disk and is included in backups you make of that location. Changing the default never moves data —
                existing packages keep the folder they were installed with.</p>
                <p class="ui-muted">A package that runs as a fixed user (for example Grafana as uid 472) gets a POSIX
                ACL on its folder, so it can write there without the folder being world-writable.</p>
                ${admin ? '' : '<span class="ui-tag">Admin required</span>'}
            </section>
        </div>`;

    const save = async (value) => {
        try {
            const result = await apiRequest('/api/packages/settings', {
                method: 'PUT',
                body: { data_root: value },
            });
            notify({ kind: 'success', message: result.custom
                ? `Default package data folder: ${result.data_root}`
                : 'Default package data folder reset to the built-in location' });
            renderSection('packages');
        } catch (err) {
            logError('Settings: could not save the package data folder', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Could not save', message: err?.detail || err?.message || 'Unknown error' });
        }
    };
    shell.view.querySelector('[data-action="pkg-data-save"]')?.addEventListener('click', () => {
        const input = shell.view.querySelector('[data-testid="pkg-data-root"]');
        save(input?.value?.trim() || '');
    });
    shell.view.querySelector('[data-action="pkg-data-browse"]')?.addEventListener('click', async () => {
        const input = shell.view.querySelector('[data-testid="pkg-data-root"]');
        const picked = await pickFolder({
            title: 'Default folder for package data',
            startPath: input?.value?.trim() || '/mnt',
            roots: ['/home', '/mnt', '/media'],
        });
        if (picked && input) input.value = picked;
    });
    shell.view.querySelector('[data-action="pkg-data-reset"]')?.addEventListener('click', () => save(''));
    shell.setStatus(custom ? `Custom default: ${current}` : 'Built-in default folder', 'ok');
}

// ════════════════════════════════════════════════════════════════════════════
// Appearance
// ════════════════════════════════════════════════════════════════════════════

async function renderAppearance(isCurrent) {
    let current = DEFAULT_WALLPAPER;
    let hasCustom = false;
    try {
        const data = await apiRequest('/api/appearance/wallpaper');
        current = data?.wallpaper || DEFAULT_WALLPAPER;
        hasCustom = Boolean(data?.has_custom);
    } catch (err) {
        // 404 means "never saved" for older installs — keep the local default.
        if (err?.status !== 404) logError('Settings: wallpaper preference unavailable', err?.detail || err?.message);
    }
    if (!isCurrent()) return;

    const tiles = WALLPAPER_IDS.map((id) => `
        <button type="button" class="ui-wp-tile${current === id ? ' is-active' : ''}" data-wp="${escapeAttr(id)}"
                aria-pressed="${current === id ? 'true' : 'false'}">
            <span class="ui-wp-art wallpaper-${escapeAttr(id)}"></span>
            <span class="ui-wp-label">${escapeHtml(id[0].toUpperCase() + id.slice(1))}</span>
        </button>`).join('');

    const variant = getShellVariant();
    const VARIANT_LABELS = { auto: 'Auto (cards on phones)', cards: 'Card grid', windows: 'Classic windows' };
    const variantChips = SHELL_VARIANTS.map((v) => `
        <button type="button" class="ui-chip${variant === v ? ' is-active' : ''}" data-shell-variant="${escapeAttr(v)}"
                data-testid="shell-variant-${escapeAttr(v)}" aria-pressed="${variant === v ? 'true' : 'false'}">${VARIANT_LABELS[v] || escapeHtml(v)}</button>`).join('');

    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel">
                <h2>${uiIcon('phone', ICON_SIZES.md)} Small-screen shell</h2>
                <p class="ui-muted">How apps open on this device. Auto uses the card grid below 768 px and classic windows above it.</p>
                <div class="ui-panel-body ui-row" data-testid="shell-variant-row">${variantChips}</div>
            </section>

            <section class="ui-panel">
                <h2>${uiIcon('palette', ICON_SIZES.md)} Built-in wallpapers</h2>
                <p class="ui-muted">Saved per user — each account keeps its own background.</p>
                <div class="ui-panel-body ui-wp-grid">${tiles}</div>
            </section>

            <section class="ui-panel">
                <h2>${uiIcon('plus', ICON_SIZES.md)} Custom image</h2>
                <p class="ui-muted">JPEG, PNG or WebP · up to 8 MB.</p>
                <div class="ui-panel-body ui-row">
                    <div class="ui-wp-preview${current === CUSTOM_ID ? ' is-active' : ''}" data-testid="wp-custom-preview" data-wp-preview>
                        ${hasCustom ? '' : '<span class="ui-wp-preview-note">No image uploaded</span>'}
                    </div>
                    <div class="ui-list">
                        <input type="file" id="wpUploadInput" accept="image/jpeg,image/png,image/webp" hidden>
                        <button class="ui-btn small" data-action="wp-upload">${uiIcon('plus', ICON_SIZES.sm)} Upload image…</button>
                        ${hasCustom ? `<button class="ui-btn small danger" data-testid="wp-remove-custom" data-action="wp-remove">${uiIcon('trash', ICON_SIZES.sm)} Remove custom image</button>` : ''}
                    </div>
                </div>
            </section>
        </div>`;

    if (hasCustom) {
        const preview = shell.view.querySelector('[data-wp-preview]');
        if (preview) preview.style.backgroundImage = `url(${JSON.stringify(customImageUrl())})`;
    }

    shell.view.querySelectorAll('[data-shell-variant]').forEach((chip) => {
        chip.addEventListener('click', () => {
            setShellVariant(chip.dataset.shellVariant);
            notify({ kind: 'success', message: 'Shell layout updated — applies to apps you open next' });
            renderSection('appearance');
        });
    });

    shell.view.querySelectorAll('.ui-wp-tile').forEach((tile) => {
        tile.addEventListener('click', () => {
            saveWallpaper(tile.dataset.wp);
            notify({ kind: 'success', message: 'Wallpaper updated' });
            renderSection('appearance');
        });
    });

    shell.view.querySelector('[data-action="wp-upload"]')?.addEventListener('click', () => {
        document.getElementById('wpUploadInput')?.click();
    });

    const fileInput = document.getElementById('wpUploadInput');
    fileInput?.addEventListener('change', async () => {
        const file = fileInput.files?.[0];
        if (!file) return;
        try {
            await uploadCustomWallpaper(file);
            notify({ kind: 'success', message: 'Custom wallpaper uploaded' });
            renderSection('appearance');
        } catch (err) {
            logError('Settings: wallpaper upload failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Upload failed', message: err?.detail || err?.message || 'Unknown error' });
        }
    });

    shell.view.querySelector('[data-action="wp-remove"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Remove custom image',
            'Your uploaded wallpaper is deleted and the default background restored.', { danger: true });
        if (!ok) return;
        try {
            await resetWallpaper();
            notify({ kind: 'success', message: 'Custom image removed' });
            renderSection('appearance');
        } catch (err) {
            logError('Settings: wallpaper reset failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Remove failed', message: err?.detail || err?.message || 'Unknown error' });
        }
    });

    shell.setStatus(hasCustom ? 'Custom wallpaper active' : 'Built-in wallpaper active', 'ok');
}

// ════════════════════════════════════════════════════════════════════════════
// About
// ════════════════════════════════════════════════════════════════════════════

async function renderAbout(isCurrent) {
    const [version, doctor] = await Promise.all([
        apiRequest('/api/system/version').catch((err) => {
            logError('Settings: build identity unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/system/doctor').catch((err) => {
            logError('Settings: doctor self-check unavailable', err?.detail || err?.message);
            return null;
        }),
    ]);
    if (!isCurrent()) return;

    const checks = doctor?.checks || [];
    const checkRows = checks.length
        ? checks.map((item) => `<tr>
                <td class="path">${escapeHtml(item.name)}</td>
                <td><span class="ui-tag ${item.ok ? 'is-ok' : (item.required ? 'is-bad' : 'is-warn')}">${item.ok ? 'ok' : (item.required ? 'fail' : 'optional')}</span></td>
                <td>${escapeHtml(item.detail || '—')}</td>
                <td class="ui-muted">${escapeHtml(item.hint || '')}</td>
            </tr>`).join('')
        : `<tr><td colspan="4">${emptyState({ title: 'Self-check unavailable', hint: 'The doctor endpoint did not answer.' })}</td></tr>`;

    shell.view.innerHTML = `
        <div class="ui-summary">
            <div><span class="ui-summary-label">Core version</span><span class="ui-summary-value small">${escapeHtml(version?.version || '—')}</span></div>
            <div><span class="ui-summary-label">Git</span><span class="ui-summary-value small">${escapeHtml(version?.git_sha || '—')}</span></div>
            <div><span class="ui-summary-label">Frontend hash</span><span class="ui-summary-value small">${escapeHtml(version?.frontend_hash || '—')}</span></div>
            <div><span class="ui-summary-label">Self-check</span><span class="ui-summary-value small">${doctor ? (doctor.ok ? 'Healthy' : 'Attention') : 'Unavailable'}</span></div>
        </div>

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('shield', ICON_SIZES.md)} Environment self-check</h2>
                    <p class="ui-muted">Read-only probes: data directory, secrets, tools and permissions.</p>
                </div>
                <div class="ui-row">
                    <button class="ui-btn small" data-action="open-logs">${uiIcon('info', ICON_SIZES.sm)} Open Logs</button>
                    <button class="ui-btn small" data-action="goto-updates">${uiIcon('download', ICON_SIZES.sm)} Updates</button>
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Check</th><th>Status</th><th>Detail</th><th>Hint</th></tr></thead>
                    <tbody>${checkRows}</tbody>
                </table>
            </div>
        </section>`;

    shell.view.querySelector('[data-action="open-logs"]')?.addEventListener('click', () => openLogs({}));
    shell.view.querySelector('[data-action="goto-updates"]')?.addEventListener('click', () => shell.setActive('updates'));

    if (!version) degradeSection('Build identity unavailable');
    else if (!doctor) degradeSection('Self-check unavailable');
    else shell.setStatus(`EthOS ${version.version || ''} · built ${_fmtDate(version.backend_built_at)}`, 'ok');
}

// ════════════════════════════════════════════════════════════════════════════
// Groups (admin only — ticket 184)
// ════════════════════════════════════════════════════════════════════════════

// Mirrors the backend/helper policy (services/user_accounts.py USERNAME_RE) so
// an invalid name gets an inline error instead of a round trip.
const GROUP_NAME_RE = /^[a-z_][a-z0-9_-]{0,31}$/;

async function renderGroups(isCurrent) {
    let data;
    try {
        data = await apiRequest('/api/groups');
    } catch (err) {
        logError('Settings: groups unavailable', err?.detail || err?.message);
        if (!isCurrent()) return;
        shell.view.innerHTML = `
            <section class="ui-panel" data-testid="settings-groups-panel">
                <div class="ui-toolbar">
                    <div>
                        <h2>${uiIcon('users', ICON_SIZES.md)} Groups</h2>
                    </div>
                </div>
                <div class="ui-panel-body">
                    <p class="ui-muted">Could not load groups — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>
                </div>
            </section>`;
        degradeSection('Groups unavailable', 'error');
        return;
    }
    if (!isCurrent()) return;

    // Member picker source. /api/users is admin-only like this section, so a
    // failure here only degrades the picker to a free-text field.
    const accounts = await apiRequest('/api/users').catch(() => null);
    if (!isCurrent()) return;
    const usernames = (accounts?.users || [])
        .map((user) => String(user.username || ''))
        .filter(Boolean);

    const groups = data.groups || [];
    const rows = groups.length
        ? groups.map((group) => _groupRow(group)).join('')
        : `<tr><td colspan="4">${emptyState({ title: 'No groups', hint: 'Create the first group with “New group”.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-groups-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('users', ICON_SIZES.md)} Groups</h2>
                    <p class="ui-muted">${groups.length} group${groups.length === 1 ? '' : 's'} · real Linux groups from /etc/group — membership changes apply immediately</p>
                </div>
                <div class="ui-row">
                    <button class="ui-btn small" data-action="groups-refresh" data-testid="settings-groups-refresh">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                    <button class="ui-btn small primary" data-action="groups-new" data-testid="settings-groups-new">${uiIcon('plus', ICON_SIZES.sm)} New group</button>
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table" data-testid="settings-groups-table">
                    <thead><tr><th>Group</th><th>GID</th><th>Members</th><th>Actions</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        </section>

        <section class="ui-panel">
            <h2>${uiIcon('info', ICON_SIZES.md)} How groups work</h2>
            <div class="ui-panel-body ui-list">
                <div class="ui-list-row"><span class="ui-tag is-info">linux</span><span class="ui-list-row-main">Groups are real Linux groups. Adding or removing a member runs <code class="ui-code">usermod</code> / <code class="ui-code">gpasswd</code> through the root helper and lands in <code class="ui-code">/etc/group</code> immediately — no restart.</span></div>
                <div class="ui-list-row"><span class="ui-tag is-warn">system</span><span class="ui-list-row-main">System and reserved groups (gid &lt; 1000) are read-only here; the helper refuses mutations for them.</span></div>
            </div>
        </section>`;

    shell.view.querySelector('[data-action="groups-new"]')?.addEventListener('click', () => _openCreateGroup());
    shell.view.querySelector('[data-action="groups-refresh"]')?.addEventListener('click', () => renderSection('groups'));

    shell.view.querySelectorAll('[data-group-action]').forEach((button) => {
        button.addEventListener('click', () => {
            const group = groups.find((item) => item.name === button.dataset.group);
            if (!group) return;
            const action = button.dataset.groupAction;
            if (action === 'add-member') _openAddMember(group, usernames);
            else if (action === 'remove-member') _removeMember(group, String(button.dataset.member || ''));
            else if (action === 'delete-group') _deleteGroup(group);
        });
    });

    shell.setStatus(`${groups.length} group(s)`, 'ok');
}

function _groupRow(group) {
    const name = String(group.name || '');
    const manageable = group.manageable === true;
    const members = Array.isArray(group.members) ? group.members.map(String) : [];
    const memberHtml = members.length
        ? members.map((member) => `<span class="ui-tag" data-testid="settings-groups-member-${escapeAttr(name)}-${escapeAttr(member)}">${escapeHtml(member)}${manageable
            ? ` <button class="ui-btn small ghost" data-group-action="remove-member" data-group="${escapeAttr(name)}" data-member="${escapeAttr(member)}" aria-label="Remove ${escapeAttr(member)} from ${escapeAttr(name)}" data-testid="settings-groups-remove-${escapeAttr(name)}-${escapeAttr(member)}">×</button>`
            : ''}</span>`).join(' ')
        : '<span class="ui-muted">none</span>';
    const actions = manageable
        ? `<button class="ui-btn small" data-group-action="add-member" data-group="${escapeAttr(name)}" data-testid="settings-groups-add-member-${escapeAttr(name)}">Add member</button>
           <button class="ui-btn small danger" data-group-action="delete-group" data-group="${escapeAttr(name)}" data-testid="settings-groups-delete-${escapeAttr(name)}">Delete</button>`
        : '<span class="ui-tag">system</span>';
    return `<tr data-testid="settings-groups-row-${escapeAttr(name)}">
        <td>${uiIcon('users', ICON_SIZES.md)} ${escapeHtml(name)}</td>
        <td class="num">${Number(group.gid) || 0}</td>
        <td>${memberHtml}</td>
        <td class="ui-row">${actions}</td>
    </tr>`;
}

async function _openCreateGroup() {
    await showFormModal({
        title: 'New group',
        confirmLabel: 'Create group',
        bodyHtml: `
            <div class="ui-field">
                <label>Group name</label>
                <input class="ui-input" name="name" autocomplete="off" spellcheck="false" aria-label="Group name" data-testid="settings-groups-name-input" placeholder="e.g. media" autofocus>
            </div>
            <p class="ui-muted">Lowercase letters, digits, '-' and '_' (max 32). The group is created with gid ≥ 1000 through the root helper.</p>`,
        validate(values) {
            const name = String(values.name || '').trim();
            if (!GROUP_NAME_RE.test(name)) return 'Use lowercase letters, digits, "-" and "_" (max 32, not starting with a digit or "-")';
            if (name.endsWith('-')) return 'The group name must not end with "-"';
            return null;
        },
        async onSubmit(values, { setError }) {
            const name = String(values.name || '').trim();
            try {
                const result = await apiRequest('/api/groups', { method: 'POST', body: { name } });
                notify({ kind: 'success', title: 'Group created', message: `${result?.name || name} (gid ${result?.gid ?? '?'})` });
                renderSection('groups');
            } catch (err) {
                logError('Settings: create group failed', err?.detail || err?.message);
                setError(err?.detail || err?.message || 'Could not create the group');
                return false;
            }
            return true;
        },
    });
}

async function _openAddMember(group, usernames) {
    const members = Array.isArray(group.members) ? group.members.map(String) : [];
    const candidates = usernames.filter((name) => !members.includes(name));
    const field = candidates.length
        ? `<div class="ui-field">
                <label>Account</label>
                <select class="ui-select" name="username" aria-label="Account" data-testid="settings-groups-member-select">
                    ${candidates.map((name) => `<option value="${escapeAttr(name)}">${escapeHtml(name)}</option>`).join('')}
                </select>
            </div>`
        : `<div class="ui-field">
                <label>Username</label>
                <input class="ui-input" name="username" autocomplete="off" aria-label="Username" data-testid="settings-groups-member-input" placeholder="existing account">
            </div>`;
    await showFormModal({
        title: `Add member — ${group.name}`,
        confirmLabel: 'Add member',
        bodyHtml: `${field}<p class="ui-muted">Runs <code class="ui-code">usermod -aG</code> through the root helper; the change lands in /etc/group immediately.</p>`,
        async onSubmit(values, { setError }) {
            const username = String(values.username || '').trim();
            if (!username) { setError('Pick an account'); return false; }
            try {
                await apiRequest(`/api/groups/${encodeURIComponent(group.name)}/members`, {
                    method: 'POST', body: { username },
                });
                notify({ kind: 'success', title: 'Member added', message: `${username} → ${group.name}` });
                renderSection('groups');
            } catch (err) {
                logError('Settings: add group member failed', err?.detail || err?.message);
                setError(err?.detail || err?.message || 'Could not add the member');
                return false;
            }
            return true;
        },
    });
}

async function _removeMember(group, username) {
    if (!username) return;
    const ok = await showConfirm(
        'Remove member',
        `Remove ${username} from ${group.name}? The account keeps its files; it only loses this group's permissions.`,
        { danger: true, confirmLabel: 'Remove' },
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/groups/${encodeURIComponent(group.name)}/members/${encodeURIComponent(username)}`, { method: 'DELETE' });
        notify({ kind: 'success', title: 'Member removed', message: `${username} ← ${group.name}` });
        renderSection('groups');
    } catch (err) {
        logError('Settings: remove group member failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Remove failed', message: err?.detail || err?.message || 'Unknown error' });
    }
}

async function _deleteGroup(group) {
    const ok = await showConfirm(
        'Delete group',
        `Delete Linux group "${group.name}"? Accounts keep their files; anything relying on this group's permissions stops working.`,
        { danger: true, confirmLabel: 'Delete' },
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/groups/${encodeURIComponent(group.name)}`, { method: 'DELETE' });
        notify({ kind: 'success', title: 'Group deleted', message: group.name });
        renderSection('groups');
    } catch (err) {
        logError('Settings: delete group failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Unknown error' });
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Sharing
// ════════════════════════════════════════════════════════════════════════════

async function renderSharing(isCurrent) {
    const [incoming, outgoing] = await Promise.all([fetchIncoming(), fetchOutgoing()]);
    if (!isCurrent()) return;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="settings-sharing-card">
            <div class="ui-toolbar">
                <div>
                    <h2>Shared with me</h2>
                    <p class="ui-muted">Read-only resources other accounts made available to you.</p>
                </div>
                <button class="ui-btn small" data-action="open-sharing" data-testid="settings-sharing-open">Open Sharing app</button>
            </div>
            <div data-sharing-incoming>${incomingTableHtml(incoming)}</div>
        </section>

        <section class="ui-panel" data-testid="settings-sharing-outgoing">
            <div class="ui-toolbar">
                <div>
                    <h2>Shared by me</h2>
                    <p class="ui-muted">Recipients can view and stream — never edit, delete or re-share.</p>
                </div>
                <button class="ui-btn small" data-refresh data-testid="settings-sharing-refresh">Refresh</button>
            </div>
            <div data-sharing-outgoing>${outgoingTableHtml(outgoing)}</div>
        </section>`;

    wireSharingActions(shell.view.querySelector('[data-sharing-incoming]'), {
        grants: incoming,
        onOpen: (grant) => openGrantApp(grant),
    });
    wireSharingActions(shell.view.querySelector('[data-sharing-outgoing]'), {
        grants: outgoing,
        onEdit: async (grant) => {
            if (!grant) return;
            await openShareDialog({ kind: grant.kind, resource: grant.resource, label: grant.label });
            await renderSection('sharing');
        },
        onRevoke: async (grant) => {
            if (!grant) return;
            const ok = await showConfirm(
                'Revoke sharing?',
                `“${grant.label || grant.resource}” will stop being available to its recipients.`,
                { danger: true, confirmLabel: 'Revoke' },
            );
            if (!ok) return;
            try {
                await apiRequest(`/api/sharing/grants/${encodeURIComponent(grant.id)}`, { method: 'DELETE' });
                notify({ kind: 'success', title: 'Sharing revoked', message: grant.label || grant.resource });
                await renderSection('sharing');
            } catch (err) {
                notify({
                    kind: 'error', title: 'Could not revoke sharing',
                    message: err?.detail || err?.message || 'Unknown error',
                });
            }
        },
    });

    shell.view.querySelector('[data-action="open-sharing"]')?.addEventListener('click', () => {
        window.openApp?.('sharing');
    });
    shell.view.querySelector('[data-refresh]')?.addEventListener('click', () => renderSection('sharing'));
    shell.setStatus(`${incoming.length} received · ${outgoing.length} shared`);
}

// ════════════════════════════════════════════════════════════════════════════
// Shared helpers
// ════════════════════════════════════════════════════════════════════════════

// ══════════════════════════════════════════════════════════════════════════
// Alerts — off-device delivery (SMTP + webhook, ticket 140)
// ══════════════════════════════════════════════════════════════════════════

const DELIVERY_SOURCES = [
    { id: 'backup', label: 'Backup jobs' },
    { id: 'firewall', label: 'Firewall / autoban' },
    { id: 'health', label: 'Health monitor' },
    { id: 'downloads', label: 'Downloads' },
    { id: 'storage', label: 'Storage' },
    { id: 'surveillance', label: 'Surveillance' },
];

async function renderNotifications(isCurrent) {
    let cfg;
    try {
        cfg = await apiRequest('/api/notifications/delivery/config');
    } catch (err) {
        logError('Settings: delivery config unavailable', err?.detail || err?.message);
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message });
        wireStateActions(shell.view, { retry: () => renderSection('notifications') });
        return;
    }
    if (!isCurrent()) return;

    const smtp = cfg.smtp || {};
    const hook = cfg.webhook || {};
    const sources = new Set(cfg.sources || []);
    const deliveries = cfg.deliveries || [];
    const hasPassword = Boolean(smtp.password);

    const sourceChecks = DELIVERY_SOURCES.map((src) => `
        <label class="ui-check">
            <input type="checkbox" id="dlSrc-${escapeAttr(src.id)}" data-src="${escapeAttr(src.id)}"${sources.has(src.id) ? ' checked' : ''}>
            ${escapeHtml(src.label)}
        </label>`).join('');

    const deliveryRows = deliveries.length
        ? deliveries.map((d) => `
        <div class="ui-row" data-testid="delivery-row">
            <span class="ui-muted">${escapeHtml(d.ts || '')}</span>
            <strong>${escapeHtml(d.channel || '')}</strong>
            <span class="mono">${escapeHtml(d.target || '')}</span>
            ${d.ok
                ? '<span class="ui-pill ok">delivered</span>'
                : `<span class="ui-pill error" title="${escapeAttr(d.error || '')}">failed</span>`}
            ${d.ok ? '' : `<span class="ui-muted">${escapeHtml(d.error || '')}</span>`}
        </div>`).join('')
        : '<p class="ui-muted">No deliveries yet — enable a channel and send a test.</p>';

    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel" data-testid="delivery-smtp-panel">
                <h2>${uiIcon('bell', ICON_SIZES.md)} Email (SMTP)</h2>
                <p class="ui-muted">Send alerts to a mailbox. The password is stored encrypted and never shown again.</p>
                <div class="ui-panel-body ui-fields">
                    <label class="ui-check full"><input type="checkbox" id="dlSmtpEnabled"${smtp.enabled ? ' checked' : ''}> Enable SMTP delivery</label>
                    <div class="ui-field"><span class="ui-label">Host</span><input class="ui-input" id="dlSmtpHost" value="${escapeAttr(smtp.host || '')}" placeholder="smtp.example.com"></div>
                    <div class="ui-field"><span class="ui-label">Port</span><input class="ui-input" id="dlSmtpPort" type="number" min="1" max="65535" value="${Number(smtp.port) || 587}"></div>
                    <div class="ui-field"><span class="ui-label">Security</span>
                        <select class="ui-select" id="dlSmtpSecurity" aria-label="SMTP security">
                            ${['starttls', 'ssl', 'none'].map((s) => `<option value="${s}"${(smtp.security || 'starttls') === s ? ' selected' : ''}>${s}</option>`).join('')}
                        </select></div>
                    <div class="ui-field"><span class="ui-label">Username</span><input class="ui-input" id="dlSmtpUser" value="${escapeAttr(smtp.username || '')}" autocomplete="off"></div>
                    <div class="ui-field"><span class="ui-label">Password</span><input class="ui-input" id="dlSmtpPass" type="password" autocomplete="new-password" placeholder="${hasPassword ? '•••••••• (stored — leave blank to keep)' : 'not set'}"></div>
                    <div class="ui-field"><span class="ui-label">From</span><input class="ui-input" id="dlSmtpFrom" value="${escapeAttr(smtp.from_addr || '')}" placeholder="nas@example.com"></div>
                    <div class="ui-field full"><span class="ui-label">Recipients (comma-separated)</span><input class="ui-input" id="dlSmtpTo" value="${escapeAttr((smtp.to_addrs || []).join(', '))}" placeholder="me@example.com"></div>
                </div>
                <div class="ui-panel-body ui-row">
                    <button class="ui-btn small" data-testid="delivery-test-smtp" id="dlTestSmtp">${uiIcon('bell', ICON_SIZES.sm)} Test email</button>
                </div>
            </section>

            <section class="ui-panel" data-testid="delivery-webhook-panel">
                <h2>${uiIcon('alert', ICON_SIZES.md)} Webhook (Telegram / Discord)</h2>
                <p class="ui-muted">Post alerts to a bot URL. Telegram needs the chat id; the URL may contain a bot token.</p>
                <div class="ui-panel-body ui-fields">
                    <label class="ui-check full"><input type="checkbox" id="dlHookEnabled"${hook.enabled ? ' checked' : ''}> Enable webhook delivery</label>
                    <div class="ui-field"><span class="ui-label">Style</span>
                        <select class="ui-select" id="dlHookStyle" aria-label="Webhook style">
                            ${['telegram', 'discord', 'generic'].map((s) => `<option value="${s}"${(hook.style || 'telegram') === s ? ' selected' : ''}>${s}</option>`).join('')}
                        </select></div>
                    <div class="ui-field"><span class="ui-label">Chat id (Telegram)</span><input class="ui-input" id="dlHookChat" value="${escapeAttr(hook.chat_id || '')}" placeholder="123456789"></div>
                    <div class="ui-field full"><span class="ui-label">Webhook URL</span><input class="ui-input" id="dlHookUrl" value="${escapeAttr(hook.url || '')}" placeholder="https://api.telegram.org/bot…/sendMessage"></div>
                </div>
                <div class="ui-panel-body ui-row">
                    <button class="ui-btn small" data-testid="delivery-test-webhook" id="dlTestHook">${uiIcon('bell', ICON_SIZES.sm)} Test webhook</button>
                </div>
            </section>

            <section class="ui-panel" data-testid="delivery-sources-panel">
                <h2>${uiIcon('check', ICON_SIZES.md)} Routed events</h2>
                <p class="ui-muted">Which event sources are forwarded to the enabled channels. Everything else stays in-app only.</p>
                <div class="ui-panel-body ui-row">${sourceChecks}</div>
            </section>

            <section class="ui-panel" data-testid="delivery-history-panel">
                <h2>${uiIcon('info', ICON_SIZES.md)} Recent deliveries</h2>
                <p class="ui-muted">The last ${deliveries.length ? deliveries.length : 0} attempts. Failures keep the error detail and also land in the Logs viewer.</p>
                <div class="ui-panel-body ui-list" data-testid="delivery-history">${deliveryRows}</div>
            </section>
        </div>
        <div class="ui-row">
            <button class="ui-btn" data-testid="delivery-save" id="dlSave">${uiIcon('check', ICON_SIZES.sm)} Save settings</button>
        </div>`;

    const val = (id) => document.getElementById(id)?.value ?? '';
    const checked = (id) => Boolean(document.getElementById(id)?.checked);

    function collectPayload() {
        return {
            smtp: {
                enabled: checked('dlSmtpEnabled'),
                host: val('dlSmtpHost').trim(),
                port: Number(val('dlSmtpPort')) || 587,
                security: val('dlSmtpSecurity'),
                username: val('dlSmtpUser').trim(),
                password: val('dlSmtpPass'),
                from_addr: val('dlSmtpFrom').trim(),
                to_addrs: val('dlSmtpTo').split(',').map((s) => s.trim()).filter(Boolean),
            },
            webhook: {
                enabled: checked('dlHookEnabled'),
                url: val('dlHookUrl').trim(),
                style: val('dlHookStyle'),
                chat_id: val('dlHookChat').trim(),
            },
            sources: [...shell.view.querySelectorAll('[data-src]')]
                .filter((box) => box.checked).map((box) => box.dataset.src),
        };
    }

    async function save() {
        try {
            await apiRequest('/api/notifications/delivery/config', { method: 'PUT', body: collectPayload() });
            notify({ kind: 'success', message: 'Alert delivery settings saved' });
            renderSection('notifications');
        } catch (err) {
            logError('Settings: delivery config save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
        }
    }

    async function testChannel(channel, testId) {
        const btn = document.getElementById(testId);
        if (btn) { btn.disabled = true; btn.textContent = 'Sending…'; }
        try {
            // Save first so the test uses exactly what is on screen.
            await apiRequest('/api/notifications/delivery/config', { method: 'PUT', body: collectPayload() });
            const res = await apiRequest('/api/notifications/delivery/test', { method: 'POST', body: { channel } });
            if (res?.ok) {
                notify({ kind: 'success', message: `Test ${channel} delivered` });
            } else {
                notify({ kind: 'error', title: `Test ${channel} failed`, message: res?.error || 'Unknown error' });
            }
        } catch (err) {
            logError(`Settings: delivery test (${channel}) failed`, err?.detail || err?.message);
            notify({ kind: 'error', title: `Test ${channel} failed`, message: err?.detail || err?.message || 'Unknown error' });
        }
        renderSection('notifications');
    }

    document.getElementById('dlSave')?.addEventListener('click', save);
    document.getElementById('dlTestSmtp')?.addEventListener('click', () => testChannel('smtp', 'dlTestSmtp'));
    document.getElementById('dlTestHook')?.addEventListener('click', () => testChannel('webhook', 'dlTestHook'));

    shell.setStatus(deliveries.some((d) => !d.ok) ? 'Some deliveries failed — see Recent deliveries' : 'Delivery settings loaded',
        deliveries.some((d) => !d.ok) ? 'error' : 'ok');
}

const DDNS_PROVIDERS = [
    { id: 'custom', label: 'Custom update URL' },
    { id: 'duckdns', label: 'DuckDNS (token)' },
    { id: 'no-ip', label: 'No-IP (user + password)' },
    { id: 'dynv6', label: 'Dynv6 (token)' },
];

async function renderRemote(isCurrent) {
    let cfgData;
    let statusData;
    try {
        [cfgData, statusData] = await Promise.all([
            apiRequest('/api/ddns/config'),
            apiRequest('/api/ddns/status'),
        ]);
    } catch (err) {
        logError('Settings: DDNS config unavailable', err?.detail || err?.message);
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message });
        wireStateActions(shell.view, { retry: () => renderSection('remote') });
        return;
    }
    if (!isCurrent()) return;

    const cfg = cfgData.config || {};
    const status = statusData.status || {};
    const history = status.history || [];
    const hasSecret = Boolean(cfg.secret);
    const provider = DDNS_PROVIDERS.some((p) => p.id === cfg.provider) ? cfg.provider : 'custom';

    const historyRows = history.length
        ? history.map((h) => `
        <div class="ui-row" data-testid="ddns-history-row">
            <span class="ui-muted">${escapeHtml(h.ts || '')}</span>
            <span class="mono">${escapeHtml(h.ip || '—')}</span>
            ${h.ok
                ? '<span class="ui-pill ok">updated</span>'
                : `<span class="ui-pill error" title="${escapeAttr(h.detail || '')}">failed</span>`}
            ${h.ok ? '' : `<span class="ui-muted">${escapeHtml(h.detail || '')}</span>`}
        </div>`).join('')
        : '<p class="ui-muted">No update attempts yet.</p>';

    const resultPill = status.last_result
        ? (status.last_result === 'failed'
            ? `<span class="ui-pill error" title="${escapeAttr(status.last_error || '')}">failed</span>`
            : `<span class="ui-pill ok">${escapeHtml(status.last_result)}</span>`)
        : '<span class="ui-muted">never checked</span>';

    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel" data-testid="ddns-config-panel">
                <h2>${uiIcon('network', ICON_SIZES.md)} DDNS updater</h2>
                <p class="ui-muted">Updates a DNS record whenever the public IP changes. The token/password is stored encrypted and never shown again.</p>
                <div class="ui-panel-body ui-fields">
                    <label class="ui-check full"><input type="checkbox" id="ddnsEnabled"${cfg.enabled ? ' checked' : ''}> Enable DDNS updates</label>
                    <div class="ui-field"><span class="ui-label">Provider</span>
                        <select class="ui-select" id="ddnsProvider" aria-label="DDNS provider">
                            ${DDNS_PROVIDERS.map((p) => `<option value="${p.id}"${provider === p.id ? ' selected' : ''}>${escapeHtml(p.label)}</option>`).join('')}
                        </select></div>
                    <div class="ui-field" id="ddnsHostField"><span class="ui-label">Hostname</span><input class="ui-input" id="ddnsHost" value="${escapeAttr(cfg.hostname || '')}" placeholder="nas.example.com"></div>
                    <div class="ui-field full" id="ddnsUrlField"><span class="ui-label">Update URL (custom)</span><input class="ui-input" id="ddnsUrl" value="${escapeAttr(cfg.update_url || '')}" placeholder="https://example.com/nic?ip={ip}"></div>
                    <p class="ui-muted full" id="ddnsUrlHint">Custom URLs must contain the <span class="mono">{ip}</span> placeholder; <span class="mono">{host}</span> is optional.</p>
                    <div class="ui-field" id="ddnsUserField"><span class="ui-label">Username</span><input class="ui-input" id="ddnsUser" value="${escapeAttr(cfg.username || '')}" autocomplete="off"></div>
                    <div class="ui-field" id="ddnsSecretField"><span class="ui-label">Token / password</span><input class="ui-input" id="ddnsSecret" type="password" autocomplete="new-password" placeholder="${hasSecret ? '•••••••• (stored — leave blank to keep)' : 'not set'}"></div>
                    <div class="ui-field"><span class="ui-label">Check interval (minutes)</span><input class="ui-input" id="ddnsInterval" type="number" min="1" max="1440" value="${Number(cfg.interval_minutes) || 5}"></div>
                </div>
                <div class="ui-panel-body ui-row">
                    <button class="ui-btn small" data-testid="ddns-test" id="ddnsTest">${uiIcon('refresh', ICON_SIZES.sm)} Check now</button>
                </div>
            </section>

            <section class="ui-panel" data-testid="ddns-status-panel">
                <h2>${uiIcon('info', ICON_SIZES.md)} Status</h2>
                <p class="ui-muted">Last result: ${resultPill}</p>
                <div class="ui-panel-body ui-fields">
                    <div class="ui-field"><span class="ui-label">Current public IP</span><span class="mono">${escapeHtml(status.last_ip || 'unknown')}</span></div>
                    <div class="ui-field"><span class="ui-label">Last check</span><span class="ui-muted">${escapeHtml(status.last_check_at || 'never')}</span></div>
                    <div class="ui-field"><span class="ui-label">Last update</span><span class="ui-muted">${escapeHtml(status.last_update_at || 'never')}</span></div>
                    ${status.last_error ? `<div class="ui-field full"><span class="ui-label">Last error</span><span class="ui-muted">${escapeHtml(status.last_error)}</span></div>` : ''}
                </div>
                <h2>${uiIcon('activity', ICON_SIZES.md)} Recent attempts</h2>
                <div class="ui-panel-body ui-list" data-testid="ddns-history">${historyRows}</div>
            </section>
        </div>
        <div class="ui-row">
            <button class="ui-btn" data-testid="ddns-save" id="ddnsSave">${uiIcon('check', ICON_SIZES.sm)} Save settings</button>
        </div>`;

    const val = (id) => document.getElementById(id)?.value ?? '';
    const checked = (id) => Boolean(document.getElementById(id)?.checked);

    // The custom provider is the only one with a free-form URL field; the
    // hostname stays visible because {host} placeholders are optional there.
    function syncProviderFields() {
        const sel = val('ddnsProvider');
        const show = (id, on) => { const el = document.getElementById(id); if (el) el.style.display = on ? '' : 'none'; };
        show('ddnsUrlField', sel === 'custom');
        show('ddnsUrlHint', sel === 'custom');
    }
    document.getElementById('ddnsProvider')?.addEventListener('change', syncProviderFields);
    syncProviderFields();

    function collectPayload() {
        return {
            enabled: checked('ddnsEnabled'),
            provider: val('ddnsProvider'),
            hostname: val('ddnsHost').trim(),
            update_url: val('ddnsUrl').trim(),
            username: val('ddnsUser').trim(),
            secret: val('ddnsSecret'),
            interval_minutes: Number(val('ddnsInterval')) || 5,
        };
    }

    async function save() {
        try {
            await apiRequest('/api/ddns/config', { method: 'PUT', body: collectPayload() });
            notify({ kind: 'success', message: 'DDNS settings saved' });
            renderSection('remote');
        } catch (err) {
            logError('Settings: DDNS config save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
        }
    }

    async function testNow() {
        const btn = document.getElementById('ddnsTest');
        if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
        try {
            // Save first so the check uses exactly what is on screen.
            await apiRequest('/api/ddns/config', { method: 'PUT', body: collectPayload() });
            const res = await apiRequest('/api/ddns/test', { method: 'POST' });
            if (res?.ok) {
                notify({ kind: 'success', message: `DDNS check OK — ${res.detail || 'record up to date'}` });
            } else {
                notify({ kind: 'error', title: 'DDNS check failed', message: res?.detail || 'Unknown error' });
            }
        } catch (err) {
            logError('Settings: DDNS test failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'DDNS check failed', message: err?.detail || err?.message || 'Unknown error' });
        }
        renderSection('remote');
    }

    document.getElementById('ddnsSave')?.addEventListener('click', save);
    document.getElementById('ddnsTest')?.addEventListener('click', testNow);

    shell.setStatus(status.last_result === 'failed' ? 'Last DDNS update failed — see Status' : 'DDNS settings loaded',
        status.last_result === 'failed' ? 'error' : 'ok');
}

// Secure SignIn (ticket 453): persistent brute-force guard — config, IP allowlist
// and the list of temporarily blocked addresses with manual unlock.
async function renderSecureSignIn(isCurrent) {
    let data;
    try {
        data = await apiRequest('/api/security/login-guard');
    } catch (err) {
        logError('Settings: login guard unavailable', err?.detail || err?.message);
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message });
        wireStateActions(shell.view, { retry: () => renderSection('secure-signin') });
        return;
    }
    if (!isCurrent()) return;

    const cfg = data.config || {};
    const blocks = Array.isArray(data.blocks) ? data.blocks : [];
    const allowlist = Array.isArray(cfg.allowlist) ? cfg.allowlist : [];

    const blockRows = blocks.length
        ? blocks.map((b) => `
        <div class="ui-row" data-testid="sg-block-row">
            <span class="mono">${escapeHtml(b.ip)}</span>
            <span class="ui-pill error" title="${escapeAttr(b.reason || '')}">${Number(b.strikes) || 1}× block</span>
            <span class="ui-muted">unlocks in ${_fmtDuration(b.remaining_seconds)} (${escapeHtml(_fmtDate(b.until))})</span>
            <button class="ui-btn small" data-testid="sg-unblock" data-ip="${escapeAttr(b.ip)}">${uiIcon('check', ICON_SIZES.sm)} Unblock</button>
        </div>`).join('')
        : '<p class="ui-muted">No addresses are currently blocked.</p>';

    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel" data-testid="sg-config-panel">
                <h2>${uiIcon('shield', ICON_SIZES.md)} Sign-in guard</h2>
                <p class="ui-muted">Counts failed passwords per IP and temporarily blocks the address with an escalating lockout (15 min, doubling per repeat offence, max 24 h). Every block and unlock lands in the audit log.</p>
                <div class="ui-panel-body ui-fields">
                    <label class="ui-check full"><input type="checkbox" id="sgEnabled"${cfg.enabled ? ' checked' : ''}> Enable brute-force protection</label>
                    <div class="ui-field"><span class="ui-label">Max failed attempts</span><input class="ui-input" id="sgMaxAttempts" type="number" min="3" max="50" value="${Number(cfg.max_attempts) || 10}"></div>
                    <div class="ui-field"><span class="ui-label">Window (seconds)</span><input class="ui-input" id="sgWindow" type="number" min="60" max="86400" value="${Number(cfg.window_seconds) || 900}"></div>
                </div>
            </section>

            <section class="ui-panel" data-testid="sg-allowlist-panel">
                <h2>${uiIcon('lock', ICON_SIZES.md)} Trusted IPs (allowlist)</h2>
                <p class="ui-muted">Allowlisted addresses are never blocked and skip the sign-in throttle — one IP or CIDR per line.</p>
                <div class="ui-panel-body">
                    <textarea class="ui-textarea mono" id="sgAllowlist" rows="6" data-testid="sg-allowlist" placeholder="e.g. 192.168.50.11&#10;10.0.0.0/24">${escapeHtml(allowlist.join('\n'))}</textarea>
                </div>
            </section>
        </div>

        <section class="ui-panel" data-testid="sg-blocks-panel">
            <h2>${uiIcon('alert', ICON_SIZES.md)} Blocked addresses</h2>
            <div class="ui-panel-body ui-list" data-testid="sg-blocks">${blockRows}</div>
        </section>

        <div class="ui-row">
            <button class="ui-btn" data-testid="sg-save" id="sgSave">${uiIcon('check', ICON_SIZES.sm)} Save settings</button>
        </div>`;

    document.getElementById('sgSave')?.addEventListener('click', async () => {
        try {
            await apiRequest('/api/security/login-guard', {
                method: 'PUT',
                body: {
                    enabled: Boolean(document.getElementById('sgEnabled')?.checked),
                    max_attempts: Number(document.getElementById('sgMaxAttempts')?.value) || 10,
                    window_seconds: Number(document.getElementById('sgWindow')?.value) || 900,
                    allowlist: String(document.getElementById('sgAllowlist')?.value || '')
                        .split(/[\s,]+/).map((part) => part.trim()).filter(Boolean),
                },
            });
            notify({ kind: 'success', message: 'Secure SignIn settings saved' });
            renderSection('secure-signin');
        } catch (err) {
            logError('Settings: Secure SignIn save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
        }
    });

    shell.view.querySelectorAll('[data-testid="sg-unblock"]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const ip = btn.getAttribute('data-ip') || '';
            btn.disabled = true;
            try {
                await apiRequest(`/api/security/login-guard/blocks/${encodeURIComponent(ip)}`, { method: 'DELETE' });
                notify({ kind: 'success', message: `${ip} unblocked` });
                renderSection('secure-signin');
            } catch (err) {
                btn.disabled = false;
                logError('Settings: unblock failed', err?.detail || err?.message);
                notify({ kind: 'error', title: 'Unblock failed', message: err?.detail || err?.message || 'Unknown error' });
            }
        });
    });

    shell.setStatus(blocks.length ? `${blocks.length} address(es) blocked` : 'Secure SignIn guard loaded', blocks.length ? 'error' : 'ok');
}

const RENDERERS = {
    overview: renderHealth,
    updates: renderUpdates,
    system: renderSystem,
    packages: renderPackagesConfig,
    maintenance: renderMaintenance,
    tasks: renderTasks,
    power: renderPower,
    users: renderUsers,
    groups: renderGroups,
    sharing: renderSharing,
    security: renderSecurity,
    'secure-signin': renderSecureSignIn,
    notifications: renderNotifications,
    remote: renderRemote,
    appearance: renderAppearance,
    about: renderAbout,
};

function _kv(rows) {
    return `<dl class="ui-kv">${rows.map(([key, value, mono]) => `<div>
            <dt class="ui-kv-key">${escapeHtml(key)}</dt>
            <dd class="ui-kv-value${mono ? ' mono' : ''}">${value}</dd>
        </div>`).join('')}</dl>`;
}

function _relTime(iso) {
    if (!iso) return 'never';
    const then = new Date(iso).getTime();
    if (Number.isNaN(then)) return String(iso);
    const seconds = Math.max(0, Math.floor((Date.now() - then) / 1000));
    if (seconds < 5) return 'just now';
    if (seconds < 60) return `${seconds}s ago`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours} h ${minutes % 60} min ago`;
    return `${Math.floor(hours / 24)} d ago`;
}

/** Seconds → compact human duration; null/NaN → em dash. */
function _fmtDuration(seconds) {
    const value = Number(seconds);
    if (seconds == null || Number.isNaN(value)) return '—';
    if (value >= 60) return `${Math.floor(value / 60)}m ${Math.round(value % 60)}s`;
    return `${value.toFixed(1)}s`;
}

function _clock() {
    return new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

/** ISO string or epoch seconds → local date-time; never "Invalid Date". */
function _fmtDate(value) {
    if (!value) return '—';
    const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return `${date.toLocaleDateString()} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

function _jwtRole() {
    try {
        const parts = (localStorage.getItem('token') || '').split('.');
        if (parts.length < 2) return 'user';
        return JSON.parse(atob(parts[1])).role || 'user';
    } catch (err) {
        logError('Settings: could not read the role from the token', err?.message || String(err));
        return 'user';
    }
}

function _isAdmin() {
    return _jwtRole() === 'admin';
}

function _withToken(url) {
    const token = encodeURIComponent(localStorage.getItem('token') || '');
    return `${url}${url.includes('?') ? '&' : '?'}token=${token}`;
}
