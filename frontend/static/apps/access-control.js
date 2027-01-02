// EthOS NAS — Firewall & Access Control (rail: Overview · UFW · Intrusions · Logins · Bans)
import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest, notifySessionEnd, setToken } from '../core/api.js';
import { notify } from '../core/notification-center.js';
import { showAlert, showConfirm, showFormModal } from '../core/modal.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { poll } from '../core/poller.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';

const SECTIONS = [
    { id: 'overview', label: 'Overview', title: 'Security Overview', subtitle: 'Firewall state, blocked traffic and login failures.', testId: 'sec-tab-overview' },
    { id: 'ufw', label: 'UFW Firewall', title: 'UFW Firewall', subtitle: 'Rules and defaults managed through UFW.', testId: 'sec-tab-ufw' },
    { id: 'autoban', label: 'Auto-ban', title: 'Auto-ban', subtitle: 'Temporary, escalating bans for repeat offenders — local networks are never blocked.', testId: 'sec-tab-autoban' },
    { id: 'intrusions', label: 'Intrusion Attempts', title: 'Intrusion Attempts', subtitle: 'Blocked packets from the UFW log, live.', testId: 'sec-tab-intrusions' },
    { id: 'logins', label: 'Failed Logins', title: 'Failed Logins', subtitle: 'Authentication failures grouped by source IP.', testId: 'sec-tab-logins' },
    { id: 'bans', label: 'Bans', title: 'Bans', subtitle: 'Manual (permanent) and automatic (temporary) UFW drop rules.', testId: 'sec-tab-bans' },
    { id: 'account', label: 'Account', title: 'Account & keys', subtitle: 'Session, API keys, two-factor and active sessions.', testId: 'sec-tab-account' },
    { id: 'login-guard', label: 'Login guard', title: 'Sign-in guard', subtitle: 'Brute-force protection, trusted IPs and blocked addresses.', testId: 'sec-tab-login-guard' },
];

// Rules whose removal can cut off the NAS itself (installed by the backend
// baseline before `ufw enable`) — deleting them needs an explicit warning.
// `ethos-docker` covers the host's own Docker bridge subnets (a package or a VPN
// peer reaching host services); it is reconciled automatically, so deleting it
// only lasts until the next sweep.
const BASELINE_COMMENTS = new Set(['ethos-web', 'ethos-api', 'ethos-lan', 'ethos-docker']);

const TILE_ACTIONS = {
    'goto-intrusions': 'View attempts →',
    'goto-bans': 'Manage →',
    'goto-logins': 'View details →',
    'goto-autoban': 'Configure →',
};

// ── Shared UFW status fragments ─────────────────────────────────────────────
// The same badge/callout/action block appears on several tabs; keep one source
// of truth so wording, tones and testids cannot drift between sections.

function _ufwBadge(ufw = {}) {
    if (ufw.installed === false) return '<span class="ui-tag is-bad">not installed</span>';
    if (ufw.error) return '<span class="ui-tag is-warn" title="UFW state could not be read">unknown</span>';
    return ufw.enabled
        ? '<span class="ui-tag is-ok">enabled</span>'
        : '<span class="ui-tag is-bad">disabled</span>';
}

function _ufwDefaults(defaults = {}) {
    const value = defaults || {};
    return `${value.incoming ?? '?'} / ${value.outgoing ?? '?'} / ${value.routed ?? '?'}`;
}

function _ufwDisabledCallout(text, { testId = '', icon = false } = {}) {
    const attr = testId ? ` data-testid="${testId}"` : '';
    return `<div class="ui-callout"${attr}>${icon ? `${uiIcon('alert', ICON_SIZES.md)} ` : ''}${text}</div>`;
}

function _ufwLoggingOffCallout({ text, withButton = false }) {
    const button = withButton
        ? ' <div class="ui-row ui-panel-body"><button class="ui-btn small primary" data-action="logging-on">Enable logging</button></div>'
        : '';
    return `<div class="ui-callout">${uiIcon('alert', ICON_SIZES.md)} ${text}${button}</div>`;
}

function _ufwLoggingTag(known, enabled) {
    if (!known) return '';
    return enabled
        ? '<span class="ui-tag is-ok">UFW logging on</span>'
        : '<button class="ui-btn small primary" data-action="logging-on" data-testid="sec-intr-log-on">Enable UFW logging</button>';
}

function _ufwActions(enabled, addRuleTestId, className = 'ui-row') {
    return `<div class="${className}">
        <button class="ui-btn small" data-action="ufw-enable" data-testid="sec-ufw-enable" ${enabled ? 'disabled' : ''}>${uiIcon('lock', ICON_SIZES.sm)} Enable</button>
        <button class="ui-btn small" data-action="ufw-disable" data-testid="sec-ufw-disable" ${enabled ? '' : 'disabled'}>${uiIcon('unlock', ICON_SIZES.sm)} Disable</button>
        <button class="ui-btn small primary" data-action="add-rule" data-testid="${addRuleTestId}">${uiIcon('plus', ICON_SIZES.sm)} Add rule</button>
    </div>`;
}

function _wireUfwActions(root) {
    root.querySelector('[data-action="ufw-enable"]')?.addEventListener('click', () => _setUfw(true));
    root.querySelector('[data-action="ufw-disable"]')?.addEventListener('click', () => _setUfw(false));
    root.querySelector('[data-action="add-rule"]')?.addEventListener('click', () => _openRuleForm());
    root.querySelector('[data-action="logging-on"]')?.addEventListener('click', () => _setLogging(true));
}

let shell = null;
let navToken = 0;
let activeTab = 'overview';
let loginsHours = 24;
let loginsLimit = 50;
let intrHours = 24;
let extOnly = false;
let live = true;
let liveTimer = null;
let selectedIps = new Set();
let autobanPreview = null;
let autobanTimer = null;

export async function renderAccessControlPage(body) {
    shell?.destroy();
    _stopIntrLive();
    selectedIps = new Set();
    shell = mountShell(body, {
        idPrefix: 'security',
        title: 'Firewall & Access Control',
        subtitle: 'UFW, blocked traffic and bans.',
        icon: 'shield',
        sections: SECTIONS,
        note: 'Changes apply immediately to the host firewall.',
    });
    shell.onSection(_runSection);
    shell.setActive('overview');
}

function _runSection(id) {
    activeTab = id;
    _stopIntrLive();
    _stopAutobanLive();
    if (shell?.view) {
        shell.view.onclick = null;
        shell.view.onchange = null;
        shell.view.oninput = null;
        delete shell.view.dataset.loaded;
        delete shell.view.dataset.dirty;
    }
    const token = ++navToken;
    const isCurrent = () => token === navToken && shell && shell.root.isConnected && activeTab === id;
    const loader = LOADERS[id];
    if (loader) loader(isCurrent);
}

// ════════════════════════════════════════════════════════════════════════════
// Overview
// ════════════════════════════════════════════════════════════════════════════

async function loadOverview(isCurrent) {
    shell.view.innerHTML = skeletonRows(4);
    shell.setStatus('Loading firewall status…');
    try {
        const data = await apiRequest('/api/security/status');
        if (!isCurrent()) return;

        const ufw = data.ufw || {};
        const stateTag = _ufwBadge(ufw);

        const autoban = data.autoban || {};
        const autobanValue = autoban.enabled ? (autoban.dry_run ? 'DRY-RUN' : 'ON') : 'OFF';
        const tile = (testId, label, value, detail, actionLabel, action) => `<section class="ui-panel" data-testid="${testId}">
            <div class="ui-toolbar"><h2>${escapeHtml(label)}</h2>${actionLabel ? `<span class="ui-tag is-info">${escapeHtml(actionLabel)}</span>` : ''}</div>
            <div class="ui-panel-body">
                <div class="ui-summary-value">${value}</div>
                <p class="ui-muted">${escapeHtml(detail)}</p>
                ${action ? `<button class="ui-btn small" data-action="${action}">${escapeHtml(TILE_ACTIONS[action] || 'Open →')}</button>` : ''}
            </div>
        </section>`;

        shell.view.innerHTML = `
            <div class="ui-grid">
                <section class="ui-panel" data-testid="sec-card-ufw">
                    <div class="ui-toolbar">
                        <h2>${uiIcon('shield', ICON_SIZES.md)} UFW Firewall</h2>
                        ${stateTag}
                    </div>
                    <div class="ui-panel-body">
                        ${_kv([
                            ['Logging', ufw.logging ? 'on' : 'off'],
                            ['Rules', String(ufw.rules_count ?? '—')],
                            ['Defaults', _ufwDefaults(ufw.defaults)],
                        ])}
                        ${ufw.error ? `<p class="ui-callout error">${escapeHtml(ufw.error)}</p>` : ''}
                        ${_ufwActions(ufw.enabled, 'sec-add-rule', 'ui-row ui-panel-body')}
                    </div>
                </section>
                ${tile('sec-card-blocked', 'Blocked packets', Number(data.blocked_packets_24h ?? 0), 'last 24h', 'View attempts →', 'goto-intrusions')}
                ${tile('sec-card-bans', 'Active bans', Number(data.bans_count ?? 0), 'manual + auto UFW deny rules', 'Manage →', 'goto-bans')}
                ${tile('sec-card-logins', 'Failed logins', Number(data.failed_logins_24h ?? 0), 'last 24h', 'View details →', 'goto-logins')}
                ${tile('sec-card-autoban', 'Auto-ban', autobanValue, `${Number(autoban.banned_today ?? 0)} blocked today · ${Number(autoban.active_bans ?? 0)} active`, 'Configure →', 'goto-autoban')}
            </div>
            ${ufw.installed !== false && !ufw.error && !ufw.logging
                ? _ufwLoggingOffCallout({
                    text: 'UFW packet logging is off — intrusion attempts are not recorded.',
                    withButton: true,
                })
                : ''}`;

        _wireOverviewActions();
        shell.setStatus(ufw.enabled ? 'UFW enabled' : 'UFW disabled', ufw.enabled ? 'ok' : 'warn');
    } catch (err) {
        if (!isCurrent()) return;
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(shell.view, { retry: () => _runSection(activeTab) });
        shell.setStatus('Could not read firewall status', 'error');
        logError('Security: overview unavailable', err?.detail || err?.message);
    }
}

function _wireOverviewActions() {
    _wireUfwActions(shell.view);
    for (const [action, tab] of [['goto-intrusions', 'intrusions'], ['goto-bans', 'bans'],
        ['goto-logins', 'logins'], ['goto-autoban', 'autoban']]) {
        shell.view.querySelector(`[data-action="${action}"]`)?.addEventListener('click', () => shell.setActive(tab));
    }
}

async function _setUfw(enabled) {
    if (!enabled) {
        const ok = await showConfirm('Disable UFW', 'Disable the UFW firewall?', { danger: true });
        if (!ok) return;
    }
    try {
        await apiRequest(`/api/security/ufw/${enabled ? 'enable' : 'disable'}`, { method: 'POST' });
        notify({ kind: 'success', message: enabled ? 'UFW enabled' : 'UFW disabled' });
        shell.setActive(activeTab);
    } catch (err) {
        logError(`Security: UFW ${enabled ? 'enable' : 'disable'} failed`, err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'UFW action failed' });
    }
}

async function _setLogging(enabled) {
    try {
        await apiRequest('/api/security/ufw/logging', { method: 'POST', body: { enabled } });
        notify({ kind: 'success', message: `UFW logging ${enabled ? 'enabled' : 'disabled'}` });
        shell.setActive(activeTab);
    } catch (err) {
        logError('Security: UFW logging failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'UFW logging failed' });
    }
}

// ════════════════════════════════════════════════════════════════════════════
// UFW rules
// ════════════════════════════════════════════════════════════════════════════

async function loadUfw(isCurrent) {
    shell.view.innerHTML = skeletonRows(6);
    shell.setStatus('Loading UFW rules…');
    try {
        const [data, dockerPorts] = await Promise.all([
            apiRequest('/api/security/ufw/rules'),
            apiRequest('/api/security/docker-ports').catch((err) => {
                logError('Security: docker ports unavailable', err?.detail || err?.message);
                return null;
            }),
        ]);
        if (!isCurrent()) return;
        const rules = data.rules || [];
        const defaults = data.defaults || {};

        const rows = rules.map((rule, index) => {
            const num = rule.num ?? (index + 1);
            const baseline = BASELINE_COMMENTS.has((rule.comment || '').trim());
            return `<tr>
                <td>${num}</td>
                <td>${_actionTag(rule.action)}</td>
                <td>${escapeHtml(rule.direction || '—')}</td>
                <td class="path">${escapeHtml(rule.from || '—')}</td>
                <td class="path">${escapeHtml(rule.to || '—')}</td>
                <td>${rule.ipv6 ? 'v6' : ''}</td>
                <td>${escapeHtml(rule.comment || '—')}${baseline ? ' <span class="ui-tag is-warn" title="Baseline rule — removing it can cut off EthOS access">baseline</span>' : ''}</td>
                <td class="actions"><button class="ui-btn small danger" data-action="delete-rule"
                        data-num="${num}" data-comment="${escapeAttr((rule.comment || '').trim())}"
                        data-testid="sec-ufw-del-${num}">${uiIcon('trash', ICON_SIZES.sm)} Delete</button></td>
            </tr>`;
        }).join('');

        shell.view.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2 data-testid="sec-ufw-status">${_ufwBadge({ enabled: data.enabled })}
                        logging ${data.logging ? 'on' : 'off'} · ${rules.length} rule(s)</h2>
                    <p class="ui-muted">Defaults (in/out/routed): ${escapeHtml(_ufwDefaults(defaults))}</p>
                </div>
                ${_ufwActions(data.enabled, 'sec-add-rule-btn')}
            </div>
            ${!data.enabled ? _ufwDisabledCallout('UFW is disabled — the ruleset below may be incomplete.', { testId: 'sec-ufw-inactive-note' }) : ''}
            ${rules.length
                ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-ufw-table">
                        <thead><tr><th>#</th><th>Action</th><th>Direction</th><th>From</th><th>To</th><th>IPv6</th><th>Comment</th><th class="actions"></th></tr></thead>
                        <tbody>${rows}</tbody>
                    </table></div></div>`
                : emptyState({ icon: 'shield', title: 'No UFW rules configured', hint: 'Add a rule to allow or deny traffic.' })}
            ${_dockerPortsPanel(dockerPorts)}`;

        _wireUfwActions(shell.view);
        _wireDockerPorts(shell.view);
        shell.view.querySelectorAll('[data-action="delete-rule"]').forEach((button) => {
            button.addEventListener('click', () => _deleteRule(Number(button.dataset.num), button.dataset.comment || ''));
        });
        shell.setStatus(`${rules.length} rule(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(shell.view, { retry: () => _runSection(activeTab) });
        shell.setStatus('Could not read UFW rules', 'error');
        logError('Security: UFW rules unavailable', err?.detail || err?.message);
    }
}

// ── Docker subnet access (issue #28) ────────────────────────────────────────
// The host's Docker bridge subnets may reach only the ports listed here
// (`ethos-docker` rules, reconciled automatically). Operators extend the list
// for package health ports etc. without hand-writing UFW rules.

function _dockerPortsPanel(dockerPorts) {
    if (!dockerPorts) return '';
    const ports = dockerPorts.ports || [];
    const tags = ports.map((port) => `<span class="ui-tag" data-testid="sec-docker-port-${escapeAttr(String(port))}">
            ${escapeHtml(String(port))}/tcp
            <button class="ui-btn small danger" data-action="docker-port-del" data-port="${escapeAttr(String(port))}"
                    aria-label="Remove port ${escapeAttr(String(port))}" data-testid="sec-docker-port-del-${escapeAttr(String(port))}">×</button>
        </span>`).join(' ');
    return `<section class="ui-panel" data-testid="sec-docker-ports">
        <div class="ui-toolbar"><h2>Docker subnet access</h2><span class="ui-tag is-info">ethos-docker</span></div>
        <div class="ui-panel-body">
            <p class="ui-muted">The host's Docker bridge subnets may reach only these host ports (TCP).
                Rules are reconciled automatically; removing a port deletes its rules on the next sweep.</p>
            <div class="ui-row" data-testid="sec-docker-port-list">${tags || '<span class="ui-muted">no ports</span>'}</div>
            <div class="ui-row">
                <input id="docker-port-input" class="ui-input mono" type="number" min="1" max="65535"
                       placeholder="Port (e.g. 8090)" aria-label="Docker allow port" data-testid="sec-docker-port-input">
                <button class="ui-btn small primary" data-action="docker-port-add" data-testid="sec-docker-port-add">${uiIcon('plus', ICON_SIZES.sm)} Add port</button>
            </div>
        </div>
    </section>`;
}

function _wireDockerPorts(root) {
    root.querySelector('[data-action="docker-port-add"]')?.addEventListener('click', _addDockerPort);
    root.querySelectorAll('[data-action="docker-port-del"]').forEach((button) => {
        button.addEventListener('click', () => _delDockerPort(Number(button.dataset.port)));
    });
}

async function _saveDockerPorts(ports) {
    try {
        await apiRequest('/api/security/docker-ports', { method: 'PUT', body: { ports } });
        notify({ kind: 'success', message: 'Docker subnet ports updated' });
        shell.setActive('ufw');
    } catch (err) {
        logError('Security: docker ports update failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not update the ports' });
    }
}

async function _addDockerPort() {
    const input = shell.view.querySelector('#docker-port-input');
    const port = Number(input?.value);
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
        notify({ kind: 'error', message: 'Enter a port between 1 and 65535' });
        return;
    }
    let current = [];
    try {
        const data = await apiRequest('/api/security/docker-ports');
        current = data.ports || [];
    } catch (err) {
        logError('Security: docker ports unavailable', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not read the ports' });
        return;
    }
    if (current.includes(port)) {
        notify({ kind: 'error', message: `Port ${port} is already allowed` });
        return;
    }
    await _saveDockerPorts([...current, port]);
}

async function _delDockerPort(port) {
    let current = [];
    try {
        const data = await apiRequest('/api/security/docker-ports');
        current = data.ports || [];
    } catch (err) {
        logError('Security: docker ports unavailable', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not read the ports' });
        return;
    }
    const ok = await showConfirm(
        'Remove Docker allow port',
        `Containers will no longer reach host port ${port}/tcp (rules are removed on the next reconcile). Continue?`,
        { danger: true },
    );
    if (!ok) return;
    await _saveDockerPorts(current.filter((value) => Number(value) !== port));
}

function _actionTag(action) {
    const value = String(action || '—');
    const tone = ['allow', 'accept'].includes(value) ? 'is-ok'
        : ['drop', 'reject', 'deny'].includes(value) ? 'is-bad' : 'is-warn';
    return `<span class="ui-tag ${tone}">${escapeHtml(value)}</span>`;
}

async function _openRuleForm() {
    const values = await showFormModal({
        title: 'Add UFW rule',
        confirmLabel: 'Save rule',
        bodyHtml: `
            <div class="ui-fields">
                <div class="ui-field"><label for="rule-action">Action</label>
                    <select id="rule-action" name="action" class="ui-select" aria-label="Rule action">
                        <option value="allow">allow</option><option value="deny">deny (drop)</option>
                        <option value="reject">reject</option><option value="limit">limit (rate-limit)</option>
                    </select></div>
                <div class="ui-field"><label for="rule-proto">Protocol</label>
                    <select id="rule-proto" name="protocol" class="ui-select" aria-label="Protocol">
                        <option value="tcp">tcp</option><option value="udp">udp</option>
                        <option value="any">any</option><option value="icmp">icmp (no port)</option>
                    </select></div>
                <div class="ui-field full"><label for="rule-port">Port (optional)</label>
                    <input id="rule-port" name="port" class="ui-input mono" placeholder="e.g. 22, 8000:8100"></div>
                <div class="ui-field full"><label for="rule-source">Source (optional)</label>
                    <input id="rule-source" name="source" class="ui-input mono" placeholder="any / IP / CIDR"></div>
                <div class="ui-field full"><label for="rule-comment">Comment (optional)</label>
                    <input id="rule-comment" name="comment" class="ui-input" placeholder="e.g. allow ssh from office"></div>
            </div>
            <p class="ui-muted ui-panel-body">ICMP is a protocol, not a port — the port field is ignored for it.</p>`,
    });
    if (!values) return;
    try {
        const result = await apiRequest('/api/security/ufw/rules', {
            method: 'POST',
            body: {
                action: values.action || 'allow',
                protocol: values.protocol || 'tcp',
                port: values.protocol === 'icmp' ? '' : (values.port || '').trim(),
                source: (values.source || '').trim(),
                comment: (values.comment || '').trim(),
            },
        });
        notify({ kind: 'success', message: result?.num ? `UFW rule added (#${result.num})` : 'UFW rule added' });
        shell.setActive('ufw');
    } catch (err) {
        logError('Security: adding UFW rule failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not add the rule' });
    }
}

async function _deleteRule(num, comment) {
    const baseline = BASELINE_COMMENTS.has((comment || '').trim());
    const ok = await showConfirm(
        baseline ? 'Delete baseline rule' : 'Delete rule',
        baseline
            ? `Rule #${num} ("${comment}") keeps EthOS reachable. Deleting it while UFW is enabled can cut off the web UI and the phones.\n\nDelete anyway?`
            : `Delete UFW rule #${num}?`,
        { danger: true },
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/security/ufw/rules/${encodeURIComponent(num)}`, { method: 'DELETE' });
        notify({ kind: 'success', message: 'UFW rule deleted' });
        shell.setActive('ufw');
    } catch (err) {
        logError('Security: deleting UFW rule failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not delete the rule' });
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Intrusion attempts
// ════════════════════════════════════════════════════════════════════════════

function _stopIntrLive() {
    if (liveTimer) { liveTimer(); liveTimer = null; }
}

function _startIntrLive(isCurrent) {
    _stopIntrLive();
    if (!live) return;
    liveTimer = poll(() => loadIntrusions(isCurrent || (() => activeTab === 'intrusions')), 5000,
        { appId: 'access-control', immediate: false, name: 'intrusions' });
}

async function loadIntrusions(isCurrent) {
    const content = shell.view;
    const hadContent = content.dataset.loaded === '1';
    if (!hadContent) content.innerHTML = skeletonRows(8);
    shell.setStatus(hadContent ? 'Refreshing…' : 'Loading blocked packets…');

    try {
        const [data, bans] = await Promise.all([
            apiRequest(`/api/security/firewall-log?hours=${intrHours}&limit=50&external=${extOnly ? 'true' : 'false'}`),
            apiRequest('/api/security/bans').catch((err) => {
                logError('Security: bans unavailable', err?.detail || err?.message);
                return { bans: [] };
            }),
        ]);
        if (!isCurrent()) return;
        content.dataset.loaded = '1';
        const bannedSet = new Set((bans.bans || []).map((ban) => ban.ip));

        const top = data.by_ip || [];
        const events = data.events || [];
        // Aggregate per service for analytics
        const serviceMap = new Map();
        for (const ev of events) {
            const svc = ev.service || ev.dport || 'unknown';
            serviceMap.set(svc, (serviceMap.get(svc) || 0) + 1);
        }
        const topServices = [...serviceMap.entries()].sort((a,b)=>b[1]-a[1]).slice(0,10);
        const serviceRows = topServices.map(([svc,cnt])=>`<span class="ui-tag">${escapeHtml(svc)}: ${cnt}</span>`).join(' ');
        const selectable = top.slice(0, 25).filter((row) => !bannedSet.has(row.ip)).map((row) => row.ip);
        const allSelected = selectable.length > 0 && selectable.every((ip) => selectedIps.has(ip));

        const topRows = top.slice(0, 25).map((row) => {
            const banned = bannedSet.has(row.ip);
            const ipAttr = escapeAttr(row.ip);
            return `<tr>
                <td><input type="checkbox" class="ui-check" data-ip="${ipAttr}" data-action="select-ip"
                        ${selectedIps.has(row.ip) && !banned ? 'checked' : ''} ${banned ? 'disabled' : ''}></td>
                <td data-testid="sec-intr-ip-${ipAttr}" class="path">${escapeHtml(row.ip)}
                    ${banned ? ` <span class="ui-tag is-ok" data-testid="sec-intr-banned-badge-${ipAttr}">banned</span>` : ''}</td>
                <td><span class="ui-tag is-bad">${Number(row.count) || 0}</span></td>
                <td>${_portTags(row.ports)}</td>
                <td class="ui-muted">${_ts(row.first_ts)}</td>
                <td class="ui-muted">${_ts(row.last_ts)}</td>
                <td class="actions">${banned
                    ? `<button class="ui-btn small" data-action="unban" data-ip="${ipAttr}" data-testid="sec-intr-banned-${ipAttr}">${uiIcon('check', ICON_SIZES.sm)} Banned</button>`
                    : `<button class="ui-btn small danger" data-action="ban" data-ip="${ipAttr}" data-testid="sec-intr-ban-${ipAttr}">${uiIcon('ban', ICON_SIZES.sm)} Ban</button>`}</td>
            </tr>`;
        }).join('');

        const eventRows = events.map((event) => `<tr>
            <td class="ui-muted">${_ts(event.ts)}</td>
            <td class="path">${escapeHtml(event.ip || '—')}${event.ip && bannedSet.has(event.ip) ? ' <span class="ui-tag is-ok">banned</span>' : ''}</td>
            <td>${escapeHtml((event.proto || '?').toUpperCase())}</td>
            <td class="path">${escapeHtml(event.dport ? `${event.dport}${event.service ? ` ${event.service}` : ''}` : (event.service || '—'))}</td>
            <td class="path">${escapeHtml(event.sport || '—')}</td>
            <td>${escapeHtml(event.iface || '—')}</td>
        </tr>`).join('');

        const loggingTag = _ufwLoggingTag(data.logging_known, data.logging_enabled);

        content.innerHTML = `
            <div class="ui-toolbar">
                <div class="ui-row">
                    <button class="ui-btn small" data-action="live" data-testid="sec-intr-live">
                        ${live ? uiIcon('pause', ICON_SIZES.sm) + ' Pause' : uiIcon('play', ICON_SIZES.sm) + ' Live (5s)'}
                    </button>
                    <button class="ui-btn small" data-action="export-csv" data-testid="sec-intr-export">${uiIcon('download', ICON_SIZES.sm)} Export CSV</button>
                    <select class="ui-select" data-action="hours" data-testid="sec-intr-hours" aria-label="Intrusion time range">
                        ${_hourOptions(intrHours)}
                    </select>
                    <label class="ui-check"><input type="checkbox" data-action="external" data-testid="sec-intr-ext" ${extOnly ? 'checked' : ''}> External IPs only</label>
                </div>
                <div class="ui-row">
                    ${loggingTag}
                    <span class="ui-tag">${Number(data.total_events) || 0} blocked</span>
                </div>
            </div>
            ${data.logging_known && !data.logging_enabled
                ? _ufwLoggingOffCallout({ text: 'UFW packet logging is disabled — blocked packets are not recorded.' })
                : ''}
            ${serviceRows ? `<div class="ui-panel"><div class="ui-panel-body"><strong>Top services targeted:</strong> ${serviceRows}</div></div>` : ''}
            ${top.length || events.length ? `
                ${top.length ? `
                    <div id="sec-intr-selbar" data-testid="sec-intr-selbar" class="ui-callout"
                         ${selectedIps.size ? '' : 'hidden'}>
                        <span>${selectedIps.size} selected</span>
                        <div class="ui-row">
                            <button class="ui-btn small danger" data-action="ban-selected" data-testid="sec-intr-ban-sel">${uiIcon('ban', ICON_SIZES.sm)} Ban selected</button>
                            <button class="ui-btn small" data-action="clear-selection" data-testid="sec-intr-clear-sel">Clear</button>
                        </div>
                    </div>
                    <div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-intr-top">
                        <thead><tr><th><input type="checkbox" data-action="select-all" data-testid="sec-intr-selall" ${allSelected ? 'checked' : ''} aria-label="Select all shown"></th>
                            <th>IP</th><th>Attempts</th><th>Targeted ports</th><th>First seen</th><th>Last seen</th><th class="actions"></th></tr></thead>
                        <tbody>${topRows}</tbody>
                    </table></div></div>` : ''}
                ${events.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-intr-events">
                        <thead><tr><th>Time</th><th>Source IP</th><th>Proto</th><th>Target</th><th>From port</th><th>Iface</th></tr></thead>
                        <tbody>${eventRows}</tbody>
                    </table></div></div>` : ''}`
                : emptyState({ icon: 'shield', title: 'No blocked packets in this window', hint: 'Widen the time range or enable UFW logging.' })}`;

        _wireIntrusionActions(content, isCurrent);
        shell.setStatus(`${top.length} source(s) · ${events.length} event(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        if (!hadContent) {
            content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
            wireStateActions(content, { retry: () => _runSection(activeTab) });
        }
        shell.setStatus('Could not read the UFW log', 'error');
        logError('Security: intrusion log unavailable', err?.detail || err?.message);
    }
    _startIntrLive(isCurrent);
}

function _wireIntrusionActions(content, isCurrent) {
    content.onclick = (event) => {
        const control = event.target.closest('[data-action]');
        if (!control) return;
        const action = control.dataset.action;
        if (action === 'live') {
            live = !live;
            if (live) {
                // In-place reload (#85): dataset.loaded is still set, so no skeleton;
                // loadIntrusions restarts the 5 s poller via _startIntrLive.
                loadIntrusions(isCurrent);
            } else {
                _stopIntrLive();
                const btn = content.querySelector('[data-action="live"]');
                if (btn) btn.innerHTML = `${uiIcon('play', ICON_SIZES.sm)} Live (5s)`;
            }
        } else if (action === 'export-csv') {
            _exportIntrusionsCsv();
        } else if (action === 'logging-on') {
            _setLogging(true);
        } else if (action === 'ban') {
            _banIp(control.dataset.ip);
        } else if (action === 'unban') {
            _unbanIp(control.dataset.ip);
        } else if (action === 'ban-selected') {
            _banSelected();
        } else if (action === 'clear-selection') {
            selectedIps.clear();
            content.querySelectorAll('[data-action="select-ip"], [data-action="select-all"]').forEach((box) => { box.checked = false; });
            _updateSelectionBar(content);
        }
    };
    content.onchange = (event) => {
        const control = event.target.closest('[data-action]');
        if (!control) return;
        const action = control.dataset.action;
        if (action === 'hours') {
            intrHours = Number(control.value) || 24;
            selectedIps.clear();
            _stopIntrLive();
            loadIntrusions(isCurrent);
        } else if (action === 'external') {
            extOnly = Boolean(control.checked);
            selectedIps.clear();
            _stopIntrLive();
            loadIntrusions(isCurrent);
        } else if (action === 'select-ip') {
            if (control.checked) selectedIps.add(control.dataset.ip);
            else selectedIps.delete(control.dataset.ip);
            _updateSelectionBar(content);
        } else if (action === 'select-all') {
            content.querySelectorAll('[data-action="select-ip"]').forEach((box) => {
                if (box.disabled) return;
                box.checked = control.checked;
                if (control.checked) selectedIps.add(box.dataset.ip);
                else selectedIps.delete(box.dataset.ip);
            });
            _updateSelectionBar(content);
        }
    };
}

async function _exportIntrusionsCsv() {
    try {
        const url = `/api/security/firewall-log/export?hours=${intrHours}&external=${extOnly ? 'true' : 'false'}`;
        const resp = await fetch(url, { credentials: 'include' });
        if (!resp.ok) throw new Error(`Export failed: ${resp.status}`);
        const blob = await resp.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `intrusions_${intrHours}h.csv`;
        a.click();
        URL.revokeObjectURL(a.href);
        notify({ kind: 'success', message: 'Intrusion CSV exported' });
    } catch (err) {
        logError('Security: export CSV failed', err?.message || String(err));
        notify({ kind: 'error', message: err?.message || 'Export failed' });
    }
}

function _updateSelectionBar(content) {
    const bar = content.querySelector('#sec-intr-selbar');
    if (!bar) return;
    bar.hidden = selectedIps.size === 0;
    const label = bar.querySelector('span');
    if (label) label.textContent = `${selectedIps.size} selected`;
}

function _portTags(ports, max = 5) {
    const shown = (ports || []).slice(0, max);
    const tags = shown.map((port) => `<span class="ui-tag">${escapeHtml(String(port.port))}${port.service ? ` ${escapeHtml(port.service)}` : ''}</span>`);
    if ((ports || []).length > max) tags.push(`<span class="ui-tag">+${ports.length - max}</span>`);
    return tags.join(' ') || '<span class="ui-muted">—</span>';
}

function _hourOptions(selected) {
    return [[1, 'Last hour'], [6, 'Last 6 hours'], [24, 'Last 24 hours'], [72, 'Last 3 days']]
        .map(([value, label]) => `<option value="${value}"${selected === value ? ' selected' : ''}>${label}</option>`).join('');
}

// ════════════════════════════════════════════════════════════════════════════
// Failed logins
// ════════════════════════════════════════════════════════════════════════════

async function loadLogins(isCurrent) {
    const hadContent = shell.view.dataset.loaded === '1';
    if (!hadContent) shell.view.innerHTML = skeletonRows(6);
    shell.setStatus(hadContent ? 'Refreshing…' : 'Loading failed logins…');
    try {
        const [data, bans] = await Promise.all([
            apiRequest(`/api/security/failed-logins?hours=${loginsHours}&limit=${loginsLimit}`),
            apiRequest('/api/security/bans').catch((err) => {
                logError('Security: bans unavailable', err?.detail || err?.message);
                return { bans: [] };
            }),
        ]);
        if (!isCurrent()) return;
        shell.view.dataset.loaded = '1';

        const bannedSet = new Set((bans.bans || []).map((ban) => ban.ip));
        const byIp = data.by_ip || [];
        const events = data.events || [];

        const topRows = byIp.slice(0, 25).map((row) => {
            const banned = bannedSet.has(row.ip);
            const ipAttr = escapeAttr(row.ip);
            const users = Object.entries(row.users || {}).map(([user, count]) => `${escapeHtml(user)} (${count})`).join(', ');
            return `<tr>
                <td class="path">${escapeHtml(row.ip)} ${banned ? '<span class="ui-tag is-ok">banned</span>' : ''}</td>
                <td><span class="ui-tag is-bad">${Number(row.count) || 0}</span></td>
                <td>${users || '—'}</td>
                <td class="ui-muted">${_ts(row.last_ts)}</td>
                <td class="actions">${banned
                    ? `<button class="ui-btn small" data-action="unban" data-ip="${ipAttr}" data-testid="sec-logins-unban-${ipAttr}">${uiIcon('check', ICON_SIZES.sm)} Unban</button>`
                    : `<button class="ui-btn small danger" data-action="ban" data-ip="${ipAttr}" data-testid="sec-logins-ban-${ipAttr}">${uiIcon('ban', ICON_SIZES.sm)} Ban</button>`}</td>
            </tr>`;
        }).join('');

        const eventRows = events.map((event) => `<tr>
            <td class="ui-muted">${_ts(event.ts)}</td>
            <td class="path">${escapeHtml(event.ip || '—')}</td>
            <td>${escapeHtml(event.user || '—')}</td>
            <td>${escapeHtml(event.type || '—')}</td>
        </tr>`).join('');

        shell.view.innerHTML = `
            <div class="ui-toolbar">
                <div class="ui-row">
                    <select class="ui-select" data-action="hours" data-testid="sec-logins-hours" aria-label="Failed logins time range">
                        ${_hourOptions(loginsHours)}
                    </select>
                    <span class="ui-tag">${Number(data.total_events) || 0} events total</span>
                    <button class="ui-btn small" data-action="more" data-testid="sec-logins-more">Load 50 more</button>
                </div>
            </div>
            ${byIp.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-logins-top">
                    <thead><tr><th>IP</th><th>Attempts</th><th>Users targeted</th><th>Last seen</th><th class="actions"></th></tr></thead>
                    <tbody>${topRows}</tbody>
                </table></div></div>` : ''}
            ${events.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-logins-events">
                    <thead><tr><th>Time</th><th>IP</th><th>User</th><th>Type</th></tr></thead>
                    <tbody>${eventRows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'lock', title: 'No failed logins in this window', hint: 'Try a wider time range.' })}`;

        shell.view.onclick = (event) => {
            const control = event.target.closest('[data-action]');
            if (!control) return;
            if (control.dataset.action === 'ban') _banIp(control.dataset.ip);
            else if (control.dataset.action === 'unban') _unbanIp(control.dataset.ip);
            else if (control.dataset.action === 'more') {
                loginsLimit += 50;
                // In-place reload (#87): dataset.loaded is still set, so no skeleton.
                loadLogins(isCurrent);
            }
        };
        shell.view.onchange = (event) => {
            const control = event.target.closest('[data-action="hours"]');
            if (!control) return;
            loginsHours = Number(control.value) || 24;
            // In-place reload (#87): keep rendered rows, one fetch per toggle.
            loadLogins(isCurrent);
        };
        shell.setStatus(`${byIp.length} source(s) · ${events.length} event(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        if (!hadContent) {
            shell.view.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
            wireStateActions(shell.view, { retry: () => _runSection(activeTab) });
        }
        shell.setStatus('Could not read failed logins', 'error');
        logError('Security: failed logins unavailable', err?.detail || err?.message);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Bans
// ════════════════════════════════════════════════════════════════════════════

async function loadBans(isCurrent) {
    shell.view.innerHTML = skeletonRows(5);
    shell.setStatus('Loading bans…');
    try {
        const data = await apiRequest('/api/security/bans');
        if (!isCurrent()) return;
        const bans = data.bans || [];

        const rows = bans.map((ban, index) => `<tr>
            <td>${ban.num ?? index + 1}</td>
            <td class="path">${escapeHtml(ban.ip)}</td>
            <td>${ban.kind === 'auto'
                ? '<span class="ui-tag is-info">auto</span>'
                : '<span class="ui-tag is-warn">manual</span>'}</td>
            <td class="ui-muted">${ban.expires_at ? _ts(ban.expires_at) : 'permanent'}</td>
            <td class="ui-muted">${escapeHtml(ban.reason || '—')}</td>
            <td class="actions"><button class="ui-btn small" data-action="unban" data-ip="${escapeAttr(ban.ip)}"
                data-testid="sec-unban-${escapeAttr(ban.ip)}">${uiIcon('check', ICON_SIZES.sm)} Unban</button></td>
        </tr>`).join('');

        shell.view.innerHTML = `
            <div class="ui-toolbar">
                <div class="ui-row">
                    <input id="sec-ban-ip" class="ui-input mono" data-testid="sec-ban-input" placeholder="e.g. 203.0.113.42 or 203.0.113.0/24">
                    <button class="ui-btn small danger" data-action="ban-input" data-testid="sec-ban-btn">${uiIcon('ban', ICON_SIZES.sm)} Ban IP</button>
                </div>
                <span class="ui-tag">${bans.length} ban(s)</span>
            </div>
            <p class="ui-muted">Manual bans are permanent UFW deny rules tagged <code class="ui-code">ethos-ban</code>; automatic bans are temporary rules tagged <code class="ui-code">ethos-autoban</code> that expire on their own. Both survive restarts and reboots.</p>
            ${data.ufw_enabled === false ? _ufwDisabledCallout('UFW is disabled — bans are stored as rules but only enforced after the firewall is enabled.') : ''}
            ${bans.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="sec-bans-table">
                    <thead><tr><th>#</th><th>IP</th><th>Type</th><th>Expires</th><th>Reason</th><th class="actions"></th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'ban', title: 'No active bans', hint: 'Ban an IP here or from Intrusion Attempts.' })}`;

        shell.view.querySelector('[data-action="ban-input"]')?.addEventListener('click', () => {
            const input = shell.view.querySelector('#sec-ban-ip');
            _banIp(input?.value || '');
        });
        shell.view.querySelector('#sec-ban-ip')?.addEventListener('keydown', (event) => {
            if (event.key === 'Enter') _banIp(event.target.value || '');
        });
        shell.view.querySelectorAll('[data-action="unban"]').forEach((button) => {
            button.addEventListener('click', () => _unbanIp(button.dataset.ip));
        });
        shell.setStatus(`${bans.length} ban(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(shell.view, { retry: () => _runSection(activeTab) });
        shell.setStatus('Could not read bans', 'error');
        logError('Security: bans unavailable', err?.detail || err?.message);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Actions
// ════════════════════════════════════════════════════════════════════════════

async function _banIp(ip) {
    const value = String(ip || '').trim();
    if (!value) {
        notify({ kind: 'error', message: 'Enter an IP address to ban' });
        return;
    }
    const ok = await showConfirm('Ban IP', `Ban ${value} with a permanent UFW drop rule?`, { danger: true });
    if (!ok) return;
    try {
        const result = await apiRequest('/api/security/bans', { method: 'POST', body: { ip: value } });
        notify({ kind: 'success', message: result?.already_banned ? `${value} was already banned` : `${value} banned` });
        selectedIps.delete(value);
        shell.setActive(activeTab);
    } catch (err) {
        logError('Security: ban failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not ban the IP' });
    }
}

async function _unbanIp(ip) {
    if (!ip) return;
    const ok = await showConfirm('Unban IP', `Remove ban rules for ${ip}?`, { danger: true });
    if (!ok) return;
    try {
        await apiRequest(`/api/security/bans/${encodeURIComponent(ip)}`, { method: 'DELETE' });
        notify({ kind: 'success', message: `${ip} unbanned` });
        shell.setActive(activeTab);
    } catch (err) {
        logError('Security: unban failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not unban the IP' });
    }
}

async function _banSelected() {
    const ips = [...selectedIps];
    if (!ips.length) return;
    const preview = `${ips.slice(0, 8).join(', ')}${ips.length > 8 ? ` … (+${ips.length - 8} more)` : ''}`;
    const ok = await showConfirm('Ban IPs', `Ban ${ips.length} IP(s) with permanent UFW drop rules?\n\n${preview}`, { danger: true });
    if (!ok) return;
    try {
        const result = await apiRequest('/api/security/bans/bulk', { method: 'POST', body: { ips } });
        let message = `${result?.banned ?? 0} banned`;
        if (result?.already) message += `, ${result.already} already banned`;
        notify({ kind: 'success', message });
        for (const failure of result?.errors || []) {
            notify({ kind: 'error', message: `Failed to ban ${failure.ip}: ${failure.error}` });
        }
        selectedIps.clear();
        shell.setActive('intrusions');
    } catch (err) {
        logError('Security: bulk ban failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Bulk ban failed' });
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Auto-ban
// ════════════════════════════════════════───────────────────────────

function _stopAutobanLive() {
    if (autobanTimer) { autobanTimer(); autobanTimer = null; }
}

function _startAutobanPoll(isCurrent) {
    _stopAutobanLive();
    autobanTimer = poll(() => loadAutoban(isCurrent || (() => activeTab === 'autoban')), 15000,
        { appId: 'access-control', immediate: false, name: 'autoban' });
}

async function loadAutoban(isCurrent) {
    // Never repaint over a form the admin is editing (the tab polls every 15 s).
    if (shell.view.dataset.loaded === '1' && shell.view.dataset.dirty === '1') {
        _startAutobanPoll(isCurrent);
        return;
    }
    if (shell.view.dataset.loaded !== '1') shell.view.innerHTML = skeletonRows(6);
    shell.setStatus('Loading auto-ban…');
    try {
        const data = await apiRequest('/api/security/autoban');
        if (!isCurrent()) return;
        shell.view.dataset.loaded = '1';
        _renderAutoban(data);
        const cfg = data.config || {};
        shell.setStatus(
            cfg.enabled ? (cfg.dry_run ? 'Auto-ban: dry-run' : 'Auto-ban: active') : 'Auto-ban: disabled',
            cfg.enabled && !cfg.dry_run ? 'ok' : 'warn',
        );
    } catch (err) {
        if (!isCurrent()) return;
        shell.view.innerHTML = errorState({ detail: _errText(err) });
        wireStateActions(shell.view, { retry: () => _runSection(activeTab) });
        shell.setStatus('Could not read auto-ban', 'error');
        logError('Security: auto-ban unavailable', _errText(err));
    }
    _startAutobanPoll(isCurrent);
}

function _renderAutoban(data) {
    const cfg = data.config || {};
    const fl = cfg.failed_logins || {};
    const ub = cfg.ufw_blocks || {};
    const stats = data.stats || {};
    const active = data.active || [];
    const history = data.history || [];
    const dryRun = Boolean(cfg.dry_run);
    const protectedNets = data.protected_networks || [];

    const stateTag = cfg.enabled
        ? (dryRun
            ? '<span class="ui-tag is-warn">enabled · dry-run</span>'
            : '<span class="ui-tag is-ok">enabled</span>')
        : '<span class="ui-tag is-bad">disabled</span>';

    const check = (id, label, checked, hint = '') => `<label class="ui-check">
        <input type="checkbox" id="${id}" ${checked ? 'checked' : ''}> ${escapeHtml(label)}
    </label>${hint ? `<p class="ui-muted">${escapeHtml(hint)}</p>` : ''}`;

    const activeRows = active.map((ban) => `<tr>
        <td class="path">${escapeHtml(ban.ip)}</td>
        <td><span class="ui-tag is-bad">${Number(ban.strikes) || 1}</span></td>
        <td class="ui-muted">${escapeHtml(ban.reason || '—')}</td>
        <td class="ui-muted">${_ts(ban.expires_at)}</td>
        <td class="ui-muted">${_duration(ban.expires_in_seconds)}</td>
        <td class="actions"><button class="ui-btn small" data-action="ab-unban" data-ip="${escapeAttr(ban.ip)}"
            data-testid="sec-ab-unban-${escapeAttr(ban.ip)}">${uiIcon('check', ICON_SIZES.sm)} Unban</button></td>
    </tr>`).join('');

    const historyRows = history.map((entry) => {
        const tone = entry.event === 'banned' ? 'is-bad'
            : entry.event === 'unbanned' ? 'is-ok'
                : entry.event === 'vanished' ? 'is-warn' : '';
        return `<tr>
            <td class="ui-muted">${_ts(entry.ts)}</td>
            <td><span class="ui-tag ${tone}">${escapeHtml(entry.event || '—')}</span></td>
            <td class="path">${escapeHtml(entry.ip || '—')}</td>
            <td class="ui-muted">${entry.minutes ? `${Number(entry.minutes)} min` : '—'}</td>
            <td class="ui-muted">${escapeHtml(entry.reason || '—')}</td>
        </tr>`;
    }).join('');

    const preview = autobanPreview;
    const previewCandidates = preview?.candidates || [];
    const previewRows = previewCandidates.map((item) => `<tr>
        <td class="path">${escapeHtml(item.ip)}</td>
        <td><span class="ui-tag is-bad">${Number(item.count) || 0}</span></td>
        <td>${(item.sources || []).map((source) => `<span class="ui-tag">${escapeHtml(source)}</span>`).join(' ')}</td>
        <td class="ui-muted">${escapeHtml(item.reason || '—')}</td>
        <td class="ui-muted">${_ts(item.last_ts)}</td>
    </tr>`).join('');

    const protectedTags = protectedNets.map((net) =>
        `<span class="ui-tag" title="${escapeAttr(net.label || '')}">${escapeHtml(net.cidr)}</span>`).join(' ');

    const allowlist = Array.isArray(cfg.allowlist) ? cfg.allowlist.join('\n') : '';

    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <div>
                <h2 data-testid="sec-ab-state">${stateTag} <span class="ui-muted">last sweep ${escapeHtml(stats.last_run_at ? _ts(stats.last_run_at) : 'never')}</span></h2>
                <p class="ui-muted">Temporary UFW bans for repeat offenders. Loopback, private LAN, link-local, CGNAT and IPv6 ULA addresses are never blocked.</p>
            </div>
            <div class="ui-row">
                <button class="ui-btn small" data-action="ab-refresh" data-testid="sec-ab-refresh">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                <button class="ui-btn small" data-action="ab-preview" data-testid="sec-ab-preview">${uiIcon('activity', ICON_SIZES.sm)} Preview now</button>
                <button class="ui-btn small danger" data-action="ab-apply" data-testid="sec-ab-apply">${uiIcon('ban', ICON_SIZES.sm)} Apply now</button>
            </div>
        </div>
        ${data.ufw_enabled === false
            ? _ufwDisabledCallout('UFW is disabled — auto-ban can record state, but no rule is enforced until the firewall is enabled.')
            : ''}
        ${cfg.enabled && dryRun
            ? '<div class="ui-callout">Dry-run is on: candidates are shown here and in the log, but UFW is not touched.</div>'
            : ''}
        <div class="ui-grid">
            <section class="ui-panel">
                <div class="ui-toolbar"><h2>Policy</h2>${stateTag}</div>
                <div class="ui-panel-body">
                    <div class="ui-fields">
                        <div class="ui-field full">
                            ${check('ab-enabled', 'Enable automatic blocking', cfg.enabled)}
                            ${check('ab-dry-run', 'Dry-run only (preview, never touch UFW)', dryRun)}
                            ${check('ab-escalate', 'Escalate repeat offenders (1 h → 24 h → 7 d)', cfg.escalate)}
                        </div>
                        <div class="ui-field"><label for="ab-login-threshold">Failed logins before ban</label>
                            <input id="ab-login-threshold" class="ui-input" type="number" min="1" max="1000" value="${Number(fl.threshold) || 5}"></div>
                        <div class="ui-field"><label for="ab-login-window">Login window (minutes)</label>
                            <input id="ab-login-window" class="ui-input" type="number" min="1" max="1440" value="${Number(fl.window_minutes) || 10}"></div>
                        <div class="ui-field"><label for="ab-login-ban">Login ban (minutes)</label>
                            <input id="ab-login-ban" class="ui-input" type="number" min="5" max="43200" value="${Number(fl.ban_minutes) || 60}"></div>
                        <div class="ui-field">${check('ab-login-enabled', 'Use failed logins (sshd + web/PAM)', fl.enabled)}</div>
                        <div class="ui-field"><label for="ab-block-threshold">Blocked packets before ban</label>
                            <input id="ab-block-threshold" class="ui-input" type="number" min="1" max="1000" value="${Number(ub.threshold) || 40}"></div>
                        <div class="ui-field"><label for="ab-block-window">Block window (minutes)</label>
                            <input id="ab-block-window" class="ui-input" type="number" min="1" max="1440" value="${Number(ub.window_minutes) || 10}"></div>
                        <div class="ui-field"><label for="ab-block-ban">Block ban (minutes)</label>
                            <input id="ab-block-ban" class="ui-input" type="number" min="5" max="43200" value="${Number(ub.ban_minutes) || 60}"></div>
                        <div class="ui-field"><label for="ab-block-ports">Minimum distinct ports</label>
                            <input id="ab-block-ports" class="ui-input" type="number" min="1" max="100" value="${Number(ub.min_ports) || 5}"></div>
                        <div class="ui-field">${check('ab-block-enabled', 'Use UFW block floods (scanners)', ub.enabled)}</div>
                        <div class="ui-field"><label for="ab-max-active">Max active auto-bans</label>
                            <input id="ab-max-active" class="ui-input" type="number" min="1" max="2000" value="${Number(cfg.max_active_bans) || 200}"></div>
                        <div class="ui-field"><label for="ab-max-sweep">Max new bans per sweep</label>
                            <input id="ab-max-sweep" class="ui-input" type="number" min="1" max="100" value="${Number(cfg.max_bans_per_sweep) || 10}"></div>
                        <div class="ui-field"><label for="ab-max-day">Max new bans per day</label>
                            <input id="ab-max-day" class="ui-input" type="number" min="1" max="5000" value="${Number(cfg.max_bans_per_day) || 200}"></div>
                    </div>
                    <div class="ui-row ui-panel-body">
                        <button class="ui-btn small primary" data-action="ab-save" data-testid="sec-ab-save">${uiIcon('check', ICON_SIZES.sm)} Save settings</button>
                        <span class="ui-tag">${Number(stats.active_bans ?? active.length) || 0} active</span>
                        <span class="ui-tag">${Number(stats.banned_today) || 0} banned today</span>
                    </div>
                </div>
            </section>
            <section class="ui-panel">
                <div class="ui-toolbar"><h2>Never blocked</h2><span class="ui-tag is-ok">always on</span></div>
                <div class="ui-panel-body">
                    <p class="ui-muted">Detected LAN: <span class="mono">${escapeHtml(data.detected_lan || 'unknown')}</span>. These ranges are refused before any rule is created:</p>
                    <div class="ui-row">${protectedTags}</div>
                    <div class="ui-field full">
                        <label for="ab-allowlist">Allowlist — one IP or CIDR per line</label>
                        <textarea id="ab-allowlist" class="ui-textarea mono" rows="4" data-testid="sec-ab-allowlist" placeholder="e.g. 45.33.32.156&#10;198.51.100.0/24">${escapeHtml(allowlist)}</textarea>
                    </div>
                    <p class="ui-muted">Unbanning an auto-banned address starts a ${Number(data.cooldown_minutes) || 30} min cooldown so it is not re-banned immediately.</p>
                </div>
            </section>
        </div>
        ${preview ? `<section class="ui-panel" data-testid="sec-ab-preview-panel">
            <div class="ui-toolbar"><h2>Preview</h2><span class="ui-tag">${previewCandidates.length} candidate(s)</span></div>
            <div class="ui-panel-body">
                ${previewCandidates.length ? `<div class="ui-table-wrap"><table class="ui-table" data-testid="sec-ab-preview-table">
                        <thead><tr><th>IP</th><th>Events</th><th>Source</th><th>Reason</th><th>Last seen</th></tr></thead>
                        <tbody>${previewRows}</tbody>
                    </table></div>`
                    : emptyState({ icon: 'shield', title: 'Nothing crossed the thresholds', hint: 'No address would be banned with the current policy.' })}
            </div>
        </section>` : ''}
        <section class="ui-panel" data-testid="sec-ab-active-panel">
            <div class="ui-toolbar"><h2>Active auto-bans</h2><span class="ui-tag">${active.length}</span></div>
            ${active.length ? `<div class="ui-table-wrap"><table class="ui-table" data-testid="sec-ab-active">
                    <thead><tr><th>IP</th><th>Strike</th><th>Reason</th><th>Expires</th><th>Remaining</th><th class="actions"></th></tr></thead>
                    <tbody>${activeRows}</tbody>
                </table></div>`
                : `<div class="ui-panel-body">${emptyState({ icon: 'ban', title: 'No active auto-bans', hint: 'Temporary bans appear here and expire on their own.' })}</div>`}
        </section>
        <section class="ui-panel" data-testid="sec-ab-history-panel">
            <div class="ui-toolbar"><h2>Recent activity</h2><span class="ui-tag">last ${history.length}</span></div>
            ${history.length ? `<div class="ui-table-wrap"><table class="ui-table" data-testid="sec-ab-history">
                    <thead><tr><th>Time</th><th>Event</th><th>IP</th><th>Duration</th><th>Reason</th></tr></thead>
                    <tbody>${historyRows}</tbody>
                </table></div>`
                : `<div class="ui-panel-body">${emptyState({ icon: 'activity', title: 'No auto-ban activity yet', hint: 'Run a preview or enable the engine.' })}</div>`}
        </section>`;

    _wireAutoban();
}

function _wireAutoban() {
    shell.view.oninput = () => { shell.view.dataset.dirty = '1'; };
    shell.view.querySelector('[data-action="ab-refresh"]')?.addEventListener('click', () => shell.setActive('autoban'));
    shell.view.querySelector('[data-action="ab-save"]')?.addEventListener('click', () => _saveAutoban());
    shell.view.querySelector('[data-action="ab-preview"]')?.addEventListener('click', () => _previewAutoban());
    shell.view.querySelector('[data-action="ab-apply"]')?.addEventListener('click', () => _applyAutoban());
    shell.view.querySelectorAll('[data-action="ab-unban"]').forEach((button) => {
        button.addEventListener('click', () => _unbanIp(button.dataset.ip));
    });
}

function _autobanFormValues() {
    const value = (selector, fallback = '') => shell.view.querySelector(selector)?.value ?? fallback;
    const num = (selector, fallback) => {
        const parsed = Number(value(selector));
        return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
    };
    const checked = (selector) => Boolean(shell.view.querySelector(selector)?.checked);
    return {
        enabled: checked('#ab-enabled'),
        dry_run: checked('#ab-dry-run'),
        escalate: checked('#ab-escalate'),
        failed_logins: {
            enabled: checked('#ab-login-enabled'),
            threshold: num('#ab-login-threshold', 5),
            window_minutes: num('#ab-login-window', 10),
            ban_minutes: num('#ab-login-ban', 60),
        },
        ufw_blocks: {
            enabled: checked('#ab-block-enabled'),
            threshold: num('#ab-block-threshold', 40),
            window_minutes: num('#ab-block-window', 10),
            ban_minutes: num('#ab-block-ban', 60),
            min_ports: num('#ab-block-ports', 5),
        },
        allowlist: String(value('#ab-allowlist')).split(/[\s,]+/).map((part) => part.trim()).filter(Boolean),
        max_active_bans: num('#ab-max-active', 200),
        max_bans_per_sweep: num('#ab-max-sweep', 10),
        max_bans_per_day: num('#ab-max-day', 200),
    };
}

async function _saveAutoban() {
    const body = _autobanFormValues();
    if (body.enabled && !body.dry_run) {
        const ok = await showConfirm('Enable auto-ban',
            'Repeat offenders will be blocked with temporary UFW rules. Loopback and local networks are never blocked. Continue?',
            { danger: true });
        if (!ok) return;
    }
    try {
        await apiRequest('/api/security/autoban', { method: 'PUT', body });
        autobanPreview = null;
        notify({ kind: 'success', message: 'Auto-ban settings saved' });
        shell.setActive('autoban');
    } catch (err) {
        logError('Security: saving auto-ban failed', _errText(err));
        notify({ kind: 'error', message: _errText(err) });
    }
}

async function _previewAutoban() {
    try {
        autobanPreview = await apiRequest('/api/security/autoban/run', {
            method: 'POST', body: { apply: false },
        });
        const count = (autobanPreview?.candidates || []).length;
        notify({ kind: count ? 'info' : 'success', message: count
            ? `${count} IP(s) would be banned`
            : 'Nothing would be banned right now' });
        shell.setActive('autoban');
    } catch (err) {
        logError('Security: auto-ban preview failed', _errText(err));
        notify({ kind: 'error', message: _errText(err) });
    }
}

async function _applyAutoban() {
    const ok = await showConfirm('Apply auto-ban now',
        'Block every current candidate with a temporary UFW rule? Preview first if you are unsure.',
        { danger: true });
    if (!ok) return;
    try {
        const result = await apiRequest('/api/security/autoban/run', {
            method: 'POST', body: { apply: true },
        });
        autobanPreview = null;
        const banned = (result?.banned || []).length;
        notify({ kind: banned ? 'success' : 'info', message: banned
            ? `${banned} IP(s) banned`
            : 'No IP matched the current policy' });
        for (const failure of result?.errors || []) {
            notify({ kind: 'error', message: `Could not ban ${failure.ip}: ${failure.error}` });
        }
        shell.setActive('autoban');
    } catch (err) {
        logError('Security: applying auto-ban failed', _errText(err));
        notify({ kind: 'error', message: _errText(err) });
    }
}

function _duration(seconds) {
    const total = Number(seconds);
    if (!Number.isFinite(total) || total <= 0) return '—';
    if (total < 90) return `${Math.round(total)} s`;
    if (total < 5400) return `${Math.round(total / 60)} min`;
    if (total < 172800) return `${Math.round(total / 3600)} h`;
    return `${Math.round(total / 86400)} d`;
}

function _errText(err) {
    const detail = err?.detail;
    if (Array.isArray(detail)) {
        return detail.map((item) => item?.msg || String(item)).join('; ');
    }
    return detail || err?.message || 'Unknown error';
}

// ════════════════════════════════════════════════════════════════════════
// Shared helpers
// ════════════════════════════════════════════════════════════════════════


// Key/value list with raw (pre-escaped) values — the Account session panel
// passes badge markup; the firewall _kv above escapes plain strings instead.
function _secKv(rows) {
    return `<dl class="ui-kv">${rows.map(([key, value, mono]) => `<div>
            <dt class="ui-kv-key">${escapeHtml(key)}</dt>
            <dd class="ui-kv-value${mono ? ' mono' : ''}">${value}</dd>
        </div>`).join('')}</dl>`;
}

// Session info from the stored JWT (Settings keeps its own copy for the users
// section; #628 moved the Account panel here).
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
        logError('Security: could not decode the session token', err?.message || String(err));
        return fallback;
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Account — session, API keys, 2FA, active sessions (#628, moved from Settings)
// ════════════════════════════════════════════════════════════════════════════

async function loadAccount(isCurrent) {
    const session = _tokenInfo();
    shell.view.innerHTML = `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel" data-testid="sec-session-kv">
                <h2>${uiIcon('lock', ICON_SIZES.md)} Session</h2>
                <div class="ui-panel-body">
                    ${_secKv([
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
                <h2>${uiIcon('key', ICON_SIZES.md)} Passkeys</h2>
                <div class="ui-panel-body" data-testid="webauthn-card">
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
    await _fillWebAuthn(isCurrent);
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
        logError('Security: sessions unavailable', err?.detail || err?.message);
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
                    setToken(null);
                    const overlay = document.getElementById('loginOverlay');
                    if (overlay) overlay.style.display = 'flex';
                    return;
                }
                _runSection('account');
            } catch (err) {
                logError('Security: session revocation failed', err?.detail || err?.message);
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
        logError('Security: TOTP status unavailable', err?.detail || err?.message);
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

async function _fillWebAuthn(isCurrent) {
    const card = shell.view.querySelector('[data-testid="webauthn-card"]');
    if (!card) return;
    let data;
    try {
        data = await apiRequest('/api/auth/webauthn/status');
    } catch (err) {
        logError('Security: WebAuthn status unavailable', err?.detail || err?.message);
        if (isCurrent()) card.innerHTML = `<p class="ui-muted">Could not load Passkeys state — ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>`;
        return;
    }
    if (!isCurrent()) return;
    const enabled = Boolean(data.enabled);
    const count = Number(data.credentials_count || 0);
    card.innerHTML = `
        <p class="ui-muted">Passkeys / WebAuthn provide passwordless sign-in using FIDO2.</p>
        <div class="ui-list-row" data-testid="webauthn-status-row">
            <span class="ui-tag ${enabled ? 'is-ok' : 'is-bad'}">${enabled ? 'Enabled' : 'Disabled'}</span>
            <span class="ui-list-row-main">${enabled ? `${count} credential(s) registered` : 'No passkeys configured'}</span>
            ${enabled
                ? `<button class="ui-btn small danger" data-action="webauthn-revoke-all">${uiIcon('trash', ICON_SIZES.sm)} Manage…</button>`
                : `<button class="ui-btn small" data-action="webauthn-start">${uiIcon('plus', ICON_SIZES.sm)} Register passkey</button>`}
        </div>
        <div data-testid="webauthn-enroll"></div>`;
    card.querySelector('[data-action="webauthn-start"]')?.addEventListener('click', () => _webauthnEnrollFlow(card));
    card.querySelector('[data-action="webauthn-revoke-all"]')?.addEventListener('click', () => _webauthnManageFlow(card));
}

async function _webauthnEnrollFlow(card) {
    const box = card.querySelector('[data-testid="webauthn-enroll"]');
    if (!box) return;
    box.innerHTML = `<p class="ui-muted">Starting passkey registration…</p>`;
    try {
        const params = await apiRequest('/api/auth/webauthn/register/start', { method: 'POST' });
        if (!window.PublicKeyCredential) {
            box.innerHTML = `<p class="ui-callout error">WebAuthn is not supported by this browser.</p>`;
            return;
        }
        const credential = await navigator.credentials.create({
            publicKey: {
                challenge: Uint8Array.from(atob(params.challenge), c => c.charCodeAt(0)),
                rp: params.rp,
                user: { id: Uint8Array.from(atob(params.user.id), c => c.charCodeAt(0)), name: params.user.name, displayName: params.user.displayName },
                pubKeyCredParams: params.pubKeyCredParams,
                timeout: 60000,
                userVerification: 'preferred',
            }
        });
        // Send attestation to backend (simplified)
        const resp = await apiRequest('/api/auth/webauthn/register/finish', {
            method: 'POST',
            body: {
                credential_id: btoa(String.fromCharCode(...new Uint8Array(credential.rawId))),
                public_key: '', // placeholder
                attestation_object: btoa(String.fromCharCode(...new Uint8Array(credential.response.attestationObject))),
                client_data_json: btoa(JSON.stringify(credential.response.clientDataJSON)),
            }
        });
        notify({ kind: 'success', title: 'Passkey', message: 'Registered successfully' });
        await _fillWebAuthn(() => true);
    } catch (err) {
        logError('Security: WebAuthn registration failed', err?.message || String(err));
        box.innerHTML = `<p class="ui-callout error">Registration failed: ${escapeHtml(err?.message || 'Unknown error')}</p>`;
    }
}

async function _webauthnManageFlow(card) {
    const box = card.querySelector('[data-testid="webauthn-enroll"]');
    if (!box) return;
    box.innerHTML = `<p class="ui-muted">Loading credentials…</p>`;
    try {
        const data = await apiRequest('/api/auth/webauthn/credentials');
        const creds = data.credentials || [];
        if (creds.length === 0) {
            box.innerHTML = `<p class="ui-muted">No passkeys registered.</p>`;
            return;
        }
        const rows = creds.map(c => `<div class="ui-list-row">
            <span class="ui-list-row-main mono">${escapeHtml(c.name || c.id)}</span>
            <button class="ui-btn small danger" data-cred-id="${escapeAttr(c.id)}">${uiIcon('trash', ICON_SIZES.sm)} Revoke</button>
        </div>`).join('');
        box.innerHTML = `<div class="ui-list">${rows}</div>`;
        box.querySelectorAll('[data-cred-id]').forEach(btn => {
            btn.addEventListener('click', async () => {
                const id = btn.getAttribute('data-cred-id');
                if (!confirm('Revoke this passkey?')) return;
                await apiRequest(`/api/auth/webauthn/credentials/${encodeURIComponent(id)}`, { method: 'DELETE' });
                notify({ kind: 'success', message: 'Passkey revoked' });
                await _fillWebAuthn(() => true);
            });
        });
    } catch (err) {
        logError('Security: WebAuthn manage failed', err?.message || String(err));
        box.innerHTML = `<p class="ui-callout error">Could not load credentials: ${escapeHtml(err?.message || 'Unknown error')}</p>`;
    }
}

async function _totpEnrollFlow(card) {
    const box = card.querySelector('[data-testid="totp-enroll"]');
    if (!box) return;
    let material;
    try {
        material = await apiRequest('/api/auth/totp/enroll', { method: 'POST' });
    } catch (err) {
        logError('Security: TOTP enrollment start failed', err?.detail || err?.message);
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
            logError('Security: TOTP confirmation failed', err?.detail || err?.message);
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
            logError('Security: clipboard copy failed', err?.message || String(err));
            showAlert('Could not copy', 'Select the codes and copy them manually.');
        }
    });
    // Flip the status row in place — a full tab re-render here would destroy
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
                _runSection('account');
            } catch (err) {
                logError('Security: TOTP disable failed', err?.detail || err?.message);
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
        logError('Security: API keys unavailable', err?.detail || err?.message);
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
                        logError('Security: clipboard copy failed', err?.message || String(err));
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
            logError('Security: API key creation failed', err?.detail || err?.message);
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
                _runSection('account');
            } catch (err) {
                logError('Security: API key revocation failed', err?.detail || err?.message);
                showAlert('Revoke failed', err?.detail || err?.message || 'Unknown error');
            }
        });
    });
}

// Duration/date formatters for the login-guard block rows (Settings keeps its
// own copies for the remaining sections; #629 moved Sign-in here).
function _fmtDuration(seconds) {
    const value = Number(seconds);
    if (seconds == null || Number.isNaN(value)) return '—';
    if (value >= 60) return `${Math.floor(value / 60)}m ${Math.round(value % 60)}s`;
    return `${value.toFixed(1)}s`;
}

function _fmtDate(value) {
    if (!value) return '—';
    const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return `${date.toLocaleDateString()} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

// Login guard (ticket 453; moved from Settings → Sign-in, #629): persistent
// brute-force guard — config, IP allowlist and blocked addresses with manual unlock.
async function loadLoginGuard(isCurrent) {
    let data;
    try {
        data = await apiRequest('/api/security/login-guard');
    } catch (err) {
        logError('Security: login guard unavailable', err?.detail || err?.message);
        shell.view.innerHTML = errorState({ detail: err?.detail || err?.message });
        wireStateActions(shell.view, { retry: () => _runSection('login-guard') });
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
                    <label class="ui-check full"><input type="checkbox" id="sgEnabled" data-testid="sg-enabled"${cfg.enabled ? ' checked' : ''}> Enable brute-force protection</label>
                    <div class="ui-field"><span class="ui-label">Max failed attempts</span><input class="ui-input" id="sgMaxAttempts" data-testid="sg-max-attempts" type="number" min="3" max="50" value="${Number(cfg.max_attempts) || 10}"></div>
                    <div class="ui-field"><span class="ui-label">Window (seconds)</span><input class="ui-input" id="sgWindow" data-testid="sg-window" type="number" min="60" max="86400" value="${Number(cfg.window_seconds) || 900}"></div>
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
            notify({ kind: 'success', message: 'Login guard settings saved' });
            _runSection('login-guard');
        } catch (err) {
            logError('Security: Login guard save failed', err?.detail || err?.message);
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
                _runSection('login-guard');
            } catch (err) {
                btn.disabled = false;
                logError('Security: unblock failed', err?.detail || err?.message);
                notify({ kind: 'error', title: 'Unblock failed', message: err?.detail || err?.message || 'Unknown error' });
            }
        });
    });

    shell.setStatus(blocks.length ? `${blocks.length} address(es) blocked` : 'Login guard loaded', blocks.length ? 'error' : 'ok');
}

const LOADERS = {
    overview: loadOverview,
    ufw: loadUfw,
    autoban: loadAutoban,
    intrusions: loadIntrusions,
    logins: loadLogins,
    bans: loadBans,
    account: loadAccount,
    'login-guard': loadLoginGuard,
};

function _kv(rows) {
    return `<dl class="ui-kv">${rows.map(([key, value]) => `<div>
        <dt class="ui-kv-key">${escapeHtml(key)}</dt><dd class="ui-kv-value">${escapeHtml(value)}</dd>
    </div>`).join('')}</dl>`;
}

function _ts(value) {
    if (value === null || value === undefined || value === '') return '—';
    let date;
    if (typeof value === 'string' && !/^\d+(\.\d+)?$/.test(value)) {
        date = new Date(value.replace(/(\.\d{3})\d+/, '$1'));
    } else {
        let number = Number(value);
        if (!Number.isFinite(number)) return escapeHtml(String(value));
        if (number < 1e12) number *= 1000;
        date = new Date(number);
    }
    return Number.isNaN(date.getTime()) ? escapeHtml(String(value)) : escapeHtml(date.toLocaleString());
}
