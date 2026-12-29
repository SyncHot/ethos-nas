// EthOS NAS — Fleet Dashboard
// Shows discovered + manually registered EthOS nodes, version drift and alerts.
import { apiJsonFetch, apiRequest } from '../core/api.js';
import { mountShell } from '../core/ui-shell.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { escapeHtml, escapeAttr } from '../core/utils.js';
import { notify } from '../core/notification-center.js';

let shell = null;

function _fmtTime(ts) {
    if (!ts) return '—';
    const d = new Date(ts * 1000);
    return d.toLocaleString();
}

function _statusTag(status) {
    const cls = status === 'up' ? 'is-ok' : status === 'down' ? 'is-warn' : 'is-info';
    return `<span class="ui-tag ${cls}">${escapeHtml(status)}</span>`;
}

export async function renderFleetPage(body) {
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'fleet',
        title: 'Fleet Dashboard',
        subtitle: 'Monitorowanie N węzłów EthOS z jednego miejsca',
        icon: 'network',
        sections: [{ id: 'fleet', label: 'Nodes' }],
        rail: false,
    });
    shell.view.id = 'fleetRoot';
    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="fleet-summary">
            <div class="ui-toolbar">
                <h2>${uiIcon('activity', ICON_SIZES.md)} Fleet summary</h2>
                <button class="ui-btn small" data-action="fleet-refresh">Refresh</button>
            </div>
            <div class="ui-panel-body" id="fleetSummary">Loading…</div>
        </section>
        <section class="ui-panel" data-testid="fleet-nodes">
            <div class="ui-toolbar">
                <h2>${uiIcon('server', ICON_SIZES.md)} Nodes</h2>
                <span class="ui-muted" id="fleetMeta"></span>
            </div>
            <div class="ui-panel-body" id="fleetNodes">Loading…</div>
        </section>
        <section class="ui-panel" data-testid="fleet-drift">
            <div class="ui-toolbar">
                <h2>${uiIcon('git-branch', ICON_SIZES.md)} Version drift</h2>
            </div>
            <div class="ui-panel-body" id="fleetDrift">Loading…</div>
        </section>
    `;

    await _load();

    shell.view.querySelector('[data-action="fleet-refresh"]')?.addEventListener('click', async () => {
        await _load(true);
    });
}

async function _load(force = false) {
    try {
        const data = force
            ? await apiJsonFetch('/api/fleet/nodes/refresh')
            : await apiJsonFetch('/api/fleet/nodes');
        _render(data);
    } catch (err) {
        document.getElementById('fleetSummary').innerHTML = `<p class="ui-muted error">Failed to load fleet: ${escapeHtml(err?.message || String(err))}</p>`;
    }
}

function _render(data) {
    const summaryEl = document.getElementById('fleetSummary');
    const nodesEl = document.getElementById('fleetNodes');
    const driftEl = document.getElementById('fleetDrift');
    const metaEl = document.getElementById('fleetMeta');

    const nodes = Array.isArray(data?.nodes) ? data.nodes : [];
    const drift = data?.drift || {};
    const scanned = data?.scanned_at;

    if (metaEl) {
        metaEl.textContent = scanned ? `Last scan ${_fmtTime(scanned)}` : '';
    }

    summaryEl.innerHTML = `
        <dl class="ui-kv">
            <div><dt class="ui-kv-key">Total nodes</dt><dd class="ui-kv-value">${drift.count ?? nodes.length}</dd></div>
            <div><dt class="ui-kv-key">Up</dt><dd class="ui-kv-value">${drift.up ?? 0}</dd></div>
            <div><dt class="ui-kv-key">Down</dt><dd class="ui-kv-value">${drift.down ?? 0}</dd></div>
            <div><dt class="ui-kv-key">Unique versions</dt><dd class="ui-kv-value">${drift.unique_versions ?? 0}</dd></div>
        </dl>
    `;

    if (!nodes.length) {
        nodesEl.innerHTML = `<p class="ui-muted">No fleet nodes discovered yet. mDNS discovery works link-local only.</p>`;
    } else {
        const rows = nodes.map(n => {
            const host = escapeHtml(n.hostname || '—');
            const addr = escapeHtml(n.address || '—');
            const ver = escapeHtml(n.version || '—');
            const last = _fmtTime(n.last_seen);
            const status = _statusTag(n.status || 'down');
            const manual = n.manual ? `<span class="ui-tag is-info">manual</span>` : '';
            const selfTag = n.self ? `<span class="ui-tag is-ok">this</span>` : '';
            return `<div class="ui-row" style="gap:8px;flex-wrap:wrap;padding:6px 0;border-bottom:1px solid var(--border)">
                <span style="flex:1;min-width:200px">${host} <span class="mono">${addr}</span> ${selfTag} ${manual}</span>
                <span class="ui-muted">v${ver}</span>
                <span class="ui-muted">${status} · seen ${last}</span>
            </div>`;
        }).join('');
        nodesEl.innerHTML = rows;
    }

    // Drift report
    const versions = drift.versions || {};
    if (!Object.keys(versions).length) {
        driftEl.innerHTML = `<p class="ui-muted">No version data available.</p>`;
    } else {
        const items = Object.entries(versions).map(([v, hosts]) => {
            const vEsc = escapeHtml(v || 'unknown');
            const hEsc = hosts.map(h => escapeHtml(h)).join(', ');
            return `<div><strong>v${vEsc}</strong> — ${hEsc}</div>`;
        }).join('');
        driftEl.innerHTML = `<div class="ui-list">${items}</div>`;
    }
}