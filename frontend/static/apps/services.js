// EthOS NAS — Service Manager (single-pane shell)
// One view over the EthOS NAS service, Docker containers and systemd units.
import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { poll } from '../core/poller.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { showConfirm } from '../core/modal.js';
import { notify } from '../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';
import { sortableTh, nextSort, sortItems } from '../core/table-sort.js';
import { consumeContext } from '../core/app-links.js';
import { openLogs } from './logs.js';

const AUTO_REFRESH_MS = 30_000;

const TABS = [
    ['all', 'All'],
    ['docker', 'Containers'],
    ['systemd', 'Systemd'],
    ['ethos', 'EthOS NAS'],
];

const state = {
    containers: [],
    units: [],
    ethos: null,
    ethosError: null,
    dockerError: null,
    systemdError: null,
    tab: 'all',
    query: '',
    sortKey: null,
    sortAsc: true,
    loading: false,
    lastUpdated: null,
    inFlight: new Set(),
};

let shell = null;
let _autoStop = null;

function _dockerBadge(container) {
    if (container.status === 'running') return { tone: 'is-ok', label: 'Running' };
    if (container.status === 'exited') {
        const match = /^Exited \((\d+)\)/.exec(container.state || '');
        const code = match ? Number(match[1]) : 0;
        return code === 0 ? { tone: 'is-warn', label: 'Stopped' } : { tone: 'is-bad', label: `Failed (${code})` };
    }
    if (container.status === 'paused') return { tone: 'is-info', label: 'Paused' };
    const status = container.status || 'unknown';
    return { tone: 'is-info', label: status.charAt(0).toUpperCase() + status.slice(1) };
}

function _unitBadge(unit) {
    if (unit.active_state === 'failed') return { tone: 'is-bad', label: 'Failed' };
    if (unit.active_state === 'active') return { tone: 'is-ok', label: unit.sub_state === 'exited' ? 'Active' : 'Running' };
    if (['activating', 'deactivating', 'reloading'].includes(unit.active_state)) {
        return { tone: 'is-info', label: `${unit.active_state.charAt(0).toUpperCase()}${unit.active_state.slice(1)}…` };
    }
    return { tone: 'is-warn', label: 'Stopped' };
}

function _isRunning(item) {
    return item.kind === 'docker' ? item.status === 'running' : item.active_state === 'active';
}

function _isFailed(item) {
    if (item.kind === 'docker') {
        const match = /^Exited \((\d+)\)/.exec(item.state || '');
        return item.status === 'exited' && Boolean(match) && Number(match[1]) !== 0;
    }
    return item.active_state === 'failed';
}

function _sortItems(items) {
    const rank = (item) => (_isRunning(item) ? 0 : _isFailed(item) ? 1 : 2);
    return [...items].sort((a, b) => (rank(a) - rank(b)) || a.name.localeCompare(b.name));
}

function _visibleItems() {
    const query = state.query.trim().toLowerCase();
    let items;
    if (state.tab === 'docker') items = state.containers.map((item) => ({ kind: 'docker', ...item }));
    else if (state.tab === 'systemd') items = state.units.map((item) => ({ kind: 'systemd', ...item }));
    else items = [
        ...state.containers.map((item) => ({ kind: 'docker', ...item })),
        ...state.units.map((item) => ({ kind: 'systemd', ...item })),
    ];
    if (query) {
        items = items.filter((item) => [item.name, item.image || '', item.description || '', item.ports || '', item.compose_project || '']
            .join(' ').toLowerCase().includes(query));
    }
    // #481: an explicit header click overrides the default running→failed→stopped order.
    if (state.sortKey) {
        return sortItems(items, state.sortKey, state.sortAsc, (item, key) => (key === 'status'
            ? (item.kind === 'docker' ? _dockerBadge(item).label : _unitBadge(item).label)
            : item.name));
    }
    return _sortItems(items);
}

function _counts() {
    const all = [
        ...state.containers.map((item) => ({ kind: 'docker', ...item })),
        ...state.units.map((item) => ({ kind: 'systemd', ...item })),
    ];
    const running = all.filter(_isRunning).length;
    const failed = all.filter(_isFailed).length;
    return { running, failed, stopped: all.length - running - failed, total: all.length };
}

function _rowHtml(item) {
    const safe = escapeAttr(item.name);
    const running = _isRunning(item);
    const key = `${item.kind}:${item.name}`;
    const busy = state.inFlight.has(key);
    const disabledAttr = busy ? ' disabled' : '';
    let icon;
    let subLine;
    let badge;
    let detail;
    let actions;

    if (item.kind === 'docker') {
        icon = uiIcon('container', ICON_SIZES.lg);
        subLine = item.image || '';
        badge = _dockerBadge(item);
        if (busy) badge = { tone: 'is-info', label: 'Working…' };
        detail = item.ports && item.ports !== '—' ? escapeHtml(item.ports) : '<span class="ui-muted">no published ports</span>';
        actions = running
            ? `<button class="ui-btn small"${disabledAttr} data-service-action="stop" data-kind="docker" data-name="${safe}" data-testid="services-action-${safe}-stop">${uiIcon('stop', ICON_SIZES.sm)} Stop</button>
               <button class="ui-btn small"${disabledAttr} data-service-action="restart" data-kind="docker" data-name="${safe}" data-testid="services-action-${safe}-restart">${uiIcon('refresh', ICON_SIZES.sm)} Restart</button>`
            : `<button class="ui-btn small"${disabledAttr} data-service-action="start" data-kind="docker" data-name="${safe}" data-testid="services-action-${safe}-start">${uiIcon('play', ICON_SIZES.sm)} Start</button>`;
    } else {
        icon = uiIcon('settings', ICON_SIZES.lg);
        subLine = item.description || '';
        badge = _unitBadge(item);
        if (busy) badge = { tone: 'is-info', label: 'Working…' };
        const enabled = item.enabled_state || '';
        detail = enabled === 'enabled'
            ? '<span class="ui-tag is-ok">enabled at boot</span>'
            : enabled ? `<span class="ui-tag">${escapeHtml(enabled)}</span>` : '<span class="ui-muted">—</span>';
        actions = item.protected
            ? '<span class="ui-tag is-info">Protected</span>'
            : running
            ? `<button class="ui-btn small"${disabledAttr} data-service-action="stop" data-kind="systemd" data-name="${safe}" data-testid="services-action-${safe}-stop">${uiIcon('stop', ICON_SIZES.sm)} Stop</button>
               <button class="ui-btn small"${disabledAttr} data-service-action="restart" data-kind="systemd" data-name="${safe}" data-testid="services-action-${safe}-restart">${uiIcon('refresh', ICON_SIZES.sm)} Restart</button>`
            : `<button class="ui-btn small"${disabledAttr} data-service-action="start" data-kind="systemd" data-name="${safe}" data-testid="services-action-${safe}-start">${uiIcon('play', ICON_SIZES.sm)} Start</button>`;
        if (!item.protected && (enabled === 'enabled' || enabled === 'disabled')) {
            actions += enabled === 'enabled'
                ? `<button class="ui-btn small"${disabledAttr} data-service-action="disable" data-kind="systemd" data-name="${safe}" data-testid="services-action-${safe}-disable" title="Disable at boot">Disable</button>`
                : `<button class="ui-btn small"${disabledAttr} data-service-action="enable" data-kind="systemd" data-name="${safe}" data-testid="services-action-${safe}-enable" title="Enable at boot">Enable</button>`;
        }
    }

    // One viewer owns all diagnostics (docs/logs.md): a container streams
    // `docker logs`, a unit streams the journal for that exact unit.
    actions += `<button class="ui-btn small" data-service-logs data-kind="${item.kind}" data-name="${safe}" data-testid="services-logs-${safe}" title="Open this service in Logs">Logs</button>`;

    return `<tr data-testid="services-row-${safe}">
        <td>
            <div>${icon} <span class="path">${escapeHtml(item.name)}</span></div>
            ${subLine ? `<p class="ui-muted" title="${escapeAttr(subLine)}">${escapeHtml(subLine)}</p>` : ''}
        </td>
        <td data-testid="services-status-${safe}">
            <span class="ui-tag ${badge.tone}">${escapeHtml(badge.label)}</span>
            ${item.kind === 'docker' && item.state ? `<p class="ui-muted">${escapeHtml(item.state)}</p>` : ''}
        </td>
        <td>${detail}</td>
        <td class="actions"><div class="ui-row" style="justify-content:flex-end;">${actions}</div></td>
    </tr>`;
}

function _render() {
    if (!shell || !shell.root.isConnected) return;
    const counts = _counts();

    const chips = {
        running: shell.view.querySelector('#services-chip-running'),
        stopped: shell.view.querySelector('#services-chip-stopped'),
        failed: shell.view.querySelector('#services-chip-failed'),
    };
    if (chips.running) chips.running.textContent = `${counts.running} running`;
    if (chips.stopped) chips.stopped.textContent = `${counts.stopped} stopped`;
    if (chips.failed) {
        chips.failed.textContent = `${counts.failed} failed`;
        chips.failed.hidden = counts.failed === 0;
    }

    shell.view.querySelectorAll('[data-tab]').forEach((button) => {
        button.classList.toggle('primary', button.dataset.tab === state.tab);
    });

    // Search and source banners belong to the service tables, not the EthOS card.
    // (`hidden` loses to `.ui-toolbar { display:flex }`, so toggle display.)
    const searchRow = shell.view.querySelector('#servicesSearchRow');
    if (searchRow) searchRow.style.display = state.tab === 'ethos' ? 'none' : '';

    const banners = shell.view.querySelector('#servicesBanners');
    if (banners) {
        const html = [];
        if (state.tab !== 'systemd' && state.tab !== 'ethos' && state.dockerError) {
            html.push(`<div class="ui-callout error" data-testid="services-error-docker">Docker unavailable: ${escapeHtml(state.dockerError)}</div>`);
        }
        if (state.tab !== 'docker' && state.tab !== 'ethos' && state.systemdError) {
            html.push(`<div class="ui-callout error" data-testid="services-error-systemd">Systemd unavailable: ${escapeHtml(state.systemdError)}</div>`);
        }
        banners.innerHTML = html.join('');
    }

    const body = shell.view.querySelector('#servicesBody');
    if (body) {
        if (state.tab === 'ethos') {
            body.innerHTML = _ethosPanel();
            if (state.ethosError) wireStateActions(body, { retry: () => _loadEthos() });
        } else {
            const items = _visibleItems();
            body.innerHTML = `<section class="ui-panel"><div class="ui-table-wrap">
                <table class="ui-table" data-testid="services-table">
                    <thead><tr>${sortableTh('name', 'Service', state.sortKey, state.sortAsc)}${sortableTh('status', 'Status', state.sortKey, state.sortAsc)}<th>Details</th><th class="actions">Actions</th></tr></thead>
                    <tbody>${items.length
                        ? items.map(_rowHtml).join('')
                        : `<tr><td colspan="4">${emptyState({
                            title: state.query ? 'No matching services' : 'No services found',
                            hint: state.query ? `Nothing matches “${state.query}”.` : 'Docker and systemd returned no entries.',
                        })}</td></tr>`}</tbody>
                </table></div></section>`;
        }
    }

    const footer = shell.view.querySelector('#servicesFooter');
    if (footer) {
        const when = state.lastUpdated ? state.lastUpdated.toLocaleTimeString() : '—';
        if (state.tab === 'ethos') {
            footer.textContent = 'EthOS NAS service · systemd unit ethos-nas';
        } else {
            const scope = state.tab === 'docker'
                ? `${state.containers.length} containers`
                : state.tab === 'systemd'
                    ? `${state.units.length} units`
                    : `${state.containers.length} containers + ${state.units.length} units`;
            footer.textContent = `${counts.total} services · ${scope} · updated ${when}`;
        }
    }
}

/** The EthOS NAS service card (was the System Services app). */
function _ethosPanel() {
    if (state.ethosError) {
        return errorState({ detail: state.ethosError });
    }
    const data = state.ethos;
    if (!data) return skeletonRows(3);
    const busy = state.inFlight.has('ethos:ethos-nas');
    const running = data.active_state === 'running';
    const portOpen = data.port_9000_open;
    const scope = data.scope === 'system' ? 'System' : 'User-level';
    const bootTone = data.enabled_state === 'enabled' ? 'is-ok'
        : data.enabled_state === 'disabled' ? 'is-bad' : '';
    const disabledAttr = busy ? ' disabled' : '';
    const statusLabel = busy ? 'Working…' : running ? 'Running' : 'Stopped';
    const statusTone = busy ? 'is-info' : running ? 'is-ok' : 'is-bad';
    return `<section class="ui-panel" data-testid="ethos-service-card">
        <div class="ui-toolbar">
            <div>
                <h2>EthOS NAS Service</h2>
                <p class="ui-muted">State, port and boot behaviour. Stopping it ends this web UI.</p>
            </div>
            <div class="ui-row">
                <button class="ui-btn small" data-ethos-action="open-logs" data-testid="ethos-action-logs">${uiIcon('book', ICON_SIZES.sm)} Logs</button>
                <button class="ui-btn small" data-ethos-refresh data-testid="ethos-refresh-btn">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
            </div>
        </div>
        <div class="ui-panel-body" data-testid="ethos-status-content">
            <div class="ui-row">
                <span class="ui-tag ${statusTone}" data-testid="ethos-status-badge">${statusLabel}</span>
                <span class="ui-tag">${escapeHtml(scope)}</span>
                <span class="ui-tag ${portOpen ? 'is-ok' : 'is-warn'}">port 9000 ${portOpen ? 'open' : 'closed'}</span>
                <span class="ui-tag ${bootTone}">boot: ${escapeHtml(data.enabled_state || 'unknown')}</span>
            </div>
            ${data.user_service_file_exists ? '<p class="ui-muted">Unit file: ~/.config/systemd/user/ethos-nas.service</p>' : ''}
            <div class="ui-row">
                ${running
                    ? `<button class="ui-btn small"${disabledAttr} data-ethos-action="restart" data-testid="ethos-action-restart">${uiIcon('refresh', ICON_SIZES.sm)} Restart</button>
                       <button class="ui-btn small danger"${disabledAttr} data-ethos-action="stop" data-testid="ethos-action-stop">${uiIcon('stop', ICON_SIZES.sm)} Stop</button>`
                    : `<button class="ui-btn small primary"${disabledAttr} data-ethos-action="start" data-testid="ethos-action-start">${uiIcon('play', ICON_SIZES.sm)} Start</button>`}
                <button class="ui-btn small"${disabledAttr} data-ethos-action="toggle-enable" data-testid="ethos-action-toggle-enable">
                    ${data.enabled_state === 'enabled' ? 'Disable boot start' : 'Enable boot start'}
                </button>
            </div>
        </div>
    </section>`;
}

async function _loadEthos() {
    if (!shell) return;
    try {
        state.ethos = await apiRequest('/api/ethos-nas-service/status');
        state.ethosError = null;
    } catch (err) {
        state.ethosError = err?.detail || err?.message || 'Unknown error';
        logError('Services: EthOS service status unavailable', state.ethosError);
    }
    if (!shell.root.isConnected) return;
    if (state.tab === 'ethos') _render();
}

function _openServiceLogs(kind, name) {
    if (!name) return;
    openLogs(kind === 'docker' ? { container: name } : { unit: name });
}

async function _load(silent = false) {
    if (state.loading || !shell) return;
    state.loading = true;
    const body = shell.view.querySelector('#servicesBody');
    if (!silent && body && state.tab !== 'ethos') body.innerHTML = skeletonRows(8);

    const [containers, units] = await Promise.allSettled([
        apiRequest('/api/containers'),
        apiRequest('/api/systemd'),
    ]);

    if (containers.status === 'fulfilled' && containers.value) {
        state.containers = Array.isArray(containers.value.containers) ? containers.value.containers : [];
        state.dockerError = null;
    } else {
        const error = containers.reason || {};
        state.dockerError = error.detail || error.message || 'request failed';
        logError('Services: Docker source unavailable', state.dockerError);
    }

    if (units.status === 'fulfilled' && units.value) {
        state.units = Array.isArray(units.value.services) ? units.value.services : [];
        state.systemdError = null;
    } else {
        const error = units.reason || {};
        state.systemdError = error.detail || error.message || 'request failed';
        logError('Services: systemd source unavailable', state.systemdError);
    }

    state.lastUpdated = new Date();
    state.loading = false;
    _render();
    shell.setStatus(state.dockerError && state.systemdError ? 'Both sources unavailable' : 'Service list updated',
        state.dockerError && state.systemdError ? 'error' : 'ok');
}

export async function renderServicesPage(body) {
    if (!body) return;
    if (_autoStop) { _autoStop(); _autoStop = null; }
    // Old links may target the retired System Services window.
    const ctx = consumeContext('services');
    if (ctx && TABS.some(([id]) => id === ctx.tab)) state.tab = ctx.tab;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'services',
        title: 'Service Manager',
        subtitle: 'The EthOS NAS service, Docker containers and systemd units.',
        icon: 'settings',
        sections: [{ id: 'services', label: 'Services' }],
        rail: false,
        note: 'Restarting a service briefly interrupts its app.',
    });
    shell.view.setAttribute('data-testid', 'services-app');
    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <div class="ui-row">
                <span id="services-chip-running" class="ui-tag is-ok" data-testid="services-chip-running">0 running</span>
                <span id="services-chip-stopped" class="ui-tag is-warn" data-testid="services-chip-stopped">0 stopped</span>
                <span id="services-chip-failed" class="ui-tag is-bad" data-testid="services-chip-failed" hidden>0 failed</span>
            </div>
            <div class="ui-row">
                ${TABS.map(([tab, label]) => `<button class="ui-btn small${tab === state.tab ? ' primary' : ''}" data-tab="${tab}" data-testid="services-tab-${tab}">${label}</button>`).join('')}
            </div>
        </div>
        <div class="ui-toolbar" id="servicesSearchRow">
            <input id="servicesSearch" class="ui-input" data-testid="services-search" type="search" placeholder="Search by name, image or description…" aria-label="Search services">
            <button class="ui-btn small" data-testid="services-refresh-btn">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
        </div>
        <div id="servicesBanners" data-testid="services-banners"></div>
        <div id="servicesBody" data-testid="services-body" style="min-height:180px;">${skeletonRows(8)}</div>
        <p id="servicesFooter" class="ui-muted" data-testid="services-footer">Loading…</p>`;

    const search = shell.view.querySelector('#servicesSearch');
    search.value = state.query;
    search.addEventListener('input', () => {
        state.query = search.value || '';
        _render();
    });
    shell.view.querySelector('[data-testid="services-refresh-btn"]')?.addEventListener('click', () => {
        _load(false);
        if (state.tab === 'ethos') _loadEthos();
    });
    shell.view.querySelectorAll('[data-tab]').forEach((button) => {
        button.addEventListener('click', () => {
            state.tab = button.dataset.tab;
            _render();
            // Always refetch on entry (#260): the badge/port/boot state of the
            // EthOS NAS service goes stale after restarts or enable toggles.
            if (state.tab === 'ethos') _loadEthos();
        });
    });
    // One delegated handler: the body is re-rendered on every tab switch, so
    // listeners bound to its children would be lost.
    shell.view.addEventListener('click', (event) => {
        const header = event.target.closest('th[data-sort]');
        if (header) {
            ({ key: state.sortKey, asc: state.sortAsc } = nextSort(state.sortKey, state.sortAsc, header.dataset.sort));
            _render();
            return;
        }
        if (event.target.closest('[data-ethos-refresh]')) { _loadEthos(); return; }
        const serviceBtn = event.target.closest('[data-service-action]');
        if (serviceBtn) {
            _action(serviceBtn.dataset.kind, serviceBtn.dataset.name, serviceBtn.dataset.serviceAction);
            return;
        }
        const logsBtn = event.target.closest('[data-service-logs]');
        if (logsBtn) { _openServiceLogs(logsBtn.dataset.kind, logsBtn.dataset.name); return; }
        const ethosBtn = event.target.closest('[data-ethos-action]');
        if (ethosBtn) ethosAction(ethosBtn.dataset.ethosAction);
    });

    shell.setStatus('Loading services…');
    await _load(false);
    if (state.tab === 'ethos') await _loadEthos();

    if (_autoStop) _autoStop();
    // The EthOS card is part of the refresh cycle only while its tab is active
    // (#260) — other tabs must not generate extra /api/ethos-nas-service requests.
    _autoStop = poll(async () => {
        const tasks = [_load(true)];
        if (state.tab === 'ethos') tasks.push(_loadEthos());
        await Promise.allSettled(tasks);
    }, AUTO_REFRESH_MS,
        { appId: 'services', immediate: false, name: 'services' });
}

/** Restart/stop/start the EthOS NAS unit itself (admin-only server side). */
async function ethosAction(action) {
    if (action === 'open-logs') { openLogs({ unit: 'ethos-nas' }); return; }
    if (action === 'toggle-enable') {
        const ok = await showConfirm('EthOS NAS Service', 'Toggle auto-start on boot?');
        if (!ok) return;
        try {
            await apiRequest('/api/ethos-nas-service/toggle-enable', { method: 'POST' });
            notify({ kind: 'success', message: 'Auto-start preference updated' });
        } catch (err) {
            logError('Services: toggling EthOS auto-start failed', err?.detail || err?.message);
            notify({ kind: 'error', message: err?.detail || err?.message || 'Could not toggle auto-start' });
        }
        await _loadEthos();
        return;
    }
    const ok = await showConfirm('EthOS NAS Service',
        `${action.charAt(0).toUpperCase()}${action.slice(1)} the EthOS NAS service?`,
        { danger: action === 'stop' });
    if (!ok) return;
    const key = 'ethos:ethos-nas';
    state.inFlight.add(key);
    _render();
    try {
        await apiRequest('/api/ethos-nas-service/action', { method: 'POST', body: { action } });
        notify({ kind: 'success', message: `EthOS NAS service ${action} — success` });
    } catch (err) {
        logError(`Services: EthOS service ${action} failed`, err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || `Failed to ${action}` });
    } finally {
        state.inFlight.delete(key);
        await _loadEthos();
        _render();
    }
}

async function _action(kind, name, action) {
    const labels = {
        start: 'Start', stop: 'Stop', restart: 'Restart',
        enable: 'Enable at boot', disable: 'Disable at boot',
    };
    const target = kind === 'docker' ? `container “${name}”` : `service “${name}”`;
    const ok = await showConfirm('Service Manager', `${labels[action] || action} ${target}?`);
    if (!ok) return;

    const key = `${kind}:${name}`;
    state.inFlight.add(key);
    _render();
    try {
        const url = kind === 'docker'
            ? `/api/containers/${encodeURIComponent(name)}/action`
            : `/api/systemd/${encodeURIComponent(name)}/action`;
        await apiRequest(url, { method: 'POST', body: { action } });
        notify({ kind: 'success', message: `${labels[action] || action}: ${name}` });
        await _load(true);
    } catch (err) {
        logError(`Services: ${action} ${name} failed`, err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || `Failed to ${action} ${name}` });
    } finally {
        state.inFlight.delete(key);
        _render();
    }
}
