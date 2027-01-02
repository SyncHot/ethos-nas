// EthOS NAS — System Overview (desktop shell style).
// Live CPU / memory / disk / temperature / network rate + container count.
// Data: /ws/stats pushes a system snapshot every 2 s (fallback: a slow 10 s
// /api/system/status poll), /api/containers is polled every 15 s. The socket
// and the timers self-terminate when the window is closed (isConnected guard)
// — there is no app-close lifecycle hook in this codebase.

import { apiJsonFetch, apiRequest, isAdmin } from '../core/api.js';
import { poll } from '../core/poller.js';
import { connectWs } from '../core/ws.js';
import { onAppClose } from '../core/window-manager.js';
import { formatBytes, formatSpeed, formatUptime, escapeAttr, escapeHtml } from '../core/utils.js';
import { mountShell, applyBarWidths } from '../core/ui-shell.js';
import { skeletonRows } from '../core/states.js';
import { notify } from '../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { showAlert, showConfirm } from '../core/modal.js';
import { loadLayout, getWidgetDefs, resetLayout } from '../core/widget-registry.js';

const _ov = { ws: null, stops: [], lastNet: null, unsub: null, failStreak: 0 };
let shell = null;

// Rates need "—" for a missing counter; core/formatSpeed assumes a number.
function fmtRate(bps) {
    if (bps === null || bps === undefined || !isFinite(bps)) return '—';
    return formatSpeed(Math.max(0, bps));
}

function _tone(percent) {
    const value = Math.max(0, Math.min(100, Number(percent) || 0));
    return value > 80 ? 'bad' : value > 50 ? 'warn' : 'ok';
}

function _bar(pct) {
    const value = Math.max(0, Math.min(100, Number(pct) || 0));
    return `<div class="ui-bar">
        <div class="ui-bar-fill ${_tone(value)}" data-barfill data-width="${value}"></div>
    </div>`;
}

// First-paint loading shimmer (#480): same visual language as the bars in
// core/states.js — the `ethos-skel` class also inherits the reduced-motion
// guard from desktop.css. Sized to the value it replaces so the layout does
// not jump when real data lands; every paint helper overwrites these nodes.
function _ovSkel(width = '70%', height = 13) {
    return `<span class="ethos-skel" aria-hidden="true" style="display:inline-block;width:${width};height:${height}px;border-radius:6px;vertical-align:middle;background:linear-gradient(90deg,var(--surface-2) 25%,var(--surface-1) 50%,var(--surface-2) 75%);background-size:200% 100%;animation:ethos-skel-shimmer 1.4s ease-in-out infinite;"></span>`;
}

// ── Widget markup builders for configurable dashboard ────────────────────────
function _widgetMarkup(id) {
    switch (id) {
        case 'cpu':
            return `<section class="ui-panel" id="ovCardCpu" data-open-app="processes" role="button" tabindex="0" title="Open Process Manager" style="cursor:pointer;">
                <h2>CPU</h2>
                <div class="ui-panel-body ui-row" style="align-items:center;">
                    <span data-testid="overview-cpu" id="ovCpuPct" class="ui-summary-value">${_ovSkel('38%', 20)}</span>
                    <div id="ovCpuCores" class="ui-list" style="flex:1;min-width:0;"></div>
                </div>
            </section>`;
        case 'memory':
            return `<section class="ui-panel" id="ovCardRam" data-open-app="processes" role="button" tabindex="0" title="Open Process Manager" style="cursor:pointer;">
                <h2>Memory</h2>
                <div class="ui-panel-body">
                    <p data-testid="overview-ram" id="ovRamText" class="ui-muted">${_ovSkel('64%')}</p>
                    ${_bar(0)}
                    <p data-testid="overview-swap" id="ovSwapText" class="ui-muted" style="margin-top:10px;">${_ovSkel('58%')}</p>
                    <div id="ovSwapBar">${_bar(0)}</div>
                </div>
            </section>`;
        case 'disk':
            return `<section class="ui-panel" id="ovCardDisk" data-open-app="storage" role="button" tabindex="0" title="Open Storage" style="cursor:pointer;">
                <h2>Disk /</h2>
                <div class="ui-panel-body">
                    <p data-testid="overview-disk" id="ovDiskText" class="ui-muted">${_ovSkel('64%')}</p>
                    ${_bar(0)}
                </div>
            </section>`;
        case 'network':
            return `<section class="ui-panel" id="ovCardNetwork">
                <div class="ui-toolbar">
                    <h2>Network (live)</h2>
                    <button class="ui-btn small" data-action="open-network" data-testid="overview-net-details">Details →</button>
                </div>
                <div class="ui-panel-body">
                    <div class="ui-row">
                        <span data-testid="overview-net-rx" id="ovNetRx" class="ui-tag is-info">↓ ${_ovSkel('38%', 10)}</span>
                        <span data-testid="overview-net-tx" id="ovNetTx" class="ui-tag is-warn">↑ ${_ovSkel('38%', 10)}</span>
                    </div>
                </div>
            </section>`;
        case 'ups':
            if (!isAdmin()) return '';
            return `<section class="ui-panel" id="ovCardUps" data-testid="overview-ups-card">
                <h2>UPS <span class="ui-tag is-info" id="ovUpsStatus" data-testid="overview-ups-status" hidden>—</span></h2>
                <div class="ui-panel-body" id="ovUpsBody" data-testid="overview-ups-body">
                    ${skeletonRows(2, { ariaLabel: 'Loading UPS status' })}
                </div>
            </section>`;
        case 'health':
            return `<section class="ui-panel" id="ovHealthCard" data-testid="overview-health-panel" style="grid-column:1/-1;">
                ${skeletonRows(2, { ariaLabel: 'Loading health status' })}
            </section>`;
        default:
            return '';
    }
}

// ── Configure dashboard dialog ───────────────────────────────────────────────
function _openConfigureDialog() {
    const defs = getWidgetDefs();
    const layout = loadLayout();
    const lines = [];
    lines.push('Dashboard widgets (current order):');
    layout.forEach((w, i) => {
        const def = defs[w.id];
        const title = def?.title || w.id;
        lines.push(`${i + 1}. ${title} (${w.id})`);
    });
    lines.push('');
    lines.push('Available widgets:');
    Object.values(defs).forEach(d => {
        lines.push(`- ${d.title} (${d.id})${d.adminOnly ? ' [admin]' : ''}`);
    });
    lines.push('');
    lines.push('Configuration is managed via the widget registry. Reload to apply changes.');
    showAlert('Dashboard configuration', lines.join('\n'));
}

// ── Health monitor panel (#617 — moved from Settings → Health) ─────────────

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

async function _loadHealthPanel() {
    const host = document.getElementById('ovHealthCard');
    if (!host) return;
    const health = await apiJsonFetch('/api/health/status').catch((err) => {
        logError('Overview: health status unavailable', err?.detail || err?.message || String(err));
        return null;
    });
    const monitor = health?.monitor || {};
    host.innerHTML = `
        <div class="ui-toolbar">
            <div>
                <h2>${uiIcon('activity', ICON_SIZES.md)} Health monitor</h2>
                <p class="ui-muted">${_healthSummary(health)}</p>
            </div>
            <button class="ui-btn small" data-action="health-run">${uiIcon('play', ICON_SIZES.sm)} Run check now</button>
        </div>
        <div class="ui-panel-body ui-list">${_healthRows(health)}</div>
        <div class="ui-panel-body">
            <p class="ui-muted">Warnings are raised and cleared at these values. Cooldown suppresses repeats.</p>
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
        </div>`;

    host.querySelector('[data-action="health-run"]')?.addEventListener('click', async (event) => {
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
            await _loadHealthPanel();
        } catch (err) {
            logError('Overview: manual health check failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Health check failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    host.querySelector('[data-action="health-save"]')?.addEventListener('click', async (event) => {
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
            await _loadHealthPanel();
        } catch (err) {
            logError('Overview: health thresholds save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    host.querySelector('[data-action="health-reset"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/health/config', { method: 'DELETE' });
            notify({ kind: 'success', title: 'Health monitor', message: 'Reset to defaults' });
            await _loadHealthPanel();
        } catch (err) {
            logError('Overview: health thresholds reset failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Reset failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });
}

export async function renderOverviewPage(body) {
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'overview',
        title: 'System Overview',
        subtitle: 'Live host resources — refreshed every 2 seconds.',
        icon: 'chart',
        sections: [{ id: 'overview', label: 'Overview' }],
        rail: false,
        note: 'Live data from /api/system/status.',
    });
    shell.view.id = 'ovRoot';
    const layout = loadLayout();
    const widgetsHtml = layout.map(w => _widgetMarkup(w.id)).filter(Boolean).join('\n');
    shell.view.innerHTML = `
        <div id="ovAlerts" data-testid="overview-alerts" style="display:none;"></div>
        <div class="ui-summary">
            <div><span class="ui-summary-label">Hostname</span>
                <span class="ui-summary-value small" data-testid="overview-hostname" id="ovHostname">${_ovSkel('62%')}</span></div>
            <div><span class="ui-summary-label">Uptime</span>
                <span class="ui-summary-value small" data-testid="overview-uptime" id="ovUptime">${_ovSkel('48%')}</span></div>
            <div data-open-app="smart" role="button" tabindex="0" title="Open SMART Health" style="cursor:pointer;">
                <span class="ui-summary-label">Temperature</span>
                <span class="ui-summary-value" data-testid="overview-temp" id="ovTemp">${_ovSkel('40%', 15)}</span></div>
            <div data-open-app="services" role="button" tabindex="0" title="Open Service Manager" style="cursor:pointer;">
                <span class="ui-summary-label">Containers</span>
                <span class="ui-summary-value small" data-testid="overview-containers" id="ovContainers">${_ovSkel('72%')}</span></div>
        </div>
        <div class="ui-toolbar" style="margin:8px 0;">
            <button class="ui-btn small" data-action="configure-dashboard">Configure dashboard</button>
            <button class="ui-btn small" data-action="reset-dashboard">Reset to defaults</button>
        </div>

        <div class="ui-grid ui-grid-2">
            ${widgetsHtml}
        </div>
    `;

    applyBarWidths(shell.view);
    _loadHealthPanel();
    shell.view.querySelector('[data-action="open-network"]')?.addEventListener('click', () => {
        if (typeof window.openApp === 'function') window.openApp('network');
    });
    shell.view.querySelector('[data-action="configure-dashboard"]')?.addEventListener('click', () => {
        _openConfigureDialog();
    });
    shell.view.querySelector('[data-action="reset-dashboard"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Reset dashboard', 'Reset dashboard to default layout?', { danger: true });
        if (!ok) return;
        resetLayout();
        // Re-render widgets in place
        const layout = loadLayout();
        const widgetsHtml = layout.map(w => _widgetMarkup(w.id)).filter(Boolean).join('\n');
        const grid = shell.view.querySelector('.ui-grid');
        if (grid) {
            grid.innerHTML = widgetsHtml;
        }
        applyBarWidths(shell.view);
        // Re-attach open-network listener after DOM update
        shell.view.querySelector('[data-action="open-network"]')?.addEventListener('click', () => {
            if (typeof window.openApp === 'function') window.openApp('network');
        });
    });
    // Drill-downs: a card/summary tile opens the app that explains the number.
    shell.view.addEventListener('click', (event) => {
        const target = event.target.closest('[data-open-app]');
        if (!target) return;
        const appId = target.dataset.openApp;
        if (appId && typeof window.openApp === 'function') window.openApp(appId);
    });
    shell.view.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const target = event.target.closest('[data-open-app]');
        if (!target) return;
        event.preventDefault();
        window.openApp?.(target.dataset.openApp);
    });
    shell.setStatus('Connecting · live WebSocket', 'ok');
    _startOverview();
}

function _setBar(el, pct) {
    const fill = el?.querySelector('[data-barfill]');
    if (fill) fill.style.width = `${Math.max(0, Math.min(100, Number(pct) || 0))}%`;
}
// ── UPS card (#179) ────────────────────────────────────────────────────────
// Read-only NUT visibility: GET /api/system/ups answers a clean
// {available:false} when upsc is missing or reports no device, so the card
// degrades to an empty state instead of an error. Admin-only (the endpoint
// requires admin) — non-admins never see or fetch it.
function _upsBar(pct, invert) {
    const value = Math.max(0, Math.min(100, Number(pct) || 0));
    // Battery: low is bad. Load: high is bad (the shared _tone convention).
    const tone = invert
        ? (value < 20 ? 'bad' : value < 50 ? 'warn' : 'ok')
        : _tone(value);
    return `<div class="ui-bar"><div class="ui-bar-fill ${tone}" data-barfill data-width="${value}"></div></div>`;
}
function _upsTone(d) {
    const label = String(d.status_label || '').toLowerCase();
    if (/battery|discharg|fault|shutdown/.test(label)) return 'bad';
    if (/bypass/.test(label)) return 'warn';
    if (/line|charg/.test(label)) return 'ok';
    return 'info';
}
function _paintUps(d) {
    const body = document.getElementById('ovUpsBody');
    const tag = document.getElementById('ovUpsStatus');
    if (!body || !tag) return;
    if (!d || d.available !== true) {
        tag.hidden = true;
        const reason = d?.reason;
        let text = 'UPS status unavailable.';
        if (reason === 'nut-not-installed') text = 'No UPS detected — NUT client (upsc) is not installed.';
        else if (reason === 'no-device') text = 'No UPS detected — NUT reports no configured device.';
        body.innerHTML = `<p class="ui-muted">${escapeHtml(text)}</p>`;
        return;
    }
    tag.hidden = false;
    tag.className = `ui-tag is-${_upsTone(d)}`;
    tag.textContent = d.status_label || d.status || '—';
    const battery = d.battery_percent != null ? `${Math.round(d.battery_percent)}%` : '—';
    const load = d.load_percent != null ? `${Math.round(d.load_percent)}%` : '—';
    const runtime = d.runtime_seconds != null ? ` · runtime ${formatUptime(d.runtime_seconds)}` : '';
    const testInfo = d.test_result ? ` · test ${escapeHtml(d.test_result)}${d.test_date ? ' @ ' + escapeHtml(d.test_date) : ''}` : '';
    body.innerHTML = `
        <div class="ui-row" style="align-items:center;">
            <span class="ui-summary-value" data-testid="overview-ups-battery">${escapeHtml(battery)}</span>
            <span class="ui-muted">battery</span>
        </div>
        ${_upsBar(d.battery_percent, true)}
        <p class="ui-muted" style="margin-top:10px;" data-testid="overview-ups-load">Load ${escapeHtml(load)}${escapeHtml(runtime)}${escapeHtml(testInfo)} · ${escapeHtml(String(d.device || ''))}</p>`;
    applyBarWidths(body);
}
async function _loadUps() {
    if (!_rootAlive() || !isAdmin()) return;
    try {
        _paintUps(await apiJsonFetch('/api/system/ups'));
    } catch (err) {
        // #100: UPS is optional — log, never break the dashboard.
        logError('Overview: UPS status fetch failed', err?.message || String(err));
    }
}

async function _tick() {
    if (!_rootAlive()) return _stopOverview();
    try {
        _paintStats(await apiJsonFetch('/api/system/status'));
        _noteSuccess();
    } catch (err) {
        // #100: never swallow — log and surface staleness via the status pill.
        logError('Overview: system status fetch failed', err?.message || String(err));
        _noteFailure();
    }
}

// #100: a sustained fetch failure must be visible — after 3 consecutive
// failures the pill flips to a degraded tone; one success restores it.
const _FAIL_THRESHOLD = 3;

function _noteFailure() {
    _ov.failStreak += 1;
    if (_ov.failStreak === _FAIL_THRESHOLD) {
        _setStatus('Stale · backend unreachable', 'error');
    }
}

function _noteSuccess() {
    if (_ov.failStreak >= _FAIL_THRESHOLD) {
        _ov.failStreak = 0;
        _setStatus(_ov.ws ? 'Live · WebSocket' : 'Polling · 10 s', _ov.ws ? 'ok' : 'warn');
    } else {
        _ov.failStreak = 0;
    }
}

function _rootAlive() {
    const root = document.getElementById('ovRoot');
    return Boolean(root && root.isConnected);
}

function _paintStats(s) {
    if (!_rootAlive()) { _stopOverview(); return; }
    // CPU
    const cpuEl = document.getElementById('ovCpuPct');
        if (cpuEl) cpuEl.textContent = `${Math.round(s.cpu_percent || 0)}%`;
        const coresEl = document.getElementById('ovCpuCores');
        if (coresEl && Array.isArray(s.cpu_per_core)) {
            coresEl.innerHTML = s.cpu_per_core.slice(0, 16).map((p) => {
                const value = Math.max(0, Math.min(100, Number(p) || 0));
                return `<div class="ui-bar" style="height:4px;"><div class="ui-bar-fill ${_tone(value)}" data-width="${value}"></div></div>`;
            }).join('');
            applyBarWidths(coresEl);
        }

        // Memory
        const mem = s.memory || {};
        const ramEl = document.getElementById('ovRamText');
        if (ramEl) ramEl.textContent = `${formatBytes(mem.used)} / ${formatBytes(mem.total)} (${Math.round(mem.percent || 0)}%)`;
        _setBar(document.getElementById('ovCardRam'), mem.percent);

        // Swap — a NAS that quietly swaps is about to feel slow.
        const swap = s.swap || {};
        const swapEl = document.getElementById('ovSwapText');
        if (swapEl) {
            swapEl.textContent = swap.total
                ? `Swap ${formatBytes(swap.used)} / ${formatBytes(swap.total)} (${Math.round(swap.percent || 0)}%)`
                : 'Swap not configured';
        }
        _setBar(document.getElementById('ovSwapBar'), swap.percent || 0);

        // Temperature
        const tempEl = document.getElementById('ovTemp');
        if (tempEl) tempEl.textContent = s.temperature != null ? `${Math.round(s.temperature)}°C` : '—';

        // Disk
        const d = s.disk || {};
        const diskEl = document.getElementById('ovDiskText');
        if (diskEl) diskEl.textContent = `${formatBytes(d.used)} / ${formatBytes(d.total)} (${Math.round(d.percent || 0)}%)`;
        _setBar(document.getElementById('ovCardDisk'), d.percent);

        // Network rate from counter deltas between ticks (~2 s apart)
        const net = s.network || {};
        if (_ov.lastNet) {
            const dt = Math.max(0.5, (Date.now() - _ov.lastNet.t) / 1000);
            const rx = Math.max(0, (net.bytes_recv - _ov.lastNet.rx) / dt);
            const tx = Math.max(0, (net.bytes_sent - _ov.lastNet.tx) / dt);
            const rxE = document.getElementById('ovNetRx');
            const txE = document.getElementById('ovNetTx');
            if (rxE) rxE.textContent = `↓ ${fmtRate(rx)}`;
            if (txE) txE.textContent = `↑ ${fmtRate(tx)}`;
        }
        _ov.lastNet = { rx: net.bytes_recv, tx: net.bytes_sent, t: Date.now() };

        // Header
        const hn = document.getElementById('ovHostname');
        if (hn) hn.textContent = s.hostname || '—';
        const up = document.getElementById('ovUptime');
        if (up) up.textContent = formatUptime(s.uptime_seconds);
}

async function _loadContainers() {
    if (!_rootAlive()) return;
    try {
        const d = await apiJsonFetch('/api/containers');
        const list = d?.containers || [];
        const running = list.filter(c => c.status === 'running').length;
        const el = document.getElementById('ovContainers');
        if (el) el.textContent = `${running} running / ${list.length} total`;
    } catch (err) {
        // #100: docker may be down — log, keep the last known count.
        logError('Overview: container list fetch failed', err?.message || String(err));
    }
}

// ── Health alert strip ──────────────────────────────────────────────────────
// The health monitor already persists the facts (failed units, disk thresholds,
// SMART verdicts, temperatures); Overview surfaces them instead of hiding them
// in Settings → Health, and every alert links to the app that can fix it.
function _healthAlerts(health) {
    if (!health) return [];
    const alerts = [];
    const monitor = health.monitor || {};
    const diskWarn = Number(monitor.disk_warn_percent) || 90;
    const tempWarn = Number(monitor.temp_warn_celsius) || 80;

    const failed = (health.failed_units || []).map((unit) => unit.name).filter(Boolean);
    if (failed.length) {
        alerts.push({
            kind: 'bad', app: 'services', action: 'Open Services',
            text: `${failed.length} failed systemd unit(s): ${failed.slice(0, 3).join(', ')}${failed.length > 3 ? '…' : ''}`,
        });
    }

    const full = (health.disks || []).filter((disk) => Number(disk.percent) >= diskWarn);
    if (full.length) {
        alerts.push({
            kind: 'warn', app: 'storage', action: 'Open Storage',
            text: `Disk almost full: ${full.map((disk) => `${disk.mount} ${Math.round(disk.percent)}%`).join(', ')}`,
        });
    }

    const failing = (health.smart?.results || []).filter((disk) => disk.ok && disk.passed === false);
    if (failing.length) {
        alerts.push({
            kind: 'bad', app: 'smart', action: 'Open SMART',
            text: `SMART reports a failing disk: ${failing.map((disk) => disk.device).join(', ')}`,
        });
    }

    const hot = (health.temps || []).filter((temp) => Number(temp.current) >= tempWarn);
    if (hot.length) {
        alerts.push({
            kind: 'warn', app: 'smart', action: 'Open SMART',
            text: `Temperature above ${tempWarn} °C: ${hot.map((temp) => `${temp.name || 'sensor'} ${Math.round(temp.current)}°C`).join(', ')}`,
        });
    }
    return alerts;
}

function _paintHealth(health) {
    const host = document.getElementById('ovAlerts');
    if (!host) return;
    const alerts = _healthAlerts(health);
    host.style.display = alerts.length ? '' : 'none';
    host.innerHTML = alerts.map((alert) => `<div class="ui-callout${alert.kind === 'bad' ? ' error' : ''}" data-testid="overview-alert">
        <span>${escapeHtml(alert.text)}</span>
        <button class="ui-btn small" data-open-app="${escapeAttr(alert.app)}">${escapeHtml(alert.action)}</button>
    </div>`).join('');
}

async function _loadHealth() {
    if (!_rootAlive()) return;
    try {
        _paintHealth(await apiJsonFetch('/api/health/status'));
    } catch (err) {
        // #100: health is optional — log, never break the dashboard.
        logError('Overview: health fetch failed', err?.message || String(err));
    }
}

function _setStatus(text, tone) {
    if (shell && _rootAlive()) shell.setStatus(text, tone);
}

function _openStatsWs() {
    if (_ov.ws || document.hidden || !_rootAlive()) return;
    _ov.ws = connectWs('/ws/stats', (msg) => {
        if (!document.hidden) _paintStats(msg);
    }, {
        appId: 'overview',
        name: 'overview-stats',
        isJson: true,
        heartbeatMs: 25_000,
        onOpen: () => _setStatus('Live · WebSocket', 'ok'),
        onClose: () => _setStatus('Polling · 10 s', 'warn'),
        onAuthFailure: () => _setStatus('Session expired · polling', 'error'),
    });
}

function _onVisibility() {
    if (!_rootAlive()) return _stopOverview();
    if (document.hidden) {
        _ov.ws?.close();
        _ov.ws = null;
        return;
    }
    _tick();
    _openStatsWs();
}

function _startOverview() {
    _stopOverview();
    _ov.unsub = onAppClose('overview', () => _stopOverview());
    _tick();
    _loadContainers();
    _loadHealth();
    _loadUps();
    _openStatsWs();
    // Shared visibility-aware pollers (core/poller.js): they pause while the tab
    // is hidden and stop when the window closes, so no timer outlives the app.
    // The slow HTTP tick is only a fallback for a socket that cannot connect.
    _ov.stops = [
        poll(_tick, 10_000, { appId: 'overview', immediate: false, name: 'overview-stats-fallback' }),
        poll(_loadContainers, 15_000, { appId: 'overview', immediate: false, name: 'overview-containers' }),
        poll(_loadHealth, 60_000, { appId: 'overview', immediate: false, name: 'overview-health' }),
        poll(_loadUps, 60_000, { appId: 'overview', immediate: false, name: 'overview-ups' }),
    ];
    document.addEventListener('visibilitychange', _onVisibility);
}

function _stopOverview() {
    _ov.ws?.close();
    _ov.ws = null;
    _ov.unsub?.();
    _ov.unsub = null;
    document.removeEventListener('visibilitychange', _onVisibility);
    for (const stop of _ov.stops || []) {
        try { stop(); } catch (_) { /* already gone */ }
    }
    _ov.stops = [];
    _ov.lastNet = null;
}
