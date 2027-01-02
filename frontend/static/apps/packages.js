// EthOS NAS — Packages (signed catalog, jobs, sources)
//
// Available / Installed / Updates, a detail modal, async install jobs with a
// live log, and a source manager that shows the trust level of each repository.

import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiJsonFetch } from '../core/api.js';
import { addNotification } from '../core/notification-center.js';
import { emptyState, errorState, wireStateActions } from '../core/states.js';
import { showConfirm, showFormModal } from '../core/modal.js';
import { startTask } from '../core/progress.js';
import { logError } from '../core/logger.js';
import { localizePackageField } from '../core/i18n.js';

const _pkgName = (pkg) => localizePackageField(pkg, 'name') || pkg?.id || '';
const _pkgDesc = (pkg) => localizePackageField(pkg, 'description') || '';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { mountShell } from '../core/ui-shell.js';
import { pickFolder } from '../core/file-picker.js';
import { openLogs } from './logs.js';

const _pkg = {
    tab: 'available',
    catalog: [],
    installed: [],
    sources: [],
    updates: [],
    statuses: {},
    search: '',
    category: '',
    channel: '',
    isAdmin: false,
    jobTimer: null,
    job: null,
    jobHideTimer: null,
    task: null,          // shared progress row (core/progress.js)
    updateAll: null,     // { total, done, name } while "Update all" runs
    loading: false,
};

// jobId → { promise, resolve }: lets callers (`Update all`) await a job result.
const _jobWaiters = new Map();

const TABS = [
    { id: 'available', label: 'Available', title: 'Available Packages', subtitle: 'Signed catalog from every enabled source.' },
    { id: 'installed', label: 'Installed', title: 'Installed Packages', subtitle: 'Services, native windows and engine packages on this NAS.' },
    { id: 'updates', label: 'Updates', title: 'Package Updates', subtitle: 'Versions newer than the installed ones.' },
    { id: 'pwa', label: 'Phone apps', title: 'Phone Apps', subtitle: 'Installable phone apps (PWAs) served by this NAS.' },
    { id: 'browser', label: 'Browser apps', title: 'Browser Apps', subtitle: 'Browser extensions from the signed catalog — download the zip and load it in your browser.' },
    { id: 'sources', label: 'Sources', title: 'Package Sources', subtitle: 'Signed repositories and their trust level.' },
    { id: 'settings', label: 'Settings', title: 'Package Settings', subtitle: 'Default data folder for packages that keep data in Docker.' },
];

// The "Phone apps" shelf (docs/pwa-apps-inventory.md § Decyzja): core PWAs are
// phone channels, not signed catalog packages — they get a discovery card here
// instead. #324 establishes the pattern with /videos; #323/#325/#326/#327 add
// the remaining apps by appending entries (no other change needed).
const PWA_APPS = [
    {
        id: 'videos',
        name: 'Video Station',
        path: '/videos',
        icon: 'video',
        description: 'Your video library on the phone — installable app, offline support and push notifications.',
    },
    {
        // #326 — phone channel of the `ethos-sticky-notes` package: same store
        // through the package proxy, Web Push reminders (docs/notes-pwa.md).
        id: 'notes',
        name: 'Sticky Notes',
        path: '/notes',
        icon: 'edit',
        description: 'Quick notes and checklists on the phone — shares your Sticky Notes store, offline queue and reminder push notifications.',
    },
    {
        // #325 — phone channel of the `ethos-books` package: same store as the
        // desktop Books window, reading/listening with offline support
        // (docs/books-pwa.md).
        id: 'books',
        name: 'Books',
        path: '/books',
        icon: 'book',
        description: 'Read and listen on the phone — EPUB, PDF and audiobooks from your Books library, offline support included.',
    },
    {
        // #327 — admin-only by construction (docs/terminal-pwa.md): the card
        // links to /terminal like any other PWA; the page itself shows the
        // "admin access required" state for non-admin accounts.
        id: 'terminal',
        name: 'Terminal',
        path: '/terminal',
        icon: 'terminal',
        description: 'Run a shell, an su session, a container or an AI agent CLI from your phone — installable app with completion notifications (admin accounts only).',
    },
    {
        // #323 — phone channel of the `ethos-music` package: same /api/music
        // store as the desktop Music window plus offline downloads
        // (docs/music-pwa.md); the ethos-music APK is retired.
        id: 'music',
        name: 'Music',
        path: '/music',
        icon: 'music',
        description: 'Your music library on the phone — playlists, radio and podcasts from your Music collection, offline downloads included.',
    },
];

// Per-browser "installed on this phone" marker; the NAS cannot see other
// devices, so the pin is a local bookmark, not a server state (#324).
const PWA_PIN_KEY = 'ethos-pwa-pinned';

function _pwaPinned() {
    try { return JSON.parse(localStorage.getItem(PWA_PIN_KEY) || '[]'); } catch { return []; }
}

function _pwaSetPinned(id, pinned) {
    try {
        const list = new Set(_pwaPinned());
        if (pinned) list.add(id); else list.delete(id);
        localStorage.setItem(PWA_PIN_KEY, JSON.stringify([...list]));
    } catch { /* storage disabled */ }
}

let shell = null;

const JOB_TITLES = { install: 'Installing', update: 'Updating', uninstall: 'Uninstalling' };

const STEP_LABELS = {
    queued: 'Queued',
    requires: 'Installing required packages',
    verify: 'Verifying manifest',
    download: 'Downloading files',
    policy: 'Checking compose policy',
    wheels: 'Downloading bundled wheels',
    deps: 'Preparing system dependencies',
    deploy: 'Deploying files',
    pull: 'Pulling images',
    venv: 'Building the package environment',
    backup: 'Backing up current version',
    start: 'Starting service',
    stop: 'Stopping service',
    images: 'Removing unused images',
    sysdeps: 'Releasing host software',
    cleanup: 'Removing package files',
    data: 'Deleting package data',
    done: 'Complete',
};

const OFFICIAL_SOURCE = {
    name: 'EthOS Community Packages',
    url: 'https://raw.githubusercontent.com/SyncHot/ethos-packages/main/index.json',
    public_key: 'sXiL7v0droY2BVyttuDt0Bqq6jB7MpknylJo+/iavqE=',
    trust: 'pinned',
};

function _icon(pkg, size = 28) {
    if (pkg.icon_url) {
        return `<img src="${escapeAttr(pkg.icon_url)}" alt="" style="width:${size}px;height:${size}px;border-radius:8px;object-fit:cover;">`;
    }
    if (pkg.icon) {
        // Package manifest icon — documented content exception (window-manager
        // keeps ≤2-char manifest icons); only the empty fallback is chrome.
        return `<span style="font-size:${Math.round(size * 0.8)}px;line-height:1;">${escapeHtml(pkg.icon)}</span>`;
    }
    return uiIcon('package', size);
}

function _badge(text, cls = 'badge-blue') {
    const tone = cls.includes('green') ? 'is-ok'
        : cls.includes('red') ? 'is-bad'
            : cls.includes('yellow') ? 'is-warn' : 'is-info';
    return `<span class="ui-tag ${tone}">${escapeHtml(text)}</span>`;
}

function _trustBadge(pkg) {
    return pkg.trust === 'pinned'
        ? _badge('signed', 'badge-green')
        : _badge('unverified', 'badge-yellow');
}

function _capabilities(pkg) {
    const caps = pkg.capabilities || (pkg.manifest && pkg.manifest.capabilities) || [];
    return Array.isArray(caps) ? caps : [];
}

function _systemRequires(pkg) {
    const list = pkg.system_requires || (pkg.manifest && pkg.manifest.system_requires) || [];
    return Array.isArray(list) ? list : [];
}

// Host software a package needs (manifest `system_requires`). Docker is the only
// one Packages window may provision; the rest must already be on the NAS.
const SYSTEM_DEP_LABELS = { docker: 'Docker Engine', samba: 'Samba' };

function _systemLabel(id) {
    return SYSTEM_DEP_LABELS[id] || String(id);
}

// Requirements the host cannot satisfy and EthOS will not install itself —
// computed by the backend probe (`system_status` on the catalog detail).
function _blockedDeps(pkg) {
    const status = pkg && pkg.system_status;
    if (!Array.isArray(status)) return [];
    return status.filter((item) => item && item.ok === false && !item.provisionable);
}

function _systemWarning(pkg) {
    const blocked = _blockedDeps(pkg);
    if (!blocked.length) return '';
    const rows = blocked.map((item) => {
        const missing = (item.missing_tools || []).join(', ');
        const hint = item.hint ? ` · <code>${escapeHtml(item.hint)}</code>` : '';
        return `<li>${escapeHtml(item.label || _systemLabel(item.id))} — missing <code>${escapeHtml(missing)}</code>${hint}</li>`;
    }).join('');
    return `<div data-testid="pkg-missing-deps" class="ui-callout error">
        <strong>Cannot install yet — host software is missing.</strong>
        <ul>${rows}</ul>
        EthOS never installs OS packages on its own. Run the command above on the NAS, then reopen this dialog.
    </div>`;
}

// A window UI served from the package's own port is not behind the EthOS
// session, so the operator must know whether the LAN can reach it.
function _uiExposure(pkg) {
    const ui = pkg.ui || (pkg.manifest && pkg.manifest.ui) || null;
    if (!ui || ui.mode !== 'window' || !ui.port) return '';
    // The requested port was taken, so the installer published another one.
    const remap = pkg.port_remap && pkg.port_remap.from && pkg.port_remap.to !== pkg.port_remap.from
        ? `<div data-testid="pkg-port-remap" style="font-size:12px;color:var(--text-3);margin-top:6px;">Port ${escapeHtml(String(pkg.port_remap.from))} was already in use, so this package listens on <strong>${escapeHtml(String(pkg.port_remap.to))}</strong>.</div>`
        : '';
    if (ui.expose === 'lan') {
        const auth = ui.auth === 'package'
            ? 'the app brings its own login'
            : 'no login — anyone who can reach this NAS can open it';
        return `<div data-testid="pkg-ui-exposure" class="ui-callout"><strong>Port ${escapeHtml(String(ui.port))} is reachable on your network</strong> · ${escapeHtml(auth)}.</div>${remap}`;
    }
    return `<div data-testid="pkg-ui-exposure" class="ui-callout">Port ${escapeHtml(String(ui.port))} listens on the NAS loopback only.</div>${remap}`;
}

// Dependencies a `runtime: venv` package installs into its own virtualenv
// (offline wheelhouse — never the core Python environment).
function _pythonRequires(pkg) {
    const cfg = pkg.python || (pkg.manifest && pkg.manifest.python) || null;
    const list = cfg && cfg.requirements;
    return Array.isArray(list) ? list : [];
}

function _capabilityBadges(pkg) {
    const caps = _capabilities(pkg);
    const badges = [];
    if (caps.includes('kvm')) badges.push(_badge('/dev/kvm', 'badge-blue'));
    if (caps.includes('dri')) badges.push(_badge('/dev/dri', 'badge-blue'));
    if (caps.includes('nvidia')) badges.push(_badge('NVIDIA', 'badge-blue'));
    for (const dep of _systemRequires(pkg)) badges.push(_badge(_systemLabel(dep), 'badge-blue'));
    return badges.join(' ');
}

const GPU_VENDOR_LABELS = { intel: 'Intel', amd: 'AMD', nvidia: 'NVIDIA' };

/** Hardware-transcoding state of a package (`capabilities: ["dri"]` / `["nvidia"]`).
 *  The core probes the host; a missing GPU costs speed, never the install. */
function _gpuText(pkg) {
    const caps = _capabilities(pkg);
    const wanted = ['dri', 'nvidia'].filter((cap) => caps.includes(cap));
    if (!wanted.length) return null;
    const state = pkg.gpu || pkg.gpu_status || null;
    const vendor = GPU_VENDOR_LABELS[(state && state.vendor) || ''] || '';
    if (!state) {
        return { tone: 'var(--text-3)', text: 'Hardware transcoding: the GPU is probed when this package installs.' };
    }
    if (state.applied) {
        const parts = [];
        if (state.runtime === 'nvidia') parts.push('NVIDIA GPU (NVENC)');
        if ((state.devices || []).some((node) => String(node).startsWith('/dev/dri'))) {
            parts.push(`${vendor ? `${vendor} ` : ''}GPU on /dev/dri (VAAPI/QuickSync)`);
        }
        return { tone: 'var(--ui-accent)', text: `Hardware transcoding available: ${parts.join(' + ') || 'GPU'} — enable it in the app's own settings.` };
    }
    return {
        tone: 'var(--text-3)',
        text: `Hardware transcoding requested but unavailable on this NAS (${state.reason || 'no GPU'}) — the package still works, transcoding falls back to the CPU.`,
    };
}

/** One block: the hardware badges plus why the host can (not) accelerate it. */
function _capabilityNotes(pkg) {
    const caps = _capabilities(pkg);
    const gpu = _gpuText(pkg);
    const hasKvm = caps.includes('kvm');
    if (!hasKvm && !gpu) return '';
    const lines = [];
    if (hasKvm) {
        lines.push('<div style="font-size:11px;color:var(--text-3);margin-top:4px;">Requires /dev/kvm (hardware virtualization); falls back to slow software emulation without it.</div>');
    }
    if (gpu) {
        lines.push(`<div data-testid="pkg-gpu-status" style="font-size:11px;color:${gpu.tone};margin-top:4px;">${escapeHtml(gpu.text)}</div>`);
    }
    return `<div style="font-size:11px;color:var(--text-3);margin-top:4px;">${_capabilityBadges(pkg)}</div>${lines.join('')}`;
}

function _statusBadge(status) {
    const cls = status === 'running' ? 'badge-green'
        : status === 'ready' ? 'badge-green'
        : status === 'error' ? 'badge-red'
            : status === 'not_configured' ? 'badge-blue' : 'badge-yellow';
    return _badge(status || 'unknown', cls);
}

// A container can be "running" and unhealthy at the same time, so the health
// reported by `docker compose ps` is shown next to the project status.
function _healthBadge(health) {
    if (health === 'healthy') return ` ${_badge('healthy', 'badge-green')}`;
    if (health === 'unhealthy') return ` ${_badge('unhealthy', 'badge-red')}`;
    if (health === 'starting') return ` ${_badge('starting', 'badge-yellow')}`;
    return '';
}

// ── Active job state ────────────────────────────────────────────────────────

function _jobBusy(pkgId) {
    return !!_pkg.job && _pkg.job.packageId === pkgId;
}

function _jobBlocks(pkgId) {
    return !!_pkg.job && _pkg.job.packageId !== pkgId;
}

function _disabledAttr(pkgId) {
    return _jobBusy(pkgId) || _jobBlocks(pkgId)
        ? ' disabled title="Another package operation is running"'
        : '';
}

function _busyLabel(pkgId) {
    if (!_jobBusy(pkgId)) return '';
    const title = JOB_TITLES[_pkg.job.kind] || 'Working';
    return `<span data-testid="pkg-busy-${escapeAttr(pkgId)}" class="ui-tag is-warn">${escapeHtml(title)}…</span>`;
}

export async function renderPackagesPage(body) {
    // A re-render destroys the banner element hosting the inline task row.
    if (_pkg.task) { _pkg.task.dismiss(); _pkg.task = null; }
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'packages',
        title: 'Packages',
        subtitle: 'Signed catalog, installed apps and sources.',
        icon: 'package',
        sections: TABS.map(({ id, label, title, subtitle }) => ({
            id, label, title, subtitle, testId: `pkg-tab-${id}`,
        })),
        note: 'Native packages run with EthOS privileges — install only signed sources.',
    });

    const toolbar = document.createElement('div');
    toolbar.className = 'ui-toolbar';
    toolbar.id = 'pkgToolbar';
    toolbar.innerHTML = `
        <div class="pkg-search" id="pkgSearchWrap">
            ${uiIcon('search', ICON_SIZES.lg)}
            <input id="pkgSearch" class="ui-input pkg-search-input" data-testid="pkg-search-input" type="search"
                   placeholder="Search packages…" aria-label="Search packages" value="${escapeAttr(_pkg.search)}">
        </div>
        <div class="ui-row">
            <span id="pkgTabCount" class="ui-tag" data-testid="pkg-tab-count" hidden></span>
            <select id="pkgChannel" class="ui-input" data-testid="pkg-channel" aria-label="Package channel"
                    title="Show packages from one release channel" style="max-width:130px;padding:4px 8px;">
                <option value="">All channels</option>
                <option value="stable">Stable only</option>
                <option value="beta">Beta only</option>
            </select>
            <button class="ui-btn small primary" id="pkgUpdateAllBtn" data-testid="pkg-update-all"
                    title="Update every package with a newer version" hidden>${uiIcon('arrowUp', ICON_SIZES.sm)} Update all</button>
            <button class="ui-btn small" id="pkgRefreshBtn" data-testid="pkg-refresh-btn">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
        </div>`;

    const filterBar = document.createElement('div');
    filterBar.id = 'pkgFilterBar';
    filterBar.className = 'ui-row';

    const banner = document.createElement('div');
    banner.id = 'pkgJobBanner';
    banner.className = 'ui-callout info';
    banner.hidden = true;
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-live', 'polite');

    shell.main.insertBefore(toolbar, shell.view);
    shell.main.insertBefore(filterBar, shell.view);
    shell.main.insertBefore(banner, shell.view);

    toolbar.querySelector('#pkgSearch')?.addEventListener('input', (ev) => {
        _pkg.search = ev.target.value;
        _renderContent();
    });
    toolbar.querySelector('#pkgRefreshBtn')?.addEventListener('click', () => _loadAll(true));
    toolbar.querySelector('#pkgUpdateAllBtn')?.addEventListener('click', () => _updateAll());
    toolbar.querySelector('#pkgChannel')?.addEventListener('change', (ev) => {
        _pkg.channel = ev.target.value;
        _renderContent();
    });

    shell.onSection((id) => {
        _pkg.tab = id;
        _syncToolbar();
        _renderContent();
    });

    try {
        const me = await apiJsonFetch('/api/auth/me');
        _pkg.isAdmin = me?.role === 'admin';
    } catch (err) {
        logError('Packages: could not read the current role', err?.detail || err?.message);
    }

    await _loadAll();
    await _resumeJob();
    shell.setActive(TABS.some((tab) => tab.id === _pkg.tab) ? _pkg.tab : 'available');
}

async function _loadAll(force = false) {
    if (_pkg.loading) return;
    _pkg.loading = true;
    const content = shell?.view;
    const refresh = shell?.root.querySelector('#pkgRefreshBtn');
    if (refresh) refresh.disabled = true;
    try {
        const [catalog, installed, sources] = await Promise.all([
            apiJsonFetch(
                force && _pkg.isAdmin ? '/api/packages/registry/refresh' : '/api/packages/registry/browse',
                force && _pkg.isAdmin ? { method: 'POST' } : undefined,
            ),
            apiJsonFetch('/api/packages'),
            apiJsonFetch('/api/packages/registry/sources'),
        ]);
        _pkg.catalog = catalog.packages || [];
        _pkg.installed = installed.packages || installed.items || [];
        _pkg.sources = sources.sources || [];
        _pkg.updates = _pkg.catalog.filter((p) => p.update_available);

        const statuses = {};
        await Promise.all(_pkg.installed.map(async (pkg) => {
            try {
                const status = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkg.id)}/status`);
                statuses[pkg.id] = { status: status.status, health: status.health || 'none' };
            } catch {
                statuses[pkg.id] = { status: 'unknown', health: 'none' };
            }
        }));
        _pkg.statuses = statuses;

        const count = shell?.root.querySelector('#pkgTabCount');
        if (count) {
            count.textContent = _pkg.updates.length
                ? `${_pkg.updates.length} update${_pkg.updates.length === 1 ? '' : 's'}`
                : '';
            count.hidden = !_pkg.updates.length;
        }
        _renderFilterBar();
        _syncToolbar();
        _syncUpdateAllButton();
        _renderContent();
    } catch (err) {
        logError('Packages: catalog load failed', err?.detail || err?.message);
        if (content) {
            content.innerHTML = errorState({ detail: err.detail || err.message });
            wireStateActions(content, { retry: () => _loadAll(true) });
        }
    } finally {
        _pkg.loading = false;
        if (refresh) refresh.disabled = false;
    }
}

function _categories() {
    return [...new Set(_pkg.catalog.map((p) => p.category).filter(Boolean))].sort();
}

function _renderFilterBar() {
    const bar = shell?.root.querySelector('#pkgFilterBar');
    if (!bar) return;
    const cats = _categories();
    bar.innerHTML = cats.length
        ? `<button class="ui-chip${_pkg.category === '' ? ' is-active' : ''}" data-cat="">All</button>`
            + cats.map((cat) => `<button class="ui-chip${_pkg.category === cat ? ' is-active' : ''}" data-cat="${escapeAttr(cat)}">${escapeHtml(cat)}</button>`).join('')
        : '';
    bar.querySelectorAll('[data-cat]').forEach((btn) => btn.addEventListener('click', () => {
        _pkg.category = btn.dataset.cat;
        _renderFilterBar();
        _syncToolbar();
        _renderContent();
    }));
}

// Search and category chips describe the catalog only; on Sources they would
// just add noise. Keep the refresh action reachable from every tab.
function _syncToolbar() {
    const root = shell?.root;
    if (!root) return;
    const catalogTab = _pkg.tab !== 'sources' && _pkg.tab !== 'pwa' && _pkg.tab !== 'browser' && _pkg.tab !== 'settings';
    const search = root.querySelector('#pkgSearchWrap');
    if (search) search.hidden = !catalogTab;
    const filters = root.querySelector('#pkgFilterBar');
    if (filters) filters.hidden = !catalogTab || !filters.childElementCount;
}

// The "Update all" entry point sits in the toolbar so it is reachable from
// every tab; it disappears when nothing is pending (or for non-admins).
function _syncUpdateAllButton() {
    const btn = shell?.root.querySelector('#pkgUpdateAllBtn');
    if (!btn) return;
    const total = _pkg.updates.length;
    const queue = _pkg.updateAll;
    btn.hidden = !_pkg.isAdmin || (!total && !queue);
    btn.disabled = !!_pkg.job || !!queue;
    if (queue) {
        const index = Math.min(queue.done + 1, queue.total);
        btn.innerHTML = `${uiIcon('refresh', ICON_SIZES.sm)} Updating ${index}/${queue.total}…`;
        btn.title = queue.name ? `Updating ${queue.name}` : 'Updating packages';
    } else {
        btn.innerHTML = `${uiIcon('arrowUp', ICON_SIZES.sm)} Update all${total ? ` (${total})` : ''}`;
        btn.title = 'Update every package with a newer version';
    }
}

function _matches(pkg) {
    if (_pkg.channel && String(pkg.channel || 'stable') !== _pkg.channel) return false;
    if (_pkg.category && pkg.category !== _pkg.category) return false;
    const needle = _pkg.search.trim().toLowerCase();
    if (!needle) return true;
    const haystack = [pkg.id, _pkgName(pkg), _pkgDesc(pkg), pkg.category, pkg.author].join(' ').toLowerCase();
    return haystack.includes(needle);
}

function _renderContent() {
    const content = shell?.view;
    if (!content) return;
    if (_pkg.tab === 'installed') {
        _renderInstalled(content);
    } else if (_pkg.tab === 'updates') {
        _renderUpdates(content);
    } else if (_pkg.tab === 'pwa') {
        _renderPwa(content);
    } else if (_pkg.tab === 'browser') {
        _renderBrowser(content);
    } else if (_pkg.tab === 'sources') {
        _renderSources(content);
    } else if (_pkg.tab === 'settings') {
        _renderPackageSettings(content);
    } else {
        _renderCatalog(content);
    }
}

// Package settings — default data folder for Docker-backed packages (ticket 620,
// EPIC 613; moved from Settings → Packages). Backend /api/packages/settings untouched.
async function _renderPackageSettings(content) {
    const admin = _pkg.isAdmin;
    const data = admin
        ? await apiJsonFetch('/api/packages/settings').catch((err) => {
            logError('Packages: package defaults unavailable', err?.detail || err?.message);
            return null;
        })
        : null;
    if (_pkg.tab !== 'settings' || shell?.view !== content) return;

    const current = data?.data_root || '';
    const fallback = data?.default_data_root || '';
    const custom = Boolean(data?.custom);
    content.innerHTML = `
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
            const result = await apiJsonFetch('/api/packages/settings', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ data_root: value }),
            });
            addNotification(result.custom
                ? `Default package data folder: ${result.data_root}`
                : 'Default package data folder reset to the built-in location', 'success');
            _renderContent();
        } catch (err) {
            logError('Packages: could not save the package data folder', err?.detail || err?.message);
            addNotification(`Could not save: ${err?.detail || err?.message || 'Unknown error'}`, 'error');
        }
    };
    content.querySelector('[data-action="pkg-data-save"]')?.addEventListener('click', () => {
        const input = content.querySelector('[data-testid="pkg-data-root"]');
        save(input?.value?.trim() || '');
    });
    content.querySelector('[data-action="pkg-data-browse"]')?.addEventListener('click', async () => {
        const input = content.querySelector('[data-testid="pkg-data-root"]');
        const picked = await pickFolder({
            title: 'Default folder for package data',
            startPath: input?.value?.trim() || '/mnt',
            roots: ['/home', '/mnt', '/media'],
        });
        if (picked && input) input.value = picked;
    });
    content.querySelector('[data-action="pkg-data-reset"]')?.addEventListener('click', () => save(''));
}

function _renderCatalog(content) {
    // Browser extension packages live on their own tab (download-only, never
    // installed on the NAS — EPIC ethos-nas#604); keep them out of Available.
    const packages = _pkg.catalog.filter((p) => !p.browser && _matches(p));
    if (!_pkg.sources.length) {
        content.innerHTML = emptyState({
            icon: 'package',
            title: 'No package sources yet',
            hint: 'Add a signed repository to browse packages.',
            action: { label: 'Add source', id: 'add-source' },
        });
        wireStateActions(content, { 'add-source': () => _addSourceDialog() });
        return;
    }
    if (!packages.length) {
        content.innerHTML = emptyState({ icon: 'search', title: 'No packages match', hint: 'Try another search or category.' });
        return;
    }
    const hasFilters = !!_pkg.search.trim() || !!_pkg.category || !!_pkg.channel;
    let carouselHtml = '';
    if (!hasFilters) {
        const carouselCandidates = _pkg.catalog.filter(p => !p.browser && (p.added_at || p.updated_at));
        const carouselPkgs = carouselCandidates
            .sort((a, b) => {
                const aDate = new Date(a.updated_at || a.added_at || 0).getTime();
                const bDate = new Date(b.updated_at || b.added_at || 0).getTime();
                if (bDate !== aDate) return bDate - aDate;
                const aAdded = new Date(a.added_at || 0).getTime();
                const bAdded = new Date(b.added_at || 0).getTime();
                if (bAdded !== aAdded) return bAdded - aAdded;
                return _pkgName(a).localeCompare(_pkgName(b));
            })
            .slice(0, 10);
        if (carouselPkgs.length) {
            carouselHtml = `<section class="pkg-carousel-section" data-testid="pkg-carousel-section">
                <h3 class="ui-subhead">New & recently updated</h3>
                <div class="pkg-carousel-wrap">
                    <button class="pkg-carousel-btn prev" aria-label="Previous" data-action="carousel-prev">‹</button>
                    <div class="pkg-carousel" data-testid="pkg-carousel">
                        ${carouselPkgs.map(_carouselCard).join('')}
                    </div>
                    <button class="pkg-carousel-btn next" aria-label="Next" data-action="carousel-next">›</button>
                </div>
            </section>`;
        }
    }
    content.innerHTML = `${carouselHtml}<div id="pkgAvailableGrid" data-testid="pkg-available-grid" class="ui-grid">
        ${packages.map(_card).join('')}</div>`;
    content.querySelectorAll('[data-card-id]').forEach((card) => {
        card.addEventListener('click', (ev) => {
            if (ev.target.closest('button')) return;
            _openDetail(card.dataset.cardId);
        });
    });
    const wrap = content.querySelector('.pkg-carousel-wrap');
    if (wrap) {
        const carousel = wrap.querySelector('.pkg-carousel');
        const prevBtn = wrap.querySelector('[data-action="carousel-prev"]');
        const nextBtn = wrap.querySelector('[data-action="carousel-next"]');
        if (prevBtn && carousel) {
            prevBtn.addEventListener('click', () => {
                carousel.scrollBy({ left: -carousel.clientWidth, behavior: 'smooth' });
            });
        }
        if (nextBtn && carousel) {
            nextBtn.addEventListener('click', () => {
                carousel.scrollBy({ left: carousel.clientWidth, behavior: 'smooth' });
            });
        }
    }
    content.querySelectorAll('[data-install]').forEach((btn) => {
        btn.addEventListener('click', () => _install(btn.dataset.install));
    });
    content.querySelectorAll('[data-update]').forEach((btn) => {
        btn.addEventListener('click', () => _update(btn.dataset.update));
    });
    content.querySelectorAll('[data-uninstall]').forEach((btn) => {
        btn.addEventListener('click', () => _uninstall(btn.dataset.uninstall));
    });
}

// One source for a package's install/update/uninstall actions (#407): the
// Available cards, the Updates rows and the Installed table all build their
// action set here, so no tab can drift into offering Update without Uninstall.
function _uninstallBtn(pkg, prefix = 'pkg-card') {
    if (!_pkg.isAdmin) return '';
    return `<button class="ui-btn small danger" data-uninstall="${escapeAttr(pkg.id)}" data-testid="${prefix}-uninstall-${escapeAttr(pkg.id)}"${_disabledAttr(pkg.id)}>Uninstall</button>`;
}

function _updateBtn(pkg, { label = null, available = pkg.update_available } = {}) {
    if (!_pkg.isAdmin || !available) return '';
    const text = label ?? `Update → v${escapeHtml(pkg.version)}`;
    return `<button class="ui-btn small primary" data-update="${escapeAttr(pkg.id)}" data-testid="pkg-update-${escapeAttr(pkg.id)}"${_disabledAttr(pkg.id)}>${text}</button>`;
}

/** Action set for one package: busy label, Install / Update (+ Uninstall on
 *  the Updates tab) / Installed tag. `withUninstall` keeps Uninstall next to
 *  Update for rows that are not full cards (issue 407). */
function _pkgActions(pkg, { withUninstall = false } = {}) {
    if (_jobBusy(pkg.id)) {
        return `<div class="ui-row">${_busyLabel(pkg.id)}${_uninstallBtn(pkg)}</div>`;
    }
    if (pkg.installed) {
        const update = _updateBtn(pkg);
        if (update) {
            return withUninstall ? `<div class="ui-row">${update}${_uninstallBtn(pkg)}</div>` : update;
        }
        return `<div class="ui-row"><span class="ui-tag is-ok">Installed v${escapeHtml(pkg.installed_version || '')}</span>${_uninstallBtn(pkg)}</div>`;
    }
    if (!_pkg.isAdmin) return '<span class="ui-tag">Admin required</span>';
    return `<button class="ui-btn small primary" data-install="${escapeAttr(pkg.id)}" data-testid="pkg-install-${escapeAttr(pkg.id)}"${_disabledAttr(pkg.id)}>Install</button>`;
}

function _card(pkg) {
    const action = _pkgActions(pkg);
    const caps = _capabilityBadges(pkg);
    const meta = `${pkg.source_name || pkg.source || ''}${pkg.author ? ` · ${pkg.author}` : ''}`;
    const channelBadge = pkg.channel && pkg.channel !== 'stable'
        ? `<span class="ui-tag is-warn" title="Release channel">${escapeHtml(pkg.channel)}</span>`
        : '';
    return `
        <article data-card-id="${escapeAttr(pkg.id)}" data-testid="pkg-card-${escapeAttr(pkg.id)}" class="ui-panel ui-card pkg-card">
            <div class="pkg-card-head">
                <div class="ui-card-icon">${_icon(pkg, 28)}</div>
                <div class="pkg-card-title">
                    <h2>${escapeHtml(_pkgName(pkg))}</h2>
                    <p class="ui-muted">v${escapeHtml(pkg.version)} · ${escapeHtml(pkg.category || 'other')}${channelBadge ? ' · ' + channelBadge : ''}</p>
                    <div class="pkg-card-caps">${caps}</div>
                </div>
                ${_trustBadge(pkg)}
            </div>
            <p class="ui-muted pkg-card-desc">${escapeHtml(_pkgDesc(pkg))}</p>
            <p class="ui-muted pkg-card-meta" title="${escapeAttr(meta)}">${escapeHtml(meta)}</p>
            <div class="pkg-card-foot">${action}</div>
        </article>`;
}

function _daysSince(iso) {
    if (!iso) return Infinity;
    const d = new Date(iso);
    if (isNaN(d)) return Infinity;
    return Math.floor((Date.now() - d.getTime()) / 86400000);
}

function _relativeDate(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d)) return '';
    const diff = Date.now() - d.getTime();
    const sec = Math.floor(diff / 1000);
    if (sec < 60) return 'just now';
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min} minute${min !== 1 ? 's' : ''} ago`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr} hour${hr !== 1 ? 's' : ''} ago`;
    const days = Math.floor(hr / 24);
    if (days < 30) return `${days} day${days !== 1 ? 's' : ''} ago`;
    const months = Math.floor(days / 30);
    if (months < 12) return `${months} month${months !== 1 ? 's' : ''} ago`;
    const years = Math.floor(months / 12);
    return `${years} year${years !== 1 ? 's' : ''} ago`;
}

function _carouselCard(pkg) {
    const isNew = pkg.added_at && _daysSince(pkg.added_at) <= 14;
    const isUpdated = pkg.updated_at && _daysSince(pkg.updated_at) <= 14;
    let badge = '';
    if (isNew) {
        badge = `<span class="ui-tag is-info">New</span>`;
    } else if (isUpdated) {
        badge = `<span class="ui-tag is-warn">Updated</span>`;
    }
    const dateIso = pkg.updated_at || pkg.added_at;
    const relDate = _relativeDate(dateIso);
    return `
        <article data-card-id="${escapeAttr(pkg.id)}" data-testid="pkg-carousel-card-${escapeAttr(pkg.id)}" class="ui-panel ui-card pkg-card pkg-carousel-card">
            <div class="pkg-card-head">
                <div class="ui-card-icon">${_icon(pkg, 28)}</div>
                <div class="pkg-card-title">
                    <h2>${escapeHtml(_pkgName(pkg))}</h2>
                    <p class="ui-muted">v${escapeHtml(pkg.version)}</p>
                </div>
                ${badge}
            </div>
            <p class="ui-muted pkg-card-desc">${escapeHtml(_pkgDesc(pkg).slice(0, 120))}</p>
            <p class="ui-muted pkg-card-meta">${relDate}</p>
        </article>`;
}

// ── Phone apps shelf (#324) ─────────────────────────────────────────────
// One card per core PWA: open link, copy link, add-to-homescreen instructions
// and a local "installed" pin. Only shared .ui-*/.pkg-card-* classes — no
// style injection, no hardcoded colours (docs/app-ui.md).
function _renderPwa(content) {
    content.innerHTML = `<div class="ui-grid" data-testid="pkg-pwa-grid">
        ${PWA_APPS.map(_pwaCard).join('')}</div>
        <p class="ui-muted">Phone apps are installable web apps served by this NAS — open the link on your phone and add it to the home screen.</p>`;
    content.querySelectorAll('[data-pwa-copy]').forEach((btn) => btn.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(btn.dataset.pwaCopy);
            addNotification('Link copied to clipboard', 'success');
        } catch (err) {
            logError('Packages: could not copy the app link', err?.detail || err?.message);
        }
    }));
    content.querySelectorAll('[data-pwa-pin]').forEach((btn) => btn.addEventListener('click', () => {
        const id = btn.dataset.pwaPin;
        _pwaSetPinned(id, !_pwaPinned().includes(id));
        _renderContent();
    }));
}

function _pwaCard(app) {
    const url = `${location.origin}${app.path}`;
    const pinned = _pwaPinned().includes(app.id);
    return `
        <article class="ui-panel ui-card pkg-card" data-testid="pkg-pwa-card-${escapeAttr(app.id)}">
            <div class="pkg-card-head">
                <div class="ui-card-icon">${uiIcon(app.icon, 26)}</div>
                <div class="pkg-card-title">
                    <h2>${escapeHtml(app.name)}</h2>
                    <div class="pkg-card-caps">
                        ${pinned ? '<span class="ui-tag is-ok" data-testid="pkg-pwa-installed">Installed on this browser</span>' : ''}
                        <span class="ui-tag">${escapeHtml(app.path)}</span>
                    </div>
                </div>
            </div>
            <p class="ui-muted pkg-card-desc">${escapeHtml(app.description)}</p>
            <div class="pkg-card-foot ui-row">
                <a class="ui-btn small primary" href="${escapeAttr(app.path)}" target="_blank" rel="noopener" data-testid="pkg-pwa-open-${escapeAttr(app.id)}" title="Open ${escapeAttr(app.path)} in a new tab">${uiIcon('link', ICON_SIZES.sm)} Open</a>
                <button class="ui-btn small" data-pwa-copy="${escapeAttr(url)}" data-testid="pkg-pwa-copy-${escapeAttr(app.id)}" title="Copy the install link">Copy link</button>
                <button class="ui-btn small" data-pwa-pin="${escapeAttr(app.id)}" data-testid="pkg-pwa-pin-${escapeAttr(app.id)}">${pinned ? 'Unmark installed' : 'Mark as installed'}</button>
            </div>
            <details class="pkg-card-install">
                <summary>Install on your phone</summary>
                <ol class="ui-muted">
                    <li>Open the link above in your phone browser (same network, or through your VPN).</li>
                    <li>Log in with your EthOS account.</li>
                    <li>Browser menu → “Add to Home Screen” — the app installs and opens like a native one.</li>
                </ol>
            </details>
        </article>`;
}

// ── Browser apps shelf (EPIC ethos-nas#604) ─────────────────────────────
// Catalog-driven cards for download-only browser extension packages: the zip
// is for the operator's browser, never for the NAS, so a card offers Download
// instead of Install. Same .ui-*/.pkg-card-* vocabulary as every other shelf.
const BROWSER_LABELS = { chrome: 'Chrome', edge: 'Edge', firefox: 'Firefox', opera: 'Opera', brave: 'Brave' };

function _browserLabel(target) {
    return BROWSER_LABELS[String(target || '').toLowerCase()] || 'Browser';
}

function _renderBrowser(content) {
    const packages = _pkg.catalog.filter((p) => p.browser);
    if (!_pkg.sources.length) {
        // pi-lens-ignore: no-inner-html-js, no-inner-html -- templates escape every interpolated value (frontend contract)
        content.innerHTML = emptyState({
            icon: 'package',
            title: 'No package sources yet',
            hint: 'Add a signed repository to browse packages.',
            action: { label: 'Add source', id: 'add-source' },
        });
        wireStateActions(content, { 'add-source': () => _addSourceDialog() });
        return;
    }
    if (!packages.length) {
        // pi-lens-ignore: no-inner-html-js, no-inner-html -- templates escape every interpolated value (frontend contract)
        content.innerHTML = emptyState({ icon: 'download', title: 'No browser apps', hint: 'The signed catalog has no browser extensions yet.' });
        return;
    }
    // pi-lens-ignore: no-inner-html-js, no-inner-html -- templates escape every interpolated value (frontend contract)
    content.innerHTML = `<div class="ui-grid" data-testid="pkg-browser-grid">
        ${packages.map(_browserCard).join('')}</div>
        <p class="ui-muted">Browser extensions run in your browser, not on this NAS — download the zip, unpack it and load it via chrome://extensions (Developer mode → “Load unpacked”).</p>`;
    content.querySelectorAll('[data-card-id]').forEach((card) => {
        card.addEventListener('click', (ev) => {
            if (ev.target.closest('a') || ev.target.closest('button')) return;
            _openDetail(card.dataset.cardId);
        });
    });
}

function _browserCard(pkg) {
    const b = pkg.browser || {};
    const label = `Download for ${_browserLabel(b.target)}`;
    const sha = String(b.sha256 || '');
    return `
        <article data-card-id="${escapeAttr(pkg.id)}" data-testid="pkg-card-${escapeAttr(pkg.id)}" class="ui-panel ui-card pkg-card">
            <div class="pkg-card-head">
                <div class="ui-card-icon">${_icon(pkg, 28)}</div>
                <div class="pkg-card-title">
                    <h2>${escapeHtml(_pkgName(pkg))}</h2>
                    <p class="ui-muted">v${escapeHtml(pkg.version)} · ${escapeHtml(pkg.category || 'other')}</p>
                    <div class="pkg-card-caps"><span class="ui-tag is-info" data-testid="pkg-browser-target-${escapeAttr(pkg.id)}">${escapeHtml(_browserLabel(b.target))} extension</span></div>
                </div>
                ${_trustBadge(pkg)}
            </div>
            <p class="ui-muted pkg-card-desc">${escapeHtml(_pkgDesc(pkg))}</p>
            <div class="pkg-card-foot ui-row">
                <a class="ui-btn small primary" href="${escapeAttr(b.url || '#')}" download data-testid="pkg-browser-download-${escapeAttr(pkg.id)}" title="Download the extension zip (sha256 ${escapeAttr(sha)})">${uiIcon('download', ICON_SIZES.sm)} ${label}</a>
            </div>
            ${sha ? `<p class="ui-muted" style="font-size:11px;margin-top:6px;" title="SHA-256 of the signed artifact">sha256:${escapeHtml(sha.slice(0, 12))}…</p>` : ''}
        </article>`;
}

async function _openBrowserDetail(pkg) {
    const detail = await _fetchDetail(pkg) || pkg;
    const b = detail.browser || {};
    const label = `Download for ${_browserLabel(b.target)}`;
    const body = `
        <div style="display:flex;gap:12px;align-items:center;margin-bottom:12px;">
            <div style="width:48px;height:48px;display:flex;align-items:center;justify-content:center;background:var(--surface-2);border-radius:12px;">${_icon(detail, 34)}</div>
            <div>
                <div style="font-size:16px;font-weight:700;">${escapeHtml(_pkgName(detail))}</div>
                <div style="font-size:12px;color:var(--text-3);">v${escapeHtml(detail.version)} · ${escapeHtml(detail.author || 'unknown')} · ${_trustBadge(detail)}</div>
            </div>
        </div>
        <p style="font-size:13px;line-height:1.55;color:var(--text-2);">${escapeHtml(_pkgDesc(detail))}</p>
        ${detail.changelog ? `<p style="font-size:12px;color:var(--text-2);white-space:pre-wrap;">${escapeHtml(detail.changelog)}</p>` : ''}
        <div class="ui-panel-body" style="margin-top:10px;">
            <a class="ui-btn small primary" href="${escapeAttr(b.url || '#')}" download data-testid="pkg-browser-download-detail-${escapeAttr(detail.id)}" title="SHA-256: ${escapeAttr(String(b.sha256 || ''))}">${uiIcon('download', ICON_SIZES.sm)} ${label}</a>
            ${b.sha256 ? `<div style="font-size:11px;color:var(--text-3);margin-top:6px;word-break:break-all;">sha256: ${escapeHtml(String(b.sha256))}</div>` : ''}
        </div>
        <ol class="ui-muted" style="font-size:12px;line-height:1.6;margin:10px 0 0;padding-left:18px;">
            <li>Download the zip and unpack it to a folder.</li>
            <li>Open <code>chrome://extensions</code> (or your browser's extension page).</li>
            <li>Enable <strong>Developer mode</strong>, then choose <strong>“Load unpacked”</strong> and select the unpacked folder.</li>
        </ol>
        <div style="font-size:12px;color:var(--text-3);margin-top:8px;">Source: ${escapeHtml(detail.source_name || detail.source || '')}${detail.key_id ? ` · key ${escapeHtml(detail.key_id)}` : ''}</div>`;
    await showFormModal({ title: detail.name, width: '620px', confirmLabel: 'Close', bodyHtml: body });
}

// A short, collapsed "what's changing" note for an update card (issue 406).
// The catalog entry carries the new version's `changelog`; the card shows only
// its first few lines (the detail dialog has the full text) behind a toggle.
// An entry without a changelog renders no section at all — never "undefined".
function _updateChangelog(pkg) {
    const lines = String(pkg.changelog || '').split('\n').map((line) => line.trim()).filter(Boolean);
    if (!lines.length) return '';
    let excerpt = lines.slice(0, 3).join(' ');
    if (excerpt.length > 320) excerpt = `${excerpt.slice(0, 320).trimEnd()}…`;
    return `
        <details data-testid="pkg-update-changelog-${escapeAttr(pkg.id)}" style="margin-top:4px;">
            <summary style="cursor:pointer;font-size:12px;color:var(--ui-accent);">What's changing?</summary>
            <p class="ui-muted" style="font-size:12px;line-height:1.5;margin:4px 0 0;">${escapeHtml(excerpt)}</p>
        </details>`;
}

function _renderUpdates(content) {
    const updates = _pkg.updates.filter(_matches);
    if (!updates.length) {
        content.innerHTML = emptyState({ icon: 'refresh', title: 'Everything is up to date', hint: 'New versions will appear here after a catalog refresh.' });
        return;
    }
    content.innerHTML = `<div class="ui-list">
        ${updates.map((pkg) => `
            <div class="ui-panel" data-testid="pkg-update-row-${escapeAttr(pkg.id)}" style="display:flex;align-items:center;gap:12px;">
                <div>${_icon(pkg, 26)}</div>
                <div style="flex:1;min-width:0;">
                    <h2>${escapeHtml(pkg.name)}</h2>
                    <p class="ui-muted">${escapeHtml(pkg.installed_version || '')} → ${escapeHtml(pkg.version)} · ${escapeHtml(pkg.source_name || '')}</p>
                    ${_updateChangelog(pkg)}
                </div>
                ${_pkgActions(pkg, { withUninstall: true })}
            </div>`).join('')}
    </div>`;
    content.querySelectorAll('[data-update]').forEach((btn) => btn.addEventListener('click', () => _update(btn.dataset.update)));
    content.querySelectorAll('[data-uninstall]').forEach((btn) => btn.addEventListener('click', () => _uninstall(btn.dataset.uninstall)));
}

function _renderInstalled(content) {
    if (!_pkg.installed.length) {
        content.innerHTML = emptyState({ icon: 'package', title: 'No packages installed', hint: 'Install one from the Available tab.' });
        return;
    }
    content.innerHTML = `<div class="ui-table-wrap"><table class="ui-table" data-testid="pkg-installed-list">
        <thead><tr><th>Package</th><th>Version</th><th>Status</th><th>Source</th><th class="actions">Actions</th></tr></thead>
        <tbody>${_pkg.installed.map(_installedRow).join('')}</tbody></table></div>`;
    content.querySelectorAll('[data-action]').forEach((btn) => btn.addEventListener('click', () => _action(btn.dataset.id, btn.dataset.action)));
    content.querySelectorAll('[data-uninstall]').forEach((btn) => btn.addEventListener('click', () => _uninstall(btn.dataset.uninstall)));
    content.querySelectorAll('[data-update]').forEach((btn) => btn.addEventListener('click', () => _update(btn.dataset.update)));
    content.querySelectorAll('[data-open-ui]').forEach((btn) => btn.addEventListener('click', () => _openUi(btn.dataset.openUi)));
    content.querySelectorAll('[data-open-logs]').forEach((btn) => btn.addEventListener('click', () => openLogs({ app: `pkg:${btn.dataset.openLogs}` })));
    content.querySelectorAll('[data-settings]').forEach((btn) => btn.addEventListener('click', () => _editSettings(btn.dataset.settings)));
    content.querySelectorAll('[data-resources]').forEach((btn) => btn.addEventListener('click', () => _showResources(btn.dataset.resources)));
    void _renderOrphanData(content);
}

// Install-time settings a package declares in its manifest (admin login, host,
// secrets). Values are stored with the package record and reach the service as
// `${ENV}` interpolation in the signed compose file.
function _settingDefs(pkg) {
    return Array.isArray(pkg && pkg.settings)
        ? pkg.settings.filter((item) => item && item.key && item.env)
        : [];
}

function _hasSettings(pkg) {
    return _settingDefs(pkg).length > 0 || !!(pkg && pkg.data);
}

/** Does installing need a value only the admin can supply?
 *
 * A manifest can mark a setting `required` and ship no default (a login
 * password, an API key). Installing straight from the card then sends nothing
 * and the server answers with the raw label — "Password (at least 8 characters)
 * is required" — so the card has to open the setup dialog first.
 */
function _needsSetup(pkg) {
    return _settingDefs(pkg).some((def) => def.required && !def.default);
}

/**
 * A window UI exposed on the LAN with no login of its own (`ui.auth` not
 * "package") is reachable by anyone on the network — installing one must be a
 * conscious decision, so every install path routes through the consent dialog
 * (the ack checkbox), never fires blind (issue 359).
 */
function _needsPortConsent(detail) {
    return !!(detail.ui && detail.ui.mode === 'window'
        && detail.ui.expose === 'lan' && detail.ui.auth !== 'package');
}

/** First missing or too-short value, as a message for the setup dialog. */
function _settingsProblem(pkg, values) {
    for (const def of _settingDefs(pkg)) {
        const typed = String(values[`pkg_setting_${def.key}`] ?? '');
        const value = typed !== '' ? typed : String(def.default || '');
        const label = def.label || def.key;
        if (def.required && value === '') return `${label} is required.`;
        if (value !== '' && def.min_length && value.length < def.min_length) {
            return `${label} must be at least ${def.min_length} characters.`;
        }
    }
    return null;
}

// The folder a compose service keeps its data in. EthOS mounts it at the
// manifest's `data.mount`; the default is a package-named folder in the data
// store, and the admin may pick another path under /home, /mnt or /media.
function _dataDirField(pkg, current, defaultDir) {
    if (!pkg || !pkg.data) return '';
    const label = pkg.data.label || 'Data folder';
    const value = current ? String(current) : '';
    const hint = defaultDir ? `default: ${defaultDir}` : 'default: a package folder in the EthOS data store';
    return `<div class="ui-panel" style="margin-top:10px;padding:10px 12px;">
        <div style="font-size:12px;color:var(--text-2);">
            <span style="display:block;margin-bottom:4px;">${escapeHtml(label)}</span>
            <div class="ui-row" style="align-items:stretch;">
                <input class="ui-input" style="flex:1;min-width:0;" type="text" name="pkg_data_dir"
                       data-testid="pkg-data-folder" value="${escapeAttr(value)}"
                       placeholder="${escapeAttr(hint)}" spellcheck="false" autocomplete="off">
                <button type="button" class="ui-btn small" data-testid="pkg-data-browse">${uiIcon('folder', ICON_SIZES.sm)} Choose…</button>
            </div>
            <span class="ui-muted" style="font-size:11px;">Pick a folder under /home, /mnt or /media, or type a path. Leave empty for the default; changing it does not move existing files.</span>
        </div></div>`;
}

function _wireDataDirPicker(root) {
    const button = root?.querySelector('[data-testid="pkg-data-browse"]');
    const input = root?.querySelector('[data-testid="pkg-data-folder"]');
    if (!button || !input) return;
    button.addEventListener('click', async () => {
        const picked = await pickFolder({
            title: 'Package data folder',
            startPath: input.value.trim() || '/mnt',
            roots: ['/home', '/mnt', '/media'],
        });
        if (picked) input.value = picked;
    });
}

function _settingsFields(pkg) {
    const defs = _settingDefs(pkg);
    if (!defs.length) return '';
    const current = (pkg && pkg.settings_values) || {};
    const rows = defs.map((def) => {
        const secret = def.type === 'password';
        const saved = current[def.key];
        const value = secret ? '' : String(saved !== undefined && saved !== null ? saved : (def.default || ''));
        const hint = secret
            ? (saved ? 'stored — leave blank to keep'
                : (def.default ? `default: ${def.default}` : 'no value yet'))
            : String(def.default || '');
        const limits = [def.min_length ? `min ${def.min_length}` : '',
            def.max_length ? `max ${def.max_length}` : ''].filter(Boolean).join(', ');
        return `<label style="display:block;margin-top:8px;font-size:12px;color:var(--text-2);">
            <span style="display:block;margin-bottom:4px;">${escapeHtml(def.label || def.key)}${def.required ? ' *' : ''}</span>
            <input class="ui-input" style="width:100%;" type="${secret ? 'password' : 'text'}"
                   name="pkg_setting_${escapeAttr(def.key)}" data-testid="pkg-setting-${escapeAttr(def.key)}"
                   value="${escapeAttr(value)}"
                   placeholder="${escapeAttr(hint)}" autocomplete="new-password" spellcheck="false">
            ${limits ? `<span class="ui-muted" style="font-size:11px;">${escapeHtml(limits)}</span>` : ''}
        </label>`;
    }).join('');
    return `<div class="ui-panel" style="margin-top:10px;padding:10px 12px;">
        <div style="font-weight:600;font-size:12px;margin-bottom:2px;">Settings</div>
        <div class="ui-muted" style="font-size:11px;">Passed to the service as environment variables; a stored password is never shown.</div>
        ${rows}</div>`;
}

function _collectSettings(pkg, values) {
    const settings = {};
    for (const def of _settingDefs(pkg)) {
        const raw = values[`pkg_setting_${def.key}`];
        if (raw === undefined) continue;
        const value = String(raw);
        if (def.type === 'password' && value === '') continue;  // keep the stored secret
        if (value === '' && def.default) continue;             // empty = manifest default
        settings[def.key] = value;
    }
    return settings;
}

function _formatBytes(value) {
    const bytes = Math.max(0, Number(value) || 0);
    if (bytes < 1024) return `${bytes} B`;
    const units = ['KiB', 'MiB', 'GiB', 'TiB'];
    let size = bytes / 1024;
    let unit = 0;
    while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
    return `${size.toFixed(size >= 10 ? 0 : 1)} ${units[unit]}`;
}

// State left behind by uninstalled packages. Uninstall keeps
// <DATA_DIR>/packages/data/<id> on purpose, but a removed package has no window
// left to reclaim it — this is the only place that can offer the purge.
async function _renderOrphanData(content) {
    if (!_pkg.isAdmin) return;
    let data;
    try {
        data = await apiJsonFetch('/api/packages/orphans');
    } catch {
        return;  // the list is an extra; the Installed table already rendered
    }
    if (!shell || !content.isConnected || _pkg.tab !== 'installed') return;
    const orphans = data.orphans || [];
    if (!orphans.length) return;
    const host = document.createElement('div');
    host.dataset.testid = 'pkg-orphan-data';
    host.innerHTML = `<div class="ui-panel ui-panel-body" style="margin-top:16px;">
        <h3 style="margin:0 0 6px;font-size:14px;">Unused package data</h3>
        <p class="ui-muted" style="font-size:12px;margin:0 0 10px;">
            Left behind by uninstalled packages (${escapeHtml(_formatBytes(data.total_bytes))}). Kept so a reinstall resumes with its settings.
        </p>
        <div class="ui-list">${orphans.map((item) => `
            <div class="ui-row" style="justify-content:space-between;gap:10px;">
                <div style="min-width:0;">
                    <strong>${escapeHtml(item.id)}</strong> <span class="ui-muted">· ${escapeHtml(_formatBytes(item.size_bytes))}</span>
                    ${item.label ? `<div class="ui-muted" style="font-size:11px;">${escapeHtml(item.label)}</div>` : ''}
                    <div class="path" style="font-size:11px;word-break:break-all;">${escapeHtml(item.path)}</div>
                </div>
                <button class="ui-btn small danger" data-purge-orphan="${escapeAttr(item.id)}" data-testid="pkg-purge-orphan-${escapeAttr(item.id)}">Delete</button>
            </div>`).join('')}</div></div>`;
    host.querySelectorAll('[data-purge-orphan]').forEach((btn) => {
        btn.addEventListener('click', () => _purgeOrphan(btn.dataset.purgeOrphan));
    });
    content.appendChild(host);
}

async function _purgeOrphan(pkgId) {
    const ok = await showConfirm(`Delete unused data for ${pkgId}`,
        'The package is not installed. Its remaining state will be deleted permanently.',
        { danger: true, confirmLabel: 'Delete' });
    if (!ok) return;
    try {
        const res = await apiJsonFetch(`/api/packages/orphans/${encodeURIComponent(pkgId)}`, { method: 'DELETE' });
        if (res && res.partial) {
            // #358: container-created uid-owned dirs survive the purge — surface
            // what stayed instead of a silent success.
            const kept = (res.leftovers || []).map((item) => item.path).join(', ');
            addNotification(
                `Partly deleted data for ${pkgId}: ${kept || 'some files'} could not be removed (owned by the package container's uid)`,
                'warning'
            );
        } else {
            addNotification(`Deleted leftover data for ${pkgId}`, 'success');
        }
        _renderContent();
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

function _installedRow(pkg) {
    const info = _pkg.statuses[pkg.id] || {};
    // Older records stored the bare status string; accept both shapes.
    const status = typeof info === 'string' ? info : (info.status || 'unknown');
    const health = typeof info === 'string' ? 'none' : (info.health || 'none');
    const disabled = _disabledAttr(pkg.id);
    const busyLabel = _busyLabel(pkg.id);
    // Files-only packages (native UI, no service) have nothing to start or stop.
    const hasService = (pkg.runtime || 'compose') !== 'files';
    const serviceButtons = hasService ? `
        <button class="ui-btn small" data-action="start" data-id="${escapeAttr(pkg.id)}" data-testid="pkg-action-${escapeAttr(pkg.id)}-start"${disabled} title="Start ${escapeAttr(pkg.name)}" aria-label="Start ${escapeAttr(pkg.name)}">${uiIcon('play', ICON_SIZES.sm)}</button>
        <button class="ui-btn small" data-action="restart" data-id="${escapeAttr(pkg.id)}" data-testid="pkg-action-${escapeAttr(pkg.id)}-restart"${disabled} title="Restart ${escapeAttr(pkg.name)}" aria-label="Restart ${escapeAttr(pkg.name)}">${uiIcon('refresh', ICON_SIZES.sm)}</button>
        <button class="ui-btn small" data-action="stop" data-id="${escapeAttr(pkg.id)}" data-testid="pkg-action-${escapeAttr(pkg.id)}-stop"${disabled} title="Stop ${escapeAttr(pkg.name)}" aria-label="Stop ${escapeAttr(pkg.name)}">${uiIcon('stop', ICON_SIZES.sm)}</button>` : '';
    const actions = _pkg.isAdmin ? `${serviceButtons}${_uninstallBtn(pkg, 'pkg')}` : '';
    const update = _updateBtn(pkg, {
        label: `${uiIcon('arrowUp', ICON_SIZES.sm)} Update`,
        available: _pkg.updates.some((u) => u.id === pkg.id),
    });
    const openUi = pkg.ui && (pkg.ui.mode === 'native' ? pkg.ui.entry : pkg.ui.port)
        ? `<button class="ui-btn small" data-open-ui="${escapeAttr(pkg.id)}">Open UI</button>` : '';
    const openLogsBtn = _pkg.isAdmin
        ? `<button class="ui-btn small" data-open-logs="${escapeAttr(pkg.id)}" data-testid="pkg-logs-${escapeAttr(pkg.id)}" title="Open the unified Logs app filtered to this package">Logs</button>` : '';
    const settingsBtn = _pkg.isAdmin && _hasSettings(pkg)
        ? `<button class="ui-btn small" data-settings="${escapeAttr(pkg.id)}" data-testid="pkg-settings-${escapeAttr(pkg.id)}"${disabled}>Settings</button>` : '';
    const resourcesBtn = _pkg.isAdmin
        ? `<button class="ui-btn small" data-resources="${escapeAttr(pkg.id)}" data-testid="pkg-resources-${escapeAttr(pkg.id)}" title="Show resource usage">Resources</button>` : '';
    return `
        <tr data-testid="pkg-row-${escapeAttr(pkg.id)}">
            <td><div>${_icon(pkg, 20)} ${escapeHtml(_pkgName(pkg))}</div><div class="path">${escapeHtml(pkg.id)}</div></td>
            <td class="path">${escapeHtml(pkg.version)}</td>
            <td data-testid="pkg-status-${escapeAttr(pkg.id)}">${_statusBadge(status)}${_healthBadge(health)}</td>
            <td>${escapeHtml(pkg.source_name || pkg.source || 'local')}</td>
            <td class="actions"><div class="ui-row" style="justify-content:flex-end;">${busyLabel}${openUi}${openLogsBtn}${resourcesBtn}${settingsBtn}${update}${actions}</div></td>
        </tr>`;
}

/** Catalog screenshots render through the core icon proxy: the strict CSP
 *  (`img-src 'self'`) blocks direct loads from raw.githubusercontent.com, the
 *  same way remote icons are proxied. The link still targets the original. */
function _screenshotSrc(url) {
    const u = String(url || '');
    return u.startsWith('https://') ? `/api/packages/icon?url=${encodeURIComponent(u)}` : u;
}

/** Catalogue entry merged with its manifest (the detail dialog needs both). */
async function _fetchDetail(pkg) {
    try {
        const data = await apiJsonFetch(`/api/packages/catalog/${encodeURIComponent(pkg.id)}`);
        // The detail endpoint returns the manifest nested; flatten it so the
        // dialog sees the same fields an installed record has (settings, ui…).
        const detail = { ...pkg, ...(data.manifest || {}), ...data };
        delete detail.manifest;
        return detail;
    } catch {
        return null;   // card data is enough when the detail fetch fails
    }
}

async function _openDetail(pkgId, preset = null) {
    const pkg = _pkg.catalog.find((p) => p.id === pkgId);
    if (!pkg) return;
    if (pkg.browser) {
        // Download-only extension package: no install/update/uninstall surface.
        await _openBrowserDetail(pkg);
        return;
    }
    const detail = preset || await _fetchDetail(pkg) || pkg;
    const canInstall = _pkg.isAdmin && !detail.installed && _blockedDeps(detail).length === 0;
    const canUpdate = _pkg.isAdmin && detail.update_available && _blockedDeps(detail).length === 0;
    const canUninstall = _pkg.isAdmin && detail.installed && !canUpdate;
    // A window UI with no login is reachable by anyone who can open the port;
    // installing one must be a conscious decision, not a surprise.
    const needsPortConsent = _needsPortConsent(detail);
    const confirmLabel = canUpdate ? `Update to v${detail.version}` : (canInstall ? 'Install' : (canUninstall ? 'Uninstall' : 'Close'));
    const body = `
        <div style="display:flex;gap:12px;align-items:center;margin-bottom:12px;">
            <div style="width:48px;height:48px;display:flex;align-items:center;justify-content:center;background:var(--surface-2);border-radius:12px;">${_icon(detail, 34)}</div>
            <div>
                <div style="font-size:16px;font-weight:700;">${escapeHtml(_pkgName(detail))}</div>
                <div style="font-size:12px;color:var(--text-3);">v${escapeHtml(detail.version)} · ${escapeHtml(detail.author || 'unknown')} · ${_trustBadge(detail)}</div>
                ${_capabilityNotes(detail)}
            </div>
        </div>
        <p style="font-size:13px;line-height:1.55;color:var(--text-2);">${escapeHtml(_pkgDesc(detail))}</p>
        ${canUninstall ? '<p class="ui-callout error">Uninstalling stops the containers and deletes the package directory. You choose next whether its data volumes and unused images go too.</p>' : ''}
        ${detail.changelog ? `<p style="font-size:12px;color:var(--text-2);white-space:pre-wrap;">${escapeHtml(detail.changelog)}</p>` : ''}
        <div style="font-size:12px;color:var(--text-3);">Source: ${escapeHtml(detail.source_name || detail.source || '')}${detail.key_id ? ` · key ${escapeHtml(detail.key_id)}` : ''}</div>
        ${detail.homepage ? `<div class="ui-panel-body"><a href="${escapeAttr(detail.homepage)}" target="_blank" rel="noopener" style="color:var(--ui-accent);">Homepage</a></div>` : ''}
        ${(detail.requires || []).length ? `<div style="font-size:12px;margin-top:6px;">Requires: ${detail.requires.map(escapeHtml).join(', ')}<br><button class="ui-btn small" data-testid="pkg-dep-graph-${escapeAttr(detail.id)}" style="margin-top:4px;">${uiIcon('network', ICON_SIZES.sm)} Show dependency graph</button></div>` : ''}
        ${_systemRequires(detail).length ? `<div style="font-size:12px;margin-top:6px;">System requirements: ${_systemRequires(detail).map((item) => escapeHtml(_systemLabel(item))).join(', ')}${_systemRequires(detail).includes('docker') ? ' — Docker is installed automatically when missing.' : ''}</div>` : ''}
        ${_systemWarning(detail)}
        ${_uiExposure(detail)}
        ${needsPortConsent && (canInstall || canUpdate) ? `<label style="display:flex;gap:9px;align-items:flex-start;font-size:13px;line-height:1.45;margin-top:8px;cursor:pointer;">
            <input type="checkbox" name="ack_open_port" data-testid="pkg-ack-open-port" style="margin-top:2px;">
            <div>I understand that port ${escapeHtml(String(detail.ui.port))} has no login and anyone on my network can open it.</div>
        </label>` : ''}
        ${_pythonRequires(detail).length ? `<div style="font-size:12px;margin-top:6px;">Package environment: ${_pythonRequires(detail).map(escapeHtml).join(', ')} — installed into a private virtualenv from bundled wheels, offline.</div>` : ''}
        ${canInstall ? _settingsFields(detail) : ''}
        ${canInstall && _needsSetup(detail) ? '<p style="font-size:12px;color:var(--text-2);margin:6px 0 0;">Fill these in before installing — the package will not start without them.</p>' : ''}
        ${canInstall ? _dataDirField(detail, '', '') : ''}
        ${(detail.screenshots || []).length ? `<div style="display:flex;gap:6px;margin-top:10px;overflow-x:auto;">${detail.screenshots.map((url) => `<a href="${escapeAttr(url)}" target="_blank" rel="noopener"><img src="${escapeAttr(_screenshotSrc(url))}" alt="" loading="lazy" style="height:90px;border-radius:8px;"></a>`).join('')}</div>` : ''}
        ${detail.installed && _pkg.isAdmin ? `<div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;"><button class="btn-ghost" data-testid="pkg-detail-logs" style="font-size:12px;padding:4px 10px;display:inline-flex;align-items:center;gap:5px;">${uiIcon('fileText', ICON_SIZES.md)} Open logs for ${escapeHtml(detail.name)}</button>${detail.runtime === 'compose' && detail.ui && detail.ui.port ? `<button class="btn-ghost" data-testid="pkg-detail-repair-ports" style="font-size:12px;padding:4px 10px;" title="Re-publish this package on a free port and re-detect its GPU (after installing a driver, or joining the render group)" style="font-size:12px;padding:4px 10px;display:inline-flex;align-items:center;gap:5px;">${uiIcon('plug', ICON_SIZES.md)} Repair ports &amp; devices</button>` : ''}</div>` : ''}`;
    await showFormModal({
        title: _pkgName(detail),
        width: '620px',
        confirmLabel,
        danger: canUninstall,
        bodyHtml: body,
        onReady: (modalBody) => {
            const logsBtn = modalBody?.querySelector('[data-testid="pkg-detail-logs"]');
            if (logsBtn) logsBtn.addEventListener('click', () => openLogs({ app: `pkg:${detail.id}` }));
            const repairBtn = modalBody?.querySelector('[data-testid="pkg-detail-repair-ports"]');
            if (repairBtn) repairBtn.addEventListener('click', () => _repairPorts(detail.id));
            const depBtn = modalBody?.querySelector(`[data-testid="pkg-dep-graph-${escapeAttr(detail.id)}"]`);
            if (depBtn) depBtn.addEventListener('click', () => _showDependencyGraph(detail));
            _wireDataDirPicker(modalBody);
        },
        onSubmit: canUpdate || canInstall || canUninstall
            ? async (values, { setError, close }) => {
                try {
                    if (needsPortConsent && (canInstall || canUpdate) && values.ack_open_port !== true) {
                        setError(`Tick the box to confirm port ${detail.ui.port} is reachable without a login.`);
                        return false;
                    }
                    if (canInstall) {
                        const problem = _settingsProblem(detail, values);
                        if (problem) {
                            setError(problem);
                            return false;
                        }
                    }
                    if (canUninstall) {
                        // The options dialog needs the screen; close this one first.
                        close();
                        setTimeout(() => { _uninstall(detail.id); }, 0);
                        return false;
                    }
                    await _startJob(canUpdate ? 'update' : 'install', detail,
                        canInstall ? _collectSettings(detail, values) : null,
                        canInstall ? String(values.pkg_data_dir || '').trim() : null,
                        values.ack_open_port === true);
                    return true;
                } catch (err) {
                    setError(err.detail || err.message);
                    return false;
                }
            }
            : null,
    });
}

async function _repairPorts(pkgId) {
    const pkg = _pkg.catalog.find((p) => p.id === pkgId);
    const label = pkg ? _pkgName(pkg) : pkgId;
    try {
        const result = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}/repair-ports`, { method: 'POST' });
        if (result.recreated) {
            addNotification(
                `${label} moved to port ${result.port} (port ${result.previous_port} was taken)`, 'success');
        } else {
            addNotification(`${label} can still use port ${result.port}`, 'success');
        }
        await _loadAll(true);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _install(pkgId) {
    const pkg = _pkg.catalog.find((p) => p.id === pkgId);
    if (!pkg) return;
    // The catalogue entry does not carry the manifest, so a card install used to
    // fire blind and the server answered "Password (at least 8 characters) is
    // required". Look the settings up and open the setup dialog (same fields as
    // Settings) when the package needs a value only the admin can give.
    const detail = _needsSetup(pkg) ? null : await _fetchDetail(pkg);
    if (!detail || _needsSetup(detail)) {
        await _openDetail(pkg.id, detail);
        return;
    }
    // An unauthenticated LAN panel is never a default (#359): route through the
    // detail dialog, which enforces the ack checkbox, instead of firing blind.
    if (_needsPortConsent(detail)) {
        await _openDetail(pkg.id, detail);
        return;
    }
    try {
        await _startJob('install', pkg);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _editSettings(pkgId) {
    const pkg = _pkg.installed.find((item) => item.id === pkgId)
        || _pkg.catalog.find((item) => item.id === pkgId);
    if (!pkg) return;
    let info = null;
    try {
        // The admin-only endpoint carries the effective host folder, which the
        // general package list deliberately never exposes.
        info = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkg.id)}/settings`);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
        return;
    }
    const view = {
        ...pkg,
        settings: info.settings || pkg.settings || [],
        settings_values: info.values || pkg.settings_values || {},
        data: info.data || pkg.data || null,
    };
    try {
        await showFormModal({
            title: `Settings — ${_pkgName(pkg)}`,
            width: '520px',
            confirmLabel: 'Save settings',
            bodyHtml: `<p class="ui-muted" style="font-size:12px;margin:0;">Changing a value recreates the service so it takes effect now.</p>${_settingsFields(view)}${_dataDirField(view, info.data_dir, info.default_data_dir)}`,
            onReady: (body) => _wireDataDirPicker(body),
            onSubmit: async (values, { setError }) => {
                try {
                    const payload = { values: _collectSettings(view, values) };
                    if (view.data) payload.data_dir = String(values.pkg_data_dir || '').trim();
                    const result = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkg.id)}/settings`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload),
                    });
                    addNotification(result.changed
                        ? `${_pkgName(pkg)} settings saved${result.recreated ? ' — service recreated' : ''}`
                        : `${_pkgName(pkg)} settings unchanged`, 'success');
                    await _loadAll(true);
                    return true;
                } catch (err) {
                    setError(err.detail || err.message);
                    return false;
                }
            },
        });
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _update(pkgId) {
    const pkg = _pkg.catalog.find((p) => p.id === pkgId) || _pkg.installed.find((p) => p.id === pkgId);
    if (!pkg) return null;
    try {
        return await _startJob('update', pkg);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
        return null;
    }
}

/**
 * Update every package with a newer version, one job at a time so a failing
 * update cannot take the others down (the backend rolls each one back).
 */
async function _updateAll() {
    if (!_pkg.isAdmin || _pkg.job || _pkg.updateAll) return;
    const pendingMap = new Map(_pkg.updates.map(p => [p.id, { id: p.id, name: p.name || p.id, requires: p.requires || [] }])); 
    const pendingIds = Array.from(pendingMap.keys());
    if (!pendingIds.length) return;
    // Topological sort: dependencies first
    const sorted = [];
    const visited = new Set();
    const temp = new Set();
    const catalogById = new Map(_pkg.catalog.map(p => [p.id, p]));
    function visit(id) {
        if (visited.has(id)) return;
        if (temp.has(id)) return; // cycle guard
        temp.add(id);
        const pkg = pendingMap.get(id);
        if (pkg && pkg.requires) {
            for (const dep of pkg.requires) {
                if (pendingMap.has(dep)) {
                    visit(dep);
                } else if (catalogById.has(dep)) {
                    // dependency not pending, ensure it's in graph for ordering
                    const depPkg = catalogById.get(dep);
                    if (depPkg.requires) {
                        // recurse only for pending deps to avoid infinite walk
                    }
                }
            }
        }
        temp.delete(id);
        visited.add(id);
        sorted.push(pkg);
    }
    for (const id of pendingIds) {
        visit(id);
    }
    const pending = sorted.length ? sorted : _pkg.updates.map(p => ({ id: p.id, name: p.name || p.id }));
    const names = pending.map(p => p.name).join(', ');
    const okay = await showConfirm(
        'Update all packages',
        `${pending.length === 1 ? 'One package' : `${pending.length} packages`} will be updated one at a time`
        + ` (${names}). If an update fails, its previous version is restored and the remaining packages still update.`,
        { confirmLabel: pending.length === 1 ? 'Update' : `Update ${pending.length}` },
    );
    if (!okay) return;

    _pkg.updateAll = { total: pending.length, done: 0, name: '' };
    _syncUpdateAllButton();
    let failed = 0;
    try {
        for (let i = 0; i < pending.length; i += 1) {
            const pkg = pending[i];
            _pkg.updateAll.done = i;
            _pkg.updateAll.name = pkg.name;
            _syncUpdateAllButton();
            const finished = await _update(pkg.id);
            if (!finished || finished.status !== 'success') failed += 1;
        }
    } finally {
        const total = pending.length;
        _pkg.updateAll = null;
        addNotification(
            failed
                ? `Updated ${total - failed} of ${total} packages — ${failed} failed`
                : `All ${total} package${total === 1 ? '' : 's'} updated`,
            failed ? 'error' : 'success',
        );
        await _loadAll();
        _syncUpdateAllButton();
    }
}

async function _startJob(kind, pkg, settings, dataDir, ackOpenPort) {
    if (_pkg.job) {
        const current = JOB_TITLES[_pkg.job.kind] || 'Operation';
        throw new Error(`${current} ${_pkg.job.name} is still running`);
    }
    const installBody = { package_id: pkg.id, source: pkg.source };
    if (settings && Object.keys(settings).length) installBody.settings = settings;
    // Server-side defense in depth (#359): a lan+none manifest is refused
    // without this explicit ack.
    if (kind === 'install' && ackOpenPort) installBody.ack_open_port = true;
    const folder = String(dataDir || '').trim();
    if (folder) installBody.data_dir = folder;
    const response = kind === 'install'
        ? await apiJsonFetch('/api/packages/install', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(installBody),
        })
        : await apiJsonFetch(`/api/packages/${encodeURIComponent(pkg.id)}/update`, { method: 'POST' });
    const jobId = response.job_id;
    if (!jobId) throw new Error('Server did not return a job id');
    addNotification(`${kind === 'install' ? 'Installing' : 'Updating'} ${pkg.name}…`, 'info');
    return _watchJob({ id: jobId, kind, package_id: pkg.id, status: 'queued' }, pkg.name);
}

function _renderJobPanel(job, name) {
    const banner = document.getElementById('pkgJobBanner');
    if (!banner) return;
    const kind = job.kind || (_pkg.job ? _pkg.job.kind : 'install');
    const status = job.status || 'running';
    const running = status === 'queued' || status === 'running';
    const pct = typeof job.progress === 'number' && Number.isFinite(job.progress)
        ? Math.max(0, Math.min(100, Math.round(job.progress)))
        : null;
    const total = Number(job.step_total) || 0;
    const index = Math.min(Number(job.step_index) || 0, total);
    const stepLabel = STEP_LABELS[job.step] || job.step || (status === 'queued' ? STEP_LABELS.queued : 'Working');
    const lastLog = Array.isArray(job.log) && job.log.length ? String(job.log[job.log.length - 1]) : '';
    const title = `${JOB_TITLES[kind] || 'Working on'} ${name}`;

    banner.hidden = false;
    banner.className = status === 'failed' ? 'ui-callout error'
        : status === 'success' ? 'ui-callout ok' : 'ui-callout info';

    // Same shared row as uploads and file operations — inline host, so the
    // progress stays inside Packages. No hand-rolled bar here.
    if (!_pkg.task) {
        _pkg.task = startTask({
            appId: 'packages',
            title,
            total,
            detail: stepLabel,
            log: lastLog,
            host: banner,
            testIdPrefix: 'pkg-job',
        });
    }
    _pkg.task.update({
        title,
        detail: stepLabel,
        log: lastLog,
        percent: running ? pct : 100,
        index,
        total,
    });
}

// One promise per job id, so a re-render or `_resumeJob` re-attaching to the
// same job still lets a caller ("Update all") await its outcome.
function _jobDonePromise(jobId) {
    const existing = _jobWaiters.get(jobId);
    if (existing) return existing.promise;
    let resolve;
    const promise = new Promise((res) => { resolve = res; });
    _jobWaiters.set(jobId, { promise, resolve });
    return promise;
}

function _watchJob(job, name) {
    if (_pkg.jobTimer) {
        clearTimeout(_pkg.jobTimer);
        _pkg.jobTimer = null;
    }
    if (_pkg.jobHideTimer) {
        clearTimeout(_pkg.jobHideTimer);
        _pkg.jobHideTimer = null;
    }
    const jobId = job.id;
    const label = name || job.package_id || jobId;
    const done = _jobDonePromise(jobId);
    if (_pkg.task) { _pkg.task.dismiss(); _pkg.task = null; }
    _pkg.job = { id: jobId, kind: job.kind || 'install', packageId: job.package_id || '', name: label };
    _renderJobPanel(job, label);
    _renderContent();  // disable conflicting buttons while the job runs
    _syncUpdateAllButton();

    const tick = async () => {
        let finished = null;
        try {
            const current = await apiJsonFetch(`/api/packages/jobs/${encodeURIComponent(jobId)}`);
            _renderJobPanel(current, label);
            if (current.status === 'success' || current.status === 'failed' || current.status === 'cancelled') {
                finished = current;
            }
        } catch (err) {
            const logEl = document.querySelector('[data-testid="pkg-job-log"]');
            if (logEl) logEl.textContent = `status check failed — ${err.message}`;
        }
        if (finished) {
            _pkg.jobTimer = null;
            _pkg.job = null;
            const task = _pkg.task;
            if (task) {
                const ok = finished.status === 'success';
                const lastLog = Array.isArray(finished.log) && finished.log.length
                    ? String(finished.log[finished.log.length - 1]) : '';
                task.finish(ok ? 'done' : finished.status === 'cancelled' ? 'cancelled' : 'failed', {
                    percent: 100,
                    log: lastLog,
                    detail: finished.error || (ok ? STEP_LABELS.done : finished.status),
                });
            }
            addNotification(`${label}: ${finished.status}${finished.error ? ' — ' + finished.error : ''}`,
                finished.status === 'success' ? 'success' : finished.status === 'cancelled' ? 'info' : 'error');
            if (typeof window.refreshPackageIcons === 'function') window.refreshPackageIcons();
            await _loadAll();
            _syncUpdateAllButton();
            const waiter = _jobWaiters.get(jobId);
            if (waiter) {
                _jobWaiters.delete(jobId);
                waiter.resolve(finished);
            }
            _pkg.jobHideTimer = setTimeout(() => {
                const banner = document.getElementById('pkgJobBanner');
                if (banner) banner.hidden = true;
                if (task) task.dismiss();
                if (_pkg.task === task) _pkg.task = null;
                _pkg.jobHideTimer = null;
            }, 5000);
            return;
        }
        _pkg.jobTimer = setTimeout(tick, 600);
    };
    _pkg.jobTimer = setTimeout(tick, 300);
    return done;
}

/** Re-attach to a running job after the window was reopened or re-rendered. */
async function _resumeJob() {
    if (_pkg.job) {
        if (_pkg.jobTimer) {
            clearTimeout(_pkg.jobTimer);
            _pkg.jobTimer = null;
        }
        _watchJob({ id: _pkg.job.id, kind: _pkg.job.kind, package_id: _pkg.job.packageId, status: 'running' }, _pkg.job.name);
        return;
    }
    try {
        const data = await apiJsonFetch('/api/packages/jobs');
        const active = (data.jobs || []).find((j) => j.status === 'queued' || j.status === 'running');
        if (!active) return;
        const pkg = _pkg.installed.find((p) => p.id === active.package_id)
            || _pkg.catalog.find((p) => p.id === active.package_id);
        _watchJob(active, pkg ? pkg.name : active.package_id);
    } catch { /* the job list is optional; polling still works after a new action */ }
}

async function _action(pkgId, action) {
    try {
        await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}/action`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action }),
        });
        addNotification(`Package ${action} requested`, 'success');
        await _loadAll();
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _uninstall(pkgId) {
    const pkg = _pkg.installed.find((p) => p.id === pkgId);
    const name = pkg ? pkg.name : pkgId;
    let inventory = { volumes: [], images: [], shared_images: [] };
    try {
        inventory = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}/uninstall-preview`);
    } catch { /* the dialog still works without an inventory */ }
    const volumes = inventory.volumes || [];
    const images = inventory.images || [];
    const shared = inventory.shared_images || [];
    const appData = inventory.data || {};
    const appDataSize = _formatBytes(appData.size_bytes || 0);
    const appDataExists = appData.exists !== false && (appData.size_bytes || !appData.path);
    // A package that is only a window over a core engine (Cameras) keeps its
    // configuration in the core, not under packages/data/<id> — the checkbox
    // is then pre-ticked: without the window that state cannot be edited, and
    // the engine would keep restarting pipelines for a removed package.
    const coreOnly = Boolean(appData.core && appData.core.exists && !appData.has_package_data);
    const appDataPaths = (Array.isArray(appData.paths) && appData.paths.length)
        ? appData.paths : [appData.path || 'no app data'];
    const sharedOwners = [...new Set(shared.flatMap((img) => (img.in_use_by || [])
        .map((owner) => owner.project || owner.container || '')))].filter(Boolean);
    const bodyHtml = `
        <p style="margin:0 0 12px;font-size:13px;line-height:1.55;color:var(--text-2);">
            Removing <strong>${escapeHtml(name)}</strong> always stops its containers, deletes its network and
            the package directory. The options below are permanent.
        </p>
        <label style="display:flex;gap:9px;align-items:flex-start;font-size:13px;line-height:1.45;cursor:${volumes.length ? 'pointer' : 'not-allowed'};">
            <input type="checkbox" name="remove_volumes" data-testid="pkg-uninstall-remove-volumes"
                   style="margin-top:2px;"${volumes.length ? '' : ' disabled'}>
            <div>Delete package data${volumes.length ? ` — ${volumes.length} volume${volumes.length === 1 ? '' : 's'}` : ''}
                <div style="font-size:11px;color:var(--text-3);font-family:monospace;margin-top:3px;word-break:break-all;">${volumes.length ? volumes.map(escapeHtml).join(', ') : 'no volumes'}</div>
                <div style="font-size:11px;color:var(--text-3);margin-top:2px;">Settings, logs, certificates and similar state. Cannot be recovered.</div>
            </div>
        </label>
        <label style="display:flex;gap:9px;align-items:flex-start;font-size:13px;line-height:1.45;margin-top:12px;cursor:${images.length ? 'pointer' : 'not-allowed'};">
            <input type="checkbox" name="remove_images" data-testid="pkg-uninstall-remove-images"
                   style="margin-top:2px;"${images.length ? '' : ' disabled'}>
            <div>Remove unused images${images.length ? ` — ${images.length}` : ''}
                <div style="font-size:11px;color:var(--text-3);font-family:monospace;margin-top:3px;word-break:break-all;">${images.length ? images.map((img) => escapeHtml(img.ref)).join(', ') : 'no images'}</div>
                ${shared.length ? `<div style="font-size:11px;color:var(--text-3);margin-top:2px;">Kept — still used by ${escapeHtml(sharedOwners.join(', ') || 'another container')}: ${shared.map((img) => escapeHtml(img.ref)).join(', ')}</div>` : ''}
            </div>
        </label>
        <label style="display:flex;gap:9px;align-items:flex-start;font-size:13px;line-height:1.45;margin-top:12px;cursor:${appDataExists ? 'pointer' : 'not-allowed'};">
            <input type="checkbox" name="remove_data" data-testid="pkg-uninstall-remove-data"
                   style="margin-top:2px;"${appDataExists ? '' : ' disabled'}${appDataExists && coreOnly ? ' checked' : ''}>
            <div>${appData.label ? 'Delete package data and configuration' : 'Delete package app data'}${appDataExists ? ` — ${appDataSize}` : ''}
                <div style="font-size:11px;color:var(--text-3);font-family:monospace;margin-top:3px;word-break:break-all;">${appDataPaths.map((p) => escapeHtml(p)).join('<br>')}</div>
                ${appData.label ? `<div style="font-size:11px;color:var(--text-3);margin-top:2px;">${escapeHtml(appData.label)}.</div>` : ''}
                <div style="font-size:11px;color:var(--text-3);margin-top:2px;">Keep this to resume where you stopped if you ever reinstall. Cannot be recovered once deleted.</div>
            </div>
        </label>`;
    const values = await showFormModal({
        title: `Uninstall ${name}`,
        width: '560px',
        danger: true,
        confirmLabel: 'Uninstall',
        bodyHtml,
        onReady: (body, overlay) => {
            const okBtn = overlay.querySelector('[data-testid="modal-form-ok"]');
            const sync = () => {
                const deleting = body.querySelector('[name="remove_volumes"]')?.checked
                    || body.querySelector('[name="remove_images"]')?.checked
                    || body.querySelector('[name="remove_data"]')?.checked;
                if (okBtn) {
                    okBtn.textContent = deleting ? 'Delete everything' : 'Uninstall';
                    okBtn.classList.toggle('ethos-modal-btn-danger', deleting);
                }
            };
            body.querySelectorAll('input[type="checkbox"]').forEach((el) => el.addEventListener('change', sync));
            sync();
        },
    });
    if (!values) return;
    await _uninstallDirect(pkgId, name, {
        removeVolumes: values.remove_volumes === true,
        removeImages: values.remove_images === true,
        removeData: values.remove_data === true,
    });
}

async function _uninstallDirect(pkgId, name, { removeVolumes = false, removeImages = false, removeData = false } = {}) {
    try {
        const params = new URLSearchParams();
        if (removeVolumes) params.set('remove_volumes', '1');
        if (removeImages) params.set('remove_images', '1');
        if (removeData) params.set('remove_data', '1');
        const query = params.toString() ? `?${params.toString()}` : '';
        const response = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}${query}`, { method: 'DELETE' });
        if (response.job_id) {
            _watchJob({ id: response.job_id, kind: 'uninstall', package_id: pkgId, status: 'queued' }, name || pkgId);
        } else {
            await _loadAll();
        }
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

/** Open a package window UI in a tab.
 *  Only the package's own http(s) UI on this NAS is ever opened: the scheme is
 *  schema-validated (http|https), the port is numeric and the path starts with
 *  "/", and the target URL is built and checked here — never navigated as-is. */
function _openUi(pkgId) {
    const pkg = _pkg.installed.find((p) => p.id === pkgId);
    if (!pkg || !pkg.ui) return;
    if (pkg.ui.mode === 'native' || typeof window.openApp === 'function') {
        window.openApp(`pkg-${pkgId}`);
        return;
    }
    if (!pkg.ui.port) return;
    if (pkg.ui.expose !== 'lan') {
        addNotification(`${pkg.name} serves its UI on the NAS loopback only — open it from the NAS itself.`, 'info');
        return;
    }
    const scheme = pkg.ui.scheme === 'https' ? 'https' : 'http';
    const path = String(pkg.ui.path || '/');
    if (!path.startsWith('/')) {
        addNotification(`${pkg.name} has an invalid UI path.`, 'error');
        return;
    }
    const loopback = ['127.0.0.1', '::1', '[::1]', '0.0.0.0'];
    const uiHost = loopback.includes(location.hostname) ? 'localhost' : location.hostname;
    let target;
    try {
        target = new URL(`${scheme}://${uiHost}:${Number(pkg.ui.port)}${path}`);
    } catch {
        addNotification(`${pkg.name} has an invalid UI address.`, 'error');
        return;
    }
    if (target.protocol !== 'http:' && target.protocol !== 'https:') return;
    if (target.hostname !== location.hostname && target.hostname !== 'localhost') return;
    const link = document.createElement('a');
    link.href = target.href;
    link.target = '_blank';
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
}

// ── Sources ─────────────────────────────────────────────────────────────────

function _renderSources(panel) {
    if (!_pkg.isAdmin) {
        panel.innerHTML = '<div class="ui-callout">Only administrators can manage package sources.</div>';
        return;
    }
    const official = _pkg.sources.find((s) => s.url === OFFICIAL_SOURCE.url);
    const officialLabel = official ? 'Fix official source' : '+ Official source';
    panel.innerHTML = `
        <div class="ui-toolbar pkg-sources-toolbar">
            <p class="ui-muted">Native UI packages require a signed source with its public key.</p>
            <div class="ui-row">
                ${!official || official.trust !== 'pinned' ? `<button class="ui-btn small" id="pkgAddOfficialSource" data-testid="pkg-source-add-official">${officialLabel}</button>` : ''}
                <button class="ui-btn small primary" id="pkgAddSource" data-testid="pkg-source-add-btn">+ Add source</button>
            </div>
        </div>
        <div class="ui-list">
            ${_pkg.sources.map((source, index) => `
                <div class="ui-panel pkg-source">
                    <div class="ui-toolbar">
                        <div class="pkg-source-info">
                            <strong>${escapeHtml(source.name || source.url)}</strong>
                            <p class="ui-muted pkg-source-url" title="${escapeAttr(source.url)}">${escapeHtml(source.url)}</p>
                        </div>
                        <div class="ui-row">
                            ${source.trust === 'pinned' ? _badge('signed', 'badge-green') : _badge('unverified', 'badge-yellow')}
                            <button class="ui-btn small" data-edit-source="${index}" data-testid="pkg-source-edit-${index}">Edit</button>
                            <button class="ui-btn small" data-toggle-source="${index}" data-testid="pkg-source-toggle-${index}">${source.enabled === false ? 'Enable' : 'Disable'}</button>
                            <button class="ui-btn small danger" data-remove-source="${index}" data-testid="pkg-source-remove-${index}">Remove</button>
                        </div>
                    </div>
                </div>`).join('') || emptyState({ icon: 'package', title: 'No sources configured', hint: 'Add the official signed repository.' })}
        </div>`;
    panel.querySelector('#pkgAddSource')?.addEventListener('click', () => _addSourceDialog());
    panel.querySelector('#pkgAddOfficialSource')?.addEventListener('click', () => _addSourceDialog(OFFICIAL_SOURCE));
    panel.querySelectorAll('[data-edit-source]').forEach((btn) => btn.addEventListener('click', () => _editSourceDialog(Number(btn.dataset.editSource))));
    panel.querySelectorAll('[data-remove-source]').forEach((btn) => btn.addEventListener('click', () => _removeSource(Number(btn.dataset.removeSource))));
    panel.querySelectorAll('[data-toggle-source]').forEach((btn) => btn.addEventListener('click', () => _toggleSource(Number(btn.dataset.toggleSource))));
}

async function _addSourceDialog(preset = null) {
    const p = preset || {};
    const values = await showFormModal({
        title: preset ? 'Add official package source' : 'Add package source',
        width: '560px',
        confirmLabel: 'Add source',
        bodyHtml: `
            <div style="display:flex;flex-direction:column;gap:10px;font-size:12px;">
                ${preset ? '<p style="margin:0;color:var(--text-3);line-height:1.5;">This adds the official repository as a <strong>Signed</strong> source with its pinned public key.</p>' : ''}
                <label for="pkg-source-name">Name</label>
                <input id="pkg-source-name" name="name" class="ethos-modal-input" placeholder="Community packages" value="${escapeAttr(p.name || '')}">
                <label for="pkg-source-url">Repository URL (GitHub repo or index.json)</label>
                <input id="pkg-source-url" name="url" data-testid="pkg-source-input" class="ethos-modal-input" placeholder="https://github.com/owner/repo" value="${escapeAttr(p.url || '')}">
                <label for="pkg-source-key">Ed25519 public key (base64, optional for unverified)</label>
                <input id="pkg-source-key" name="public_key" class="ethos-modal-input" placeholder="base64…" value="${escapeAttr(p.public_key || '')}">
                <label for="pkg-source-trust">Trust</label>
                <select id="pkg-source-trust" name="trust" class="ethos-modal-input" aria-label="Source trust">
                    <option value="pinned"${p.trust !== 'unverified' ? ' selected' : ''}>Signed (pinned key)</option>
                    <option value="unverified"${p.trust === 'unverified' ? ' selected' : ''}>Unverified (accept unsigned)</option>
                </select>
            </div>`,
        onSubmit: async (values, { setError }) => {
            try {
                await apiJsonFetch('/api/packages/registry/sources', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(values),
                });
                addNotification('Package source added', 'success');
                await _loadAll();
                if (_pkg.tab === 'sources' && shell) _renderSources(shell.view);
                return true;
            } catch (err) {
                setError(err.detail || err.message);
                return false;
            }
        },
    });
    return values;
}

async function _editSourceDialog(index) {
    const source = _pkg.sources[index];
    if (!source) return;
    await showFormModal({
        title: 'Edit package source',
        width: '560px',
        confirmLabel: 'Save',
        bodyHtml: `
            <div style="display:flex;flex-direction:column;gap:10px;font-size:12px;">
                <p style="margin:0;color:var(--text-3);line-height:1.5;">Native UI packages require <strong>Trust: Signed</strong> and the repository public key. Unverified sources can still host window/port packages.</p>
                <label for="pkg-edit-url">Repository URL</label>
                <input id="pkg-edit-url" value="${escapeAttr(source.url)}" class="ethos-modal-input" readonly>
                <label for="pkg-edit-name">Name</label>
                <input id="pkg-edit-name" name="name" value="${escapeAttr(source.name || '')}" class="ethos-modal-input">
                <label for="pkg-edit-key">Ed25519 public key (base64)</label>
                <input id="pkg-edit-key" name="public_key" value="${escapeAttr(source.public_key || '')}" class="ethos-modal-input" placeholder="base64…">
                <label for="pkg-edit-trust">Trust</label>
                <select id="pkg-edit-trust" name="trust" class="ethos-modal-input" aria-label="Source trust">
                    <option value="pinned"${source.trust === 'pinned' ? ' selected' : ''}>Signed (pinned key)</option>
                    <option value="unverified"${source.trust !== 'pinned' ? ' selected' : ''}>Unverified (accept unsigned)</option>
                </select>
            </div>`,
        onSubmit: async (values, { setError }) => {
            try {
                await apiJsonFetch(`/api/packages/registry/sources/${index}`, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        name: String(values.name || '').trim(),
                        public_key: String(values.public_key || '').trim(),
                        trust: values.trust,
                    }),
                });
                addNotification('Package source updated', 'success');
                await _loadAll();
                if (_pkg.tab === 'sources' && shell) _renderSources(shell.view);
                return true;
            } catch (err) {
                setError(err.detail || err.message);
                return false;
            }
        },
    });
}

async function _removeSource(index) {
    const source = _pkg.sources[index];
    if (!await showConfirm('Remove source', `Remove "${source?.name || source?.url}"? Installed packages stay installed.`, { danger: true, confirmLabel: 'Remove' })) return;
    try {
        await apiJsonFetch(`/api/packages/registry/sources/${index}`, { method: 'DELETE' });
        addNotification('Source removed', 'success');
        await _loadAll();
        if (_pkg.tab === 'sources' && shell) _renderSources(shell.view);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _toggleSource(index) {
    const source = _pkg.sources[index];
    try {
        await apiJsonFetch(`/api/packages/registry/sources/${index}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: source.enabled === false }),
        });
        await _loadAll();
        if (_pkg.tab === 'sources' && shell) _renderSources(shell.view);
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

// Package action hooks consumed by app.js's generic package window (#214:
// module-scoped exports instead of the old window._pkgAction / _pkgWatchJob
// bridges — app.js statically imports this module).
export { _watchJob as _pkgWatchJob };
export function _pkgAction(pkgId, action, btn) {
    if (btn) btn.disabled = true;
    _action(pkgId, action).finally(() => { if (btn) btn.disabled = false; });
}

async function _showResources(pkgId) {
    const pkg = _pkg.installed.find(p => p.id === pkgId);
    if (!pkg) return;
    try {
        const preview = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}/uninstall-preview`);
        const dataSize = preview?.data?.size_bytes || 0;
        const dataPath = preview?.data?.path || '';
        const status = await apiJsonFetch(`/api/packages/${encodeURIComponent(pkgId)}/status`).catch(() => ({}));
        const containers = status?.containers || [];
        let cpuTotal = 0;
        let memTotal = 0;
        containers.forEach(c => {
            const stats = c?.stats || {};
            cpuTotal += Number(stats?.cpu_percent || 0);
            memTotal += Number(stats?.memory_usage || 0);
        });
        const cpuText = cpuTotal ? `${cpuTotal.toFixed(1)}%` : '—';
        const memText = memTotal ? `${(memTotal/1024/1024).toFixed(1)} MiB` : '—';
        const diskText = `${(dataSize/1024/1024).toFixed(1)} MiB`;
        const body = `
            <div style="font-size:13px;line-height:1.55;">
                <p><strong>Package:</strong> ${escapeHtml(pkg.name)} <span class="ui-muted">(${escapeHtml(pkg.id)})</span></p>
                <p><strong>Version:</strong> ${escapeHtml(pkg.version)}</p>
                <p><strong>Disk usage (data):</strong> ${diskText} <span class="ui-muted">· ${escapeHtml(dataPath)}</span></p>
                <p><strong>CPU usage:</strong> ${cpuText}</p>
                <p><strong>Memory usage:</strong> ${memText}</p>
                <p class="ui-muted" style="font-size:12px;margin-top:8px;">Values are live from Docker compose stats and package data directory size.</p>
            </div>`;
        await showFormModal({ title: `Resources — ${pkg.name}`, width: '520px', confirmLabel: 'Close', bodyHtml: body });
    } catch (err) {
        addNotification(err.detail || err.message, 'error');
    }
}

async function _showDependencyGraph(detail) {
    const requires = detail.requires || [];
    const systemRequires = detail.system_requires || [];
    const body = `
        <div style="font-size:13px;line-height:1.55;">
            <p><strong>${escapeHtml(detail.name)}</strong> <span class="ui-muted">v${escapeHtml(detail.version)}</span></p>
            <p class="ui-muted" style="font-size:12px;">Package dependencies and system requirements.</p>
            <div style="margin-top:10px;font-family:monospace;font-size:12px;">
                <div>${escapeHtml(detail.id)}</div>
                ${requires.map(r => `<div style="margin-left:16px;">↳ ${escapeHtml(r)}</div>`).join('')}
            </div>
            ${systemRequires.length ? `<div style="margin-top:12px;font-size:12px;"><strong>System requires:</strong> ${systemRequires.map(s => escapeHtml(s)).join(', ')}</div>` : ''}
        </div>`;
    await showFormModal({ title: `Dependencies — ${detail.name}`, width: '520px', confirmLabel: 'Close', bodyHtml: body });
}
