// EthOS NAS — Network (interfaces, connection, uplink choice and throughput).
// Firewall state and management live in the Firewall & Access Control app.
import { escapeAttr, escapeHtml, formatBytes, formatSpeed } from '../core/utils.js';
import { apiRequest, isAdmin } from '../core/api.js';
import { poll } from '../core/poller.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { showConfirm, showFormModal } from '../core/modal.js';
import { notify } from '../core/notification-center.js';
import { logError } from '../core/logger.js';
import { mountShell, applyBarWidths } from '../core/ui-shell.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';

let shell = null;
let _navToken = 0;
let _activeSection = 'overview';
let _thruStop = null;
let _ifaceStop = null;
let _connStop = null;
let _lastIfaces = null;
let _thruMinutes = 30;
let _topTalkersMinutes = 60;
let _conn = null;
let _wifiData = null;
let _wifiError = '';
let _wifiLoading = false;
let _wifiScanToken = 0;
let _uplinkError = '';
let _mutationBusy = false;
let _busySsid = '';
let _peersData = null;
let _showVirtual = false;

const SECTIONS = [
    { id: 'overview', label: 'Overview', title: 'Network Overview', subtitle: 'Throughput, connection and EthOS servers.', testId: 'sec-tab-overview' },
    { id: 'interfaces', label: 'Interfaces', title: 'Network Interfaces', subtitle: 'Table, connection mode and rates.', testId: 'sec-tab-interfaces' },
    { id: 'wifi', label: 'Wi-Fi', title: 'Wi-Fi Networks', subtitle: 'Scan and connect.', testId: 'sec-tab-wifi' },
    { id: 'advanced', label: 'Advanced', title: 'Advanced Network', subtitle: 'Bonds, VLANs, routes and QoS.', testId: 'sec-tab-advanced' },
    { id: 'remote-power', label: 'Remote & Power', title: 'Remote & Power', subtitle: 'DDNS and Wake-on-LAN.', testId: 'sec-tab-remote-power' },
];

function _alive() {
    return Boolean(shell && shell.root.isConnected);
}

function _setHtml(element, html) {
    // pi-lens-ignore: no-inner-html-js, no-inner-html -- templates escape every interpolated value (frontend contract)
    element.innerHTML = html;
}

export async function renderNetworkPage(body) {
    if (_thruStop) { _thruStop(); _thruStop = null; }
    if (_ifaceStop) { _ifaceStop(); _ifaceStop = null; }
    if (_connStop) { _connStop(); _connStop = null; }
    _lastIfaces = null;
    _conn = null;
    _wifiData = null;
    _wifiError = '';
    _wifiLoading = false;
    _wifiScanToken += 1;
    _uplinkError = '';
    _mutationBusy = false;
    _busySsid = '';
    _peersData = null;
    _navToken++;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'network',
        title: 'Network',
        subtitle: 'Interfaces, LAN/Wi-Fi connection and throughput.',
        icon: 'network',
        sections: SECTIONS,
    });
    shell.onSection(_runSection);
    shell.setActive('overview');
}

function _runSection(id) {
    _activeSection = id;
    const token = ++_navToken;
    const isCurrent = () => token === _navToken && shell && shell.root.isConnected && _activeSection === id;
    // stop pollers from previous section
    if (_thruStop) { _thruStop(); _thruStop = null; }
    if (_ifaceStop) { _ifaceStop(); _ifaceStop = null; }
    if (_connStop) { _connStop(); _connStop = null; }
    // clear view
    if (shell?.view) {
        shell.view.innerHTML = '';
        delete shell.view.dataset.loaded;
    }
    switch (id) {
        case 'overview':
            loadOverview(isCurrent);
            break;
        case 'interfaces':
            loadInterfacesSection(isCurrent);
            break;
        case 'wifi':
            loadWifiSection(isCurrent);
            break;
        case 'advanced':
            loadAdvancedSection(isCurrent);
            break;
        case 'remote-power':
            loadRemotePowerSection(isCurrent);
            break;
        default:
            shell.setStatus('Unknown section');
    }
}

// ── Overview ───────────────────────────────────────────────────────────────

async function loadOverview(isCurrent) {
    shell.setStatus('Loading overview…');
    const view = shell.view;
    _setHtml(view, skeletonRows(4));
    try {
        const [status] = await Promise.all([
            apiRequest('/api/network/status').catch((err) => {
                logError('Network: status unavailable', err?.detail || err?.message);
                return {};
            }),
        ]);
        if (!isCurrent()) return;
        _setHtml(view, `
            ${_throughputCard()}
            ${_topTalkersCard()}
            ${_connectionCard(status)}
            ${_peersCard()}
        `);
        _wireThroughputWindow(view);
        _wireTopTalkersWindow(view);
        _wirePeersActions(view);
        applyBarWidths(view);
        await loadThroughput();
        await loadTopTalkers();
        await loadPeers();
        shell.setStatus(`${_lastIfaces ? 'Interfaces loaded' : 'Overview loaded'}`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        _setHtml(view, errorState({ detail: err?.detail || err?.message || 'Unknown error' }));
        shell.setStatus('Could not load overview', 'error');
        logError('Network: overview unavailable', err?.detail || err?.message);
    }
}

// ── Interfaces ──────────────────────────────────────────────────────────────

async function loadInterfacesSection(isCurrent) {
    if (_ifaceStop) { _ifaceStop(); _ifaceStop = null; }
    const view = shell.view;
    _setHtml(view, skeletonRows(6));
    shell.setStatus('Loading interfaces…');
    try {
        const [data] = await Promise.all([
            apiRequest('/api/network/interfaces'),
            apiRequest('/api/network/status').catch((err) => {
                logError('Network: status unavailable', err?.detail || err?.message);
                return {};
            }),
        ]);
        if (!isCurrent()) return;
        const allInterfaces = Array.isArray(data) ? data : (data.interfaces || []);
        const visibleInterfaces = _showVirtual ? allInterfaces : allInterfaces.filter(i => !i.virtual);
        const interfaces = visibleInterfaces;
        const rows = interfaces.map((iface) => {
            const up = iface.status === 'up';
            const rx = iface.bytes_recv_human || (iface.rx_bytes != null ? formatBytes(iface.rx_bytes) : '—');
            const tx = iface.bytes_sent_human || (iface.tx_bytes != null ? formatBytes(iface.tx_bytes) : '—');
            const ip = iface.ipv4 || iface.ip || '';
            const errors = (Number(iface.errors_in) || 0) + (Number(iface.errors_out) || 0)
                + (Number(iface.drops_in) || 0) + (Number(iface.drops_out) || 0);
            return `<tr data-testid="net-iface-row-${escapeAttr(iface.name || 'if')}">
                <td>${escapeHtml(iface.name || '—')}</td>
                <td class="path">${escapeHtml(ip || '—')}${ip ? `<button class="ui-btn small" data-copy="${escapeAttr(ip)}" title="Copy IP address" aria-label="Copy IP address" data-testid="net-copy-ip-${escapeAttr(iface.name || 'if')}">⧉</button>` : ''}</td>
                <td class="path">${escapeHtml(iface.mac || '—')}${iface.mac ? `<button class="ui-btn small" data-copy="${escapeAttr(iface.mac)}" title="Copy MAC address" aria-label="Copy MAC address" data-testid="net-copy-mac-${escapeAttr(iface.name || 'if')}">⧉</button>` : ''}</td>
                <td><span class="ui-tag ${up ? 'is-ok' : 'is-warn'}">${up ? 'Up' : 'Down'}</span></td>
                <td>${iface.speed_mbps ? `${escapeHtml(String(iface.speed_mbps))} Mb/s` : '—'}</td>
                <td class="num">${escapeHtml(rx)}<div class="ui-muted" data-rx-rate="${escapeAttr(iface.name || '')}">—</div></td>
                <td class="num">${escapeHtml(tx)}<div class="ui-muted" data-tx-rate="${escapeAttr(iface.name || '')}">—</div></td>
                <td class="num">${errors ? `<span class="ui-tag is-warn">${errors}</span>` : '—'}</td>
            </tr>`;
        }).join('');
        _setHtml(view, `
            ${_uplinkCard()}
            <div class="ui-toolbar">
                <h2>Interfaces</h2>
                <div class="ui-row">
                    <span class="ui-tag">${visibleInterfaces.length} of ${allInterfaces.length} interface${allInterfaces.length === 1 ? '' : 's'}</span>
                    ${!_showVirtual && allInterfaces.filter(i => i.virtual).length > 0 ? `<button class="ui-btn small" data-toggle-virtual data-testid="net-toggle-virtual">Show virtual interfaces (${allInterfaces.filter(i => i.virtual).length})</button>` : ''}
                    <button class="ui-btn small" data-refresh-ifaces data-testid="net-refresh-ifaces">Refresh</button>
                </div>
            </div>
            ${visibleInterfaces.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="net-interfaces-table">
                    <thead><tr><th>Interface</th><th>IP</th><th>MAC</th><th>Status</th><th>Speed</th><th class="num">RX</th><th class="num">TX</th><th class="num">Errors</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'network', title: 'No network interfaces found', hint: 'Check the host network configuration.' })}
        `);
        _wireInterfaceActions(view);
        _wireConnectivityActions(view);
        applyBarWidths(view);
        _lastIfaces = { t: Date.now(), map: _ifaceCounters(allInterfaces) };
        _startIfaceRates();
        _startConnectivityPolling();
        loadConnectivity();
        shell.setStatus(`${visibleInterfaces.length} interface(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        _setHtml(view, errorState({ detail: err?.detail || err?.message || 'Unknown error' }));
        wireStateActions(view, { retry: () => loadInterfacesSection(isCurrent) });
        shell.setStatus('Could not read interfaces', 'error');
        logError('Network: interfaces unavailable', err?.detail || err?.message);
    }
}

async function loadWifiSection(_isCurrent) {
    shell.setStatus('Loading Wi-Fi…');
    const view = shell.view;
    _setHtml(view, skeletonRows(4));
    // render wifi card
    _setHtml(view, _wifiCard());
    _wireConnectivityActions(view);
    if (isAdmin()) {
        loadWifiNetworks({ initial: true });
    }
    shell.setStatus('Wi-Fi loaded', 'ok');
}

async function loadAdvancedSection(_isCurrent) {
    shell.setStatus('Loading advanced…');
    const view = shell.view;
    _setHtml(view, skeletonRows(4));
    _setHtml(view, `
        ${_bondsCard()}
        ${_vlansCard()}
        ${_routesCard()}
        ${_qosCard()}
    `);
    document.getElementById('netBondsAdd')?.addEventListener('click', () => _openBondEditor());
    document.getElementById('netVlansAdd')?.addEventListener('click', () => _openVlanEditor());
    document.getElementById('netRoutesAdd')?.addEventListener('click', () => _openRouteEditor());
    applyBarWidths(view);
    loadBonds();
    loadVlans();
    loadRoutes();
    loadQos();
    shell.setStatus('Advanced loaded', 'ok');
}

async function loadRemotePowerSection(_isCurrent) {
    shell.setStatus('Loading remote & power…');
    const view = shell.view;
    _setHtml(view, skeletonRows(4));
    let html = '';
    if (isAdmin()) {
        html += _ddnsCard();
    }
    html += _wolCard();
    _setHtml(view, html);
    if (isAdmin()) {
        loadDdns();
    }
    loadWakeOnLan();
    shell.setStatus('Remote & Power loaded', 'ok');
}

async function loadInterfaces() {
    const isCurrent = _alive;
    if (_ifaceStop) { _ifaceStop(); _ifaceStop = null; }
    const content = shell.view;
    _setHtml(content, skeletonRows(6));
    shell.setStatus('Loading interfaces…');

    try {
        const [data, netStatus] = await Promise.all([
            apiRequest('/api/network/interfaces'),
            apiRequest('/api/network/status').catch((err) => {
                logError('Network: status unavailable', err?.detail || err?.message);
                return {};
            }),
        ]);
        if (!isCurrent()) return;

        const allInterfaces = Array.isArray(data) ? data : (data.interfaces || []);
        const visibleInterfaces = _showVirtual ? allInterfaces : allInterfaces.filter(i => !i.virtual);
        const interfaces = visibleInterfaces;
        const rows = interfaces.map((iface) => {
            const up = iface.status === 'up';
            const rx = iface.bytes_recv_human || (iface.rx_bytes != null ? formatBytes(iface.rx_bytes) : '—');
            const tx = iface.bytes_sent_human || (iface.tx_bytes != null ? formatBytes(iface.tx_bytes) : '—');
            const ip = iface.ipv4 || iface.ip || '';
            const errors = (Number(iface.errors_in) || 0) + (Number(iface.errors_out) || 0)
                + (Number(iface.drops_in) || 0) + (Number(iface.drops_out) || 0);
            return `<tr data-testid="net-iface-row-${escapeAttr(iface.name || 'if')}">
                <td>${escapeHtml(iface.name || '—')}</td>
                <td class="path">${escapeHtml(ip || '—')}${ip ? `<button class="ui-btn small" data-copy="${escapeAttr(ip)}" title="Copy IP address" aria-label="Copy IP address" data-testid="net-copy-ip-${escapeAttr(iface.name || 'if')}">⧉</button>` : ''}</td>
                <td class="path">${escapeHtml(iface.mac || '—')}${iface.mac ? `<button class="ui-btn small" data-copy="${escapeAttr(iface.mac)}" title="Copy MAC address" aria-label="Copy MAC address" data-testid="net-copy-mac-${escapeAttr(iface.name || 'if')}">⧉</button>` : ''}</td>
                <td><span class="ui-tag ${up ? 'is-ok' : 'is-warn'}">${up ? 'Up' : 'Down'}</span></td>
                <td>${iface.speed_mbps ? `${escapeHtml(String(iface.speed_mbps))} Mb/s` : '—'}</td>
                <td class="num">${escapeHtml(rx)}<div class="ui-muted" data-rx-rate="${escapeAttr(iface.name || '')}">—</div></td>
                <td class="num">${escapeHtml(tx)}<div class="ui-muted" data-tx-rate="${escapeAttr(iface.name || '')}">—</div></td>
                <td class="num">${errors ? `<span class="ui-tag is-warn">${errors}</span>` : '—'}</td>
            </tr>`;
        }).join('');

        _setHtml(content, `
            ${_throughputCard()}
            ${_topTalkersCard()}
            ${_connectionCard(netStatus)}
            ${_uplinkCard()}
            ${_wifiCard()}
            ${_peersCard()}
            ${_bondsCard()}
            ${_vlansCard()}
            ${_routesCard()}
            ${_qosCard()}
            <div class="ui-toolbar">
                <h2>Interfaces</h2>
                <div class="ui-row">
                    <span class="ui-tag">${visibleInterfaces.length} of ${allInterfaces.length} interface${allInterfaces.length === 1 ? '' : 's'}</span>
                    ${!_showVirtual && allInterfaces.filter(i => i.virtual).length > 0 ? `<button class="ui-btn small" data-toggle-virtual data-testid="net-toggle-virtual">Show virtual interfaces (${allInterfaces.filter(i => i.virtual).length})</button>` : ''}
                    <button class="ui-btn small" data-refresh-ifaces data-testid="net-refresh-ifaces">Refresh</button>
                </div>
            </div>
            ${interfaces.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="net-interfaces-table">
                    <thead><tr><th>Interface</th><th>IP</th><th>MAC</th><th>Status</th><th>Speed</th><th class="num">RX</th><th class="num">TX</th><th class="num">Errors</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'network', title: 'No network interfaces found', hint: 'Check the host network configuration.' })}
            ${isAdmin() ? _ddnsCard() : ''}
            ${_wolCard()}`);

        document.getElementById('netBondsAdd')?.addEventListener('click', () => _openBondEditor());
        document.getElementById('netVlansAdd')?.addEventListener('click', () => _openVlanEditor());
        document.getElementById('netRoutesAdd')?.addEventListener('click', () => _openRouteEditor());
        _wireThroughputWindow(content);
        _wireInterfaceActions(content);
        _wireConnectivityActions(content);
        _wirePeersActions(content);
        applyBarWidths(content);
        _lastIfaces = { t: Date.now(), map: _ifaceCounters(allInterfaces) };
        _startIfaceRates();
        _startConnectivityPolling();
        loadConnectivity();
        if (isAdmin()) {
            if (_wifiData) renderWifi();
            else loadWifiNetworks({ initial: true });
        }
        loadPeers();
        if (isAdmin()) loadDdns();
        loadWakeOnLan();
        loadBonds();
        loadVlans();
        loadRoutes();
        loadQos();
        await loadThroughput(isCurrent);
        loadTopTalkers();
        if (!isCurrent()) return;
        shell.setStatus(`${visibleInterfaces.length} interface(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        // #99: the error card replaces the whole view (the toolbar Refresh goes
        // with it), so wire a Retry that re-runs the load — same pattern as
        // Access Control (#84).
        _setHtml(content, errorState({ detail: err?.detail || err?.message || 'Unknown error' }));
        wireStateActions(content, { retry: () => loadInterfaces() });
        shell.setStatus('Could not read interfaces', 'error');
        logError('Network: interfaces unavailable', err?.detail || err?.message);
    }
}

function _connectionCard(status) {
    const gateway = status?.gateway;
    const dns = Array.isArray(status?.dns_servers) ? status.dns_servers : [];
    const rows = [];
    if (gateway) {
        rows.push(`<div><dt class="ui-kv-key">Default gateway</dt><dd class="ui-kv-value mono">${escapeHtml(gateway.ip)}${gateway.interface ? ` <span class="ui-tag">${escapeHtml(gateway.interface)}</span>` : ''}</dd></div>`);
        if (gateway.source_ip) {
            rows.push(`<div><dt class="ui-kv-key">Source IP</dt><dd class="ui-kv-value mono">${escapeHtml(gateway.source_ip)}</dd></div>`);
        }
    } else {
        rows.push('<div><dt class="ui-kv-key">Default gateway</dt><dd class="ui-kv-value">No default route</dd></div>');
    }
    rows.push(`<div><dt class="ui-kv-key">DNS servers</dt><dd class="ui-kv-value mono">${dns.length ? dns.map((d) => escapeHtml(d)).join(' · ') : 'None configured'}</dd></div>`);

    return `<section class="ui-panel" data-testid="net-connection-card">
        <div class="ui-toolbar">
            <h2>Connection</h2>
            ${isAdmin() ? `<button class="ui-btn small" data-open-firewall data-testid="net-firewall-btn">${uiIcon('shield', ICON_SIZES.md)} Firewall</button>` : ''}
        </div>
        <div class="ui-panel-body"><dl class="ui-kv">${rows.join('')}</dl></div>
    </section>`;
}

function _uplinkCard() {
    return `<section class="ui-panel" data-testid="net-uplink-card">
        <div class="ui-toolbar"><h2>Connection mode</h2></div>
        <div class="ui-panel-body" id="netUplinkBody">${skeletonRows(2)}</div>
    </section>`;
}

function _wifiCard() {
    const admin = isAdmin();
    return `<section class="ui-panel" data-testid="net-wifi-card">
        <div class="ui-toolbar">
            <h2>Wi-Fi networks</h2>
            <div class="ui-row">
                <span id="netWifiMeta" class="ui-muted"></span>
                ${admin ? `<button class="ui-btn small" id="netWifiScan" data-wifi-scan data-testid="net-wifi-scan">Scan</button>` : ''}
            </div>
        </div>
        <div class="ui-panel-body" id="netWifiBody">${admin ? skeletonRows(4)
            : '<p class="ui-muted" data-testid="net-wifi-readonly">Only administrators can scan or connect to Wi-Fi networks. Current connection details are shown above.</p>'}</div>
    </section>`;
}

// ── EthOS servers (mDNS peer discovery, #498) ───────────────────────────────

function _peersCard() {
    return `<section class="ui-panel" data-testid="net-peers-card">
        <div class="ui-toolbar">
            <h2>EthOS servers</h2>
            <div class="ui-row">
                <span id="netPeersMeta" class="ui-muted"></span>
                <button class="ui-btn small" data-peers-refresh data-testid="net-peers-refresh">Refresh</button>
            </div>
        </div>
        <div class="ui-panel-body" id="netPeersBody">${skeletonRows(2)}</div>
    </section>`;
}

function _wirePeersActions(content) {
    content.querySelector('[data-peers-refresh]')?.addEventListener('click', () => {
        loadPeers({ refresh: true });
    });
}

async function loadPeers({ refresh = false } = {}) {
    const host = document.getElementById('netPeersBody');
    if (!host) return;
    try {
        const data = await apiRequest(`/api/network/peers${refresh ? '?refresh=1' : ''}`);
        if (!_alive()) return;
        _peersData = data;
        _renderPeers();
    } catch (err) {
        if (!_alive()) return;
        _setHtml(host, `<p class="ui-muted" data-testid="net-peers-error">Peer discovery failed: ${escapeHtml(err?.detail || err?.message || 'unknown error')}</p>`);
        logError('Network: peer discovery failed', err?.detail || err?.message);
    }
}

function _renderPeers() {
    const host = document.getElementById('netPeersBody');
    if (!host) return;
    const meta = document.getElementById('netPeersMeta');
    const data = _peersData;
    if (!data || data.available === false) {
        if (meta) meta.textContent = '';
        _setHtml(host, `<p class="ui-muted" data-testid="net-peers-unavailable">${escapeHtml(data?.reason || 'Peer discovery unavailable on this server.')} mDNS works link-local only — it does not cross VLANs or routers.</p>`);
        return;
    }
    const peers = Array.isArray(data.peers) ? data.peers : [];
    if (meta) {
        const when = data.scanned_at ? new Date(data.scanned_at * 1000) : null;
        meta.textContent = when && !Number.isNaN(when.getTime())
            ? `Scanned ${when.toLocaleTimeString()}` : '';
    }
    if (!peers.length) {
        _setHtml(host, `<p class="ui-muted" data-testid="net-peers-empty">No other EthOS servers found on the local network. mDNS discovery works link-local only — it does not cross VLANs or routers.</p>`);
        return;
    }
    const rows = peers.map((peer) => {
        const name = escapeHtml(peer.hostname || peer.address || 'unknown');
        const selfTag = peer.self ? ' <span class="ui-tag is-ok" data-testid="net-peer-self">This server</span>' : '';
        const version = peer.version ? ` <span class="ui-tag">v${escapeHtml(peer.version)}</span>` : '';
        const link = peer.url
            ? `<a class="mono" href="${escapeAttr(peer.url)}" target="_blank" rel="noopener" data-testid="net-peer-link">${escapeHtml(peer.url)}</a>`
            : `<span class="mono ui-muted">${escapeHtml([peer.address, peer.port].filter(Boolean).join(':') || '—')}</span>`;
        return `<div class="ui-row ui-row-space-between ui-pv-sm" data-testid="net-peer-row">
            <span>${name}${selfTag}${version}</span>
            ${link}
        </div>`;
    }).join('');
    _setHtml(host, rows);
}

function _wireConnectivityActions(content) {
    content.querySelector('[data-wifi-scan]')?.addEventListener('click', () => {
        loadWifiNetworks({ refresh: true });
    });
}

function _startConnectivityPolling() {
    if (_connStop) { _connStop(); _connStop = null; }
    _connStop = poll(() => loadConnectivity({ quiet: true }), 10_000, {
        appId: 'network', immediate: false, name: 'network-connectivity',
    });
}

function _uplinkLabel(conn) {
    if (!conn) return '—';
    if (conn.active_uplink === 'wifi') {
        return conn.wifi?.ssid ? `Wi-Fi · ${conn.wifi.ssid}` : 'Wi-Fi';
    }
    if (conn.active_uplink === 'lan') {
        return conn.wired?.interface ? `LAN · ${conn.wired.interface}` : 'LAN';
    }
    return 'No active uplink';
}

function _renderConnectivity() {
    const host = document.getElementById('netUplinkBody');
    if (!host) return;
    const conn = _conn;
    if (!conn) {
        _setHtml(host, _uplinkError
            ? `<div data-testid="net-uplink-error"><p class="ui-muted error">${escapeHtml(_uplinkError)}</p>
                <button class="ui-btn small" data-uplink-retry data-testid="net-uplink-retry">Retry</button></div>`
            : skeletonRows(2));
        host.querySelector('[data-uplink-retry]')?.addEventListener('click', () => loadConnectivity());
        return;
    }
    if (!conn.available) {
        _setHtml(host, `<div data-testid="net-uplink-unavailable">
            <p class="ui-muted warn">${escapeHtml(conn.reason || 'NetworkManager is not available on this host.')}</p>
            <p class="ui-muted">LAN/Wi-Fi switching requires NetworkManager (nmcli). Hosts using systemd-networkd keep the existing interface and connection views below.</p>
        </div>`);
        return;
    }
    const admin = isAdmin();
    const preferred = conn.preferred === 'wifi' ? 'wifi' : 'lan';
    const active = conn.active_uplink || 'none';
    const lastSsid = conn.last_ssid || conn.wifi?.ssid || '';
    const wired = conn.wired || {};
    const wifi = conn.wifi || {};
    const lanActive = preferred === 'lan' && active === 'lan';
    const wifiActive = preferred === 'wifi' && active === 'wifi';
    const busy = _mutationBusy;
    const lanDisabled = !admin || busy || lanActive || !wired.connected;
    const wifiDisabled = !admin || busy || wifiActive || !lastSsid;
    const wiredStatus = wired.present
        ? (wired.connected
            ? `<span class="ui-tag is-ok">Connected</span> ${escapeHtml(wired.interface || '')}${wired.ipv4 ? ` <span class="mono">${escapeHtml(wired.ipv4)}</span>` : ''}`
            : `<span class="ui-tag is-warn">${wired.present ? 'Disconnected' : 'Not present'}</span>`)
        : '<span class="ui-tag">Not present</span>';
    const wifiStatus = wifi.present
        ? (wifi.connected
            ? `<span class="ui-tag is-ok">Connected</span> ${escapeHtml(wifi.ssid || '—')}${wifi.signal != null ? ` <span class="ui-muted">${escapeHtml(String(wifi.signal))}%</span>` : ''}${wifi.ipv4 ? ` <span class="mono">${escapeHtml(wifi.ipv4)}</span>` : ''}`
            : '<span class="ui-tag is-warn">Disconnected</span>')
        : '<span class="ui-tag">Not present</span>';
    const errorHtml = _uplinkError
        ? `<p class="ui-muted error" data-testid="net-uplink-error">${escapeHtml(_uplinkError)}</p>`
        : '';
    _setHtml(host, `
        <dl class="ui-kv">
            <div><dt class="ui-kv-key">Active uplink</dt><dd class="ui-kv-value" data-testid="net-uplink-active">${escapeHtml(_uplinkLabel(conn))}</dd></div>
            <div><dt class="ui-kv-key">Preferred mode</dt><dd class="ui-kv-value" data-testid="net-uplink-preferred">${preferred === 'wifi' ? `Wi-Fi${lastSsid ? ` · ${escapeHtml(lastSsid)}` : ''}` : 'LAN'}</dd></div>
            <div><dt class="ui-kv-key">Wired LAN</dt><dd class="ui-kv-value">${wiredStatus}</dd></div>
            <div><dt class="ui-kv-key">Wi-Fi</dt><dd class="ui-kv-value">${wifiStatus}</dd></div>
        </dl>
        ${admin ? `<div class="ui-row ui-mt-2xl">
            <button class="ui-btn small${preferred === 'lan' ? ' primary' : ''}" data-uplink-mode="lan" data-testid="net-uplink-lan" ${lanDisabled ? 'disabled' : ''}>Stay on LAN</button>
            <button class="ui-btn small${preferred === 'wifi' ? ' primary' : ''}" data-uplink-mode="wifi" data-testid="net-uplink-wifi" ${wifiDisabled ? 'disabled' : ''}>Use Wi-Fi${lastSsid ? `: ${escapeHtml(lastSsid)}` : ''}</button>
        </div>
        <p class="ui-muted ui-mt-lg" data-testid="net-uplink-fallback-note">LAN remains connected as fallback while Wi-Fi is preferred.</p>`
        : '<p class="ui-muted ui-mt-xl" data-testid="net-uplink-readonly">Only administrators can change the connection mode.</p>'}
        ${errorHtml}`);
    host.querySelectorAll('[data-uplink-mode]').forEach((button) => {
        button.addEventListener('click', () => changeUplink(button.dataset.uplinkMode));
    });
}

async function loadConnectivity({ quiet = false } = {}) {
    if (!_alive()) return;
    if (quiet && _mutationBusy) return;
    try {
        const conn = await apiRequest('/api/network/connectivity');
        if (!_alive()) return;
        const changed = JSON.stringify(_conn) !== JSON.stringify(conn);
        if (changed || !quiet) {
            _conn = conn;
            _uplinkError = '';
            _renderConnectivity();
        }
        if (isAdmin() && !quiet) renderWifi();
    } catch (err) {
        if (!_alive()) return;
        logError('Network: connection mode unavailable', err?.detail || err?.message);
        _uplinkError = err?.detail || err?.message || 'Could not read the connection mode.';
        if (!_conn) {
            _renderConnectivity();
        } else if (!quiet) {
            _renderConnectivity();
        }
    }
}

async function changeUplink(mode) {
    if (!isAdmin() || _mutationBusy) return;
    const ssid = mode === 'wifi' ? (_conn?.last_ssid || _conn?.wifi?.ssid || '') : null;
    if (mode === 'wifi' && !ssid) return;
    _mutationBusy = true;
    _uplinkError = '';
    _renderConnectivity();
    renderWifi();
    try {
        const body = mode === 'wifi' ? { mode: 'wifi', ssid } : { mode: 'lan' };
        const conn = await apiRequest('/api/network/uplink', { method: 'POST', body });
        if (!_alive()) return;
        if (conn) _conn = conn;
        notify({ kind: 'success', message: mode === 'wifi' ? `Using Wi-Fi${ssid ? `: ${ssid}` : ''}` : 'Using LAN' });
        _renderConnectivity();
    } catch (err) {
        if (!_alive()) return;
        _uplinkError = err?.detail || err?.message || 'Could not change the connection mode.';
        logError('Network: uplink change failed', err?.detail || err?.message);
    } finally {
        _mutationBusy = false;
        if (!_alive()) return;
        renderWifi();
        _renderConnectivity();
    }
}

function _wifiUnavailableReason() {
    if (_wifiData?.available === false) return _wifiData.reason || '';
    if (_conn?.available === false) return _conn.reason || '';
    return '';
}

function _renderWifiMeta() {
    const meta = document.getElementById('netWifiMeta');
    if (!meta) return;
    const scannedAt = _wifiData?.scanned_at;
    if (!scannedAt) {
        meta.textContent = '';
        return;
    }
    const date = new Date(typeof scannedAt === 'number' ? scannedAt * 1000 : scannedAt);
    meta.textContent = Number.isNaN(date.getTime())
        ? ''
        : `Updated ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
}

function _updateScanButton(unavailable) {
    const button = document.getElementById('netWifiScan');
    if (!button) return;
    button.disabled = Boolean(unavailable || _wifiLoading || _mutationBusy);
    button.textContent = _wifiLoading ? 'Scanning…' : 'Scan';
}

function _wifiSecurityTag(network) {
    const tone = network.security === 'unsupported' ? 'is-warn'
        : network.security === 'open' ? 'is-info'
            : network.security === 'sae' ? 'is-ok' : '';
    return `<span class="ui-tag ${tone}" data-testid="net-wifi-security-${escapeAttr(network.ssid)}">${escapeHtml(network.security_label || network.security || '—')}</span>`;
}

function _wifiStatusTags(network) {
    const tags = [];
    if (network.connected) tags.push('<span class="ui-tag is-ok">Connected</span>');
    if (network.saved) tags.push('<span class="ui-tag is-info">Saved</span>');
    return tags.length ? tags.join(' ') : '<span class="ui-muted">—</span>';
}

function _wifiActionCell(network, index) {
    if (!isAdmin()) return '—';
    if (network.connected) return '<span class="ui-muted">Connected</span>';
    if (network.security === 'unsupported') {
        return `<button class="ui-btn small" disabled data-testid="net-wifi-unsupported-${escapeAttr(network.ssid)}">Unsupported</button>`;
    }
    if (_mutationBusy && _busySsid === network.ssid) {
        return '<button class="ui-btn small" disabled>Connecting…</button>';
    }
    return `<button class="ui-btn small" data-wifi-connect="${index}" data-testid="net-wifi-connect-${escapeAttr(network.ssid)}"${_mutationBusy ? ' disabled' : ''}>Connect</button>`;
}

function renderWifi() {
    const host = document.getElementById('netWifiBody');
    if (!host || !isAdmin()) return;
    const reason = _wifiUnavailableReason();
    const unavailable = Boolean(reason !== '' || _wifiData?.available === false || _conn?.available === false);
    _updateScanButton(unavailable);
    _renderWifiMeta();
    if (unavailable) {
        const message = reason || 'NetworkManager is not available on this host.';
        _setHtml(host, `<div data-testid="net-wifi-unavailable">
            <p class="ui-muted warn">${escapeHtml(message)}</p>
            <p class="ui-muted">Wi-Fi scanning and switching require NetworkManager and nmcli. This host is not exposing those tools, so the list stays disabled.</p>
        </div>`);
        return;
    }
    if (_wifiError && !_wifiData) {
        _setHtml(host, `<div data-testid="net-wifi-error">
            <p class="ui-muted error">${escapeHtml(_wifiError)}</p>
            <button class="ui-btn small" data-wifi-retry data-testid="net-wifi-retry">Retry</button>
        </div>`);
        host.querySelector('[data-wifi-retry]')?.addEventListener('click', () => loadWifiNetworks({ refresh: true }));
        return;
    }
    if (_wifiLoading && !_wifiData) {
        _setHtml(host, skeletonRows(4));
        return;
    }
    const networks = Array.isArray(_wifiData?.networks) ? _wifiData.networks : [];
    const errorHtml = _wifiError
        ? `<div data-testid="net-wifi-error"><p class="ui-muted error">${escapeHtml(_wifiError)}</p>
            <button class="ui-btn small" data-wifi-retry data-testid="net-wifi-retry">Retry</button></div>`
        : '';
    const wireRetry = () => {
        host.querySelector('[data-wifi-retry]')?.addEventListener('click', () => loadWifiNetworks({ refresh: true }));
    };
    if (!networks.length) {
        _setHtml(host, `${errorHtml}${emptyState({
            icon: 'network', title: 'No Wi-Fi networks found',
            hint: 'Make sure Wi-Fi is enabled and nearby networks are in range.',
        })}`);
        wireRetry();
        return;
    }
    const rows = networks.map((network, index) => {
        const ssid = String(network.ssid || '');
        const signal = Number(network.signal);
        return `<tr data-ssid="${escapeAttr(ssid)}" data-testid="net-wifi-row-${index}">
            <td class="num">${Number.isFinite(signal) ? `${escapeHtml(String(signal))}%` : '—'}</td>
            <td>${escapeHtml(ssid)}</td>
            <td>${_wifiSecurityTag(network)}</td>
            <td>${_wifiStatusTags(network)}</td>
            <td>${_wifiActionCell(network, index)}</td>
        </tr>`;
    }).join('');
    _setHtml(host, `${errorHtml}<div class="ui-table-wrap"><table class="ui-table" data-testid="net-wifi-table">
        <thead><tr><th class="num">Signal</th><th>Network</th><th>Security</th><th>Status</th><th>Action</th></tr></thead>
        <tbody>${rows}</tbody>
    </table></div>`);
    host.querySelectorAll('[data-wifi-connect]').forEach((button) => {
        button.addEventListener('click', () => {
            const network = networks[Number(button.dataset.wifiConnect)];
            if (network) onWifiConnectClick(network);
        });
    });
    wireRetry();
}

async function loadWifiNetworks({ initial = false, refresh = false, silent = false } = {}) {
    if (!isAdmin() || !_alive()) return;
    const token = ++_wifiScanToken;
    _wifiLoading = true;
    _wifiError = '';
    renderWifi();
    try {
        const query = initial || refresh ? '?refresh=1' : '';
        const data = await apiRequest(`/api/network/wifi/networks${query}`);
        if (!_alive() || token !== _wifiScanToken) return;
        _wifiData = data || { available: false, networks: [] };
        _wifiLoading = false;
        renderWifi();
    } catch (err) {
        if (!_alive() || token !== _wifiScanToken) return;
        _wifiLoading = false;
        _wifiError = err?.detail || err?.message || 'Could not scan for Wi-Fi networks.';
        if (!silent) logError('Network: Wi-Fi scan failed', _wifiError);
        renderWifi();
    }
}

function _passwordValid(password) {
    if (password.length >= 8 && password.length <= 63) return true;
    return password.length === 64 && /^[0-9a-fA-F]+$/.test(password);
}

function _isAuthFailure(err) {
    const detail = String(err?.detail || err?.message || '');
    return Number(err?.status) === 400 && /(password|auth|secret)/i.test(detail);
}

async function _openWifiPasswordModal(network, { retry = false } = {}) {
    const ssid = String(network.ssid || '');
    await showFormModal({
        title: `Connect to ${ssid}`,
        confirmLabel: 'Connect',
        bodyHtml: `
            <div class="ui-fields">
                <div class="ui-field full">
                    <label for="net-wifi-password">Wi-Fi password</label>
                    <input id="net-wifi-password" name="password" type="password" class="ui-input"
                        autocomplete="off" autocapitalize="off" spellcheck="false"
                        placeholder="Wi-Fi password" data-testid="net-wifi-password-input">
                </div>
            </div>
            ${retry ? '<p class="ui-muted error" data-testid="net-wifi-password-retry-note">The saved password was rejected. Enter the new password to reconnect.</p>'
        : '<p class="ui-muted">The password is sent once to NetworkManager and stored only in a root-only keyfile; it is never shown again.</p>'}`,
        validate: (values) => {
            const password = String(values.password || '');
            if (!password) return 'Enter the Wi-Fi password.';
            if (!_passwordValid(password)) return 'Use 8–63 characters or a 64-digit hex key.';
            return null;
        },
        onSubmit: async (values, { setError }) => {
            try {
                await _doWifiConnect(ssid, String(values.password || ''), network.security);
                loadWifiNetworks({ refresh: true, silent: true });
                return true;
            } catch (err) {
                setError(err?.detail || err?.message || 'Could not connect to this network.');
                return false;
            }
        },
    });
}

async function _doWifiConnect(ssid, password, security) {
    if (!isAdmin() || _mutationBusy) return;
    _mutationBusy = true;
    _busySsid = ssid;
    _wifiError = '';
    renderWifi();
    try {
        const conn = await apiRequest('/api/network/wifi/connect', {
            method: 'POST', body: { ssid, password: password || '', security },
        });
        if (!_alive()) return conn;
        if (conn) _conn = conn;
        notify({ kind: 'success', message: `Connected to ${ssid}` });
        return conn;
    } finally {
        _mutationBusy = false;
        _busySsid = '';
        if (_alive()) {
            _renderConnectivity();
            renderWifi();
        }
    }
}

async function onWifiConnectClick(network) {
    if (!isAdmin() || _mutationBusy) return;
    _wifiError = '';
    const ssid = String(network.ssid || '');
    if (network.security === 'open' || network.saved) {
        try {
            await _doWifiConnect(ssid, '', network.security);
            loadWifiNetworks({ refresh: true, silent: true });
        } catch (err) {
            if (network.saved && _isAuthFailure(err)) {
                await _openWifiPasswordModal(network, { retry: true });
                return;
            }
            _wifiError = err?.detail || err?.message || 'Could not connect to this network.';
            logError('Network: Wi-Fi connect failed', _wifiError);
            renderWifi();
        }
        return;
    }
    await _openWifiPasswordModal(network, { retry: false });
}

function _throughputCard() {
    const windows = [[30, '30 min'], [120, '2 h'], [720, '12 h']];
    return `<section class="ui-panel" data-testid="net-throughput-card">
        <div class="ui-toolbar">
            <h2>Throughput</h2>
            <div class="ui-row">
                <span id="netThruNow" class="ui-muted mono">—</span>
                ${windows.map(([minutes, label]) => `<button class="ui-btn small${minutes === _thruMinutes ? ' primary' : ''}"
                    data-window="${minutes}" data-testid="net-thru-win-${minutes}">${label}</button>`).join('')}
            </div>
        </div>
        <div class="ui-panel-body">
            <canvas id="netThruCanvas" class="ui-canvas" role="img" aria-label="Throughput history"></canvas>
        </div>
    </section>`;
}

function _topTalkersCard() {
    const windows = [[60, '1 h'], [1440, '24 h'], [10080, '7 dni']];
    return `<section class="ui-panel" data-testid="net-top-talkers-card">
        <div class="ui-toolbar">
            <h2>Top talkers</h2>
            <div class="ui-row">
                <span id="netTopTalkersMeta" class="ui-muted mono">—</span>
                ${windows.map(([minutes, label]) => `<button class="ui-btn small${minutes === _topTalkersMinutes ? ' primary' : ''}"
                    data-top-talkers-window="${minutes}" data-testid="net-top-talkers-win-${minutes}">${label}</button>`).join('')}
            </div>
        </div>
        <div class="ui-panel-body" id="netTopTalkersBody">${skeletonRows(6)}</div>
    </section>`;
}

function _wireThroughputWindow(content) {
    content.querySelectorAll('[data-window]').forEach((button) => {
        button.addEventListener('click', () => {
            _thruMinutes = Number(button.dataset.window) || 30;
            content.querySelectorAll('[data-window]').forEach((other) => {
                other.classList.toggle('primary', other === button);
            });
            loadThroughput();
        });
    });
}

function _wireTopTalkersWindow(content) {
    content.querySelectorAll('[data-top-talkers-window]').forEach((button) => {
        button.addEventListener('click', () => {
            _topTalkersMinutes = Number(button.dataset.topTalkersWindow) || 60;
            content.querySelectorAll('[data-top-talkers-window]').forEach((other) => {
                other.classList.toggle('primary', other === button);
            });
            loadTopTalkers();
        });
    });
}

function _wireInterfaceActions(content) {
    content.querySelector('[data-refresh-ifaces]')?.addEventListener('click', () => loadInterfaces());
    content.querySelector('[data-toggle-virtual]')?.addEventListener('click', () => {
        _showVirtual = true;
        loadInterfacesSection(() => true);
    });
    content.querySelector('[data-open-firewall]')?.addEventListener('click', () => window.openApp?.('security'));
    content.querySelectorAll('[data-copy]').forEach((button) => {
        button.addEventListener('click', async () => {
            const value = button.dataset.copy;
            if (!value) return;
            try {
                await navigator.clipboard.writeText(value);
                notify({ kind: 'success', message: `${value} copied` });
            } catch (err) {
                logError('Network: clipboard unavailable', err?.message || String(err));
                notify({ kind: 'error', message: 'Could not copy to the clipboard' });
            }
        });
    });
}

function _ifaceCounters(interfaces) {
    const map = new Map();
    for (const iface of interfaces) {
        map.set(iface.name, {
            rx: Number(iface.bytes_recv) || 0,
            tx: Number(iface.bytes_sent) || 0,
        });
    }
    return map;
}

/** Poll the counters every 5 s and update only the rate cells (no re-render). */
function _startIfaceRates() {
    if (_ifaceStop) { _ifaceStop(); _ifaceStop = null; }
    _ifaceStop = poll(_ratesTick, 5_000, { appId: 'network', immediate: false, name: 'network-ifaces' });
}

async function _ratesTick() {
    if (!_alive()) return;
    try {
        const data = await apiRequest('/api/network/interfaces');
        if (!_alive()) return;
        const interfaces = Array.isArray(data) ? data : (data.interfaces || []);
        const now = Date.now();
        const previous = _lastIfaces;
        const dt = previous ? Math.max(0.5, (now - previous.t) / 1000) : 0;
        const map = _ifaceCounters(interfaces);
        if (previous && dt) {
            for (const [name, counters] of map) {
                const before = previous.map.get(name);
                if (!before) continue;
                const rx = Math.max(0, (counters.rx - before.rx) / dt);
                const tx = Math.max(0, (counters.tx - before.tx) / dt);
                const rxEl = shell.view.querySelector(`[data-rx-rate="${CSS.escape(name)}"]`);
                const txEl = shell.view.querySelector(`[data-tx-rate="${CSS.escape(name)}"]`);
                if (rxEl) rxEl.textContent = `↓ ${formatSpeed(rx)}`;
                if (txEl) txEl.textContent = `↑ ${formatSpeed(tx)}`;
            }
        }
        _lastIfaces = { t: now, map };
    } catch (err) {
        logError('Network: interface counters unavailable', err?.detail || err?.message);
    }
}

function _cssToken(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function _drawSparkline(canvas, points) {
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const width = canvas.clientWidth || 600;
    const height = canvas.clientHeight || 120;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    const context = canvas.getContext('2d');
    context.scale(dpr, dpr);
    context.clearRect(0, 0, width, height);

    if (!points.length) {
        context.fillStyle = _cssToken('--text-3');
        context.font = '12px system-ui, sans-serif';
        context.textAlign = 'center';
        context.fillText('Collecting samples… (one point per minute)', width / 2, height / 2);
        return;
    }

    const padL = 8, padR = 8, padT = 10, padB = 18;
    const maxValue = Math.max(...points.map((point) => Math.max(point.rx_bps, point.tx_bps)), 1);
    const x = (index) => points.length === 1
        ? (padL + width - padR) / 2
        : padL + (width - padL - padR) * index / (points.length - 1);
    const y = (value) => height - padB - (height - padT - padB) * (value / maxValue);

    context.strokeStyle = _cssToken('--ui-border');
    context.lineWidth = 1;
    context.beginPath();
    context.moveTo(padL, height - padB);
    context.lineTo(width - padR, height - padB);
    context.stroke();

    const series = [
        { key: 'tx_bps', color: _cssToken('--ui-ok') },
        { key: 'rx_bps', color: _cssToken('--ui-accent') },
    ];
    for (const line of series) {
        context.strokeStyle = line.color;
        context.lineWidth = 1.5;
        context.beginPath();
        points.forEach((point, index) => {
            if (index === 0) context.moveTo(x(index), y(point[line.key]));
            else context.lineTo(x(index), y(point[line.key]));
        });
        context.stroke();
    }

    const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    context.fillStyle = _cssToken('--text-3');
    context.font = '10px system-ui, sans-serif';
    context.textAlign = 'left';
    context.fillText(formatSpeed(maxValue), padL, 8);
    context.fillText(fmtTime(points[0].ts), padL, height - 4);
    context.textAlign = 'right';
    context.fillText(fmtTime(points[points.length - 1].ts), width - padR, height - 4);
}

async function loadThroughput() {
    if (_thruStop) { _thruStop(); _thruStop = null; }

    const draw = async () => {
        if (!_alive()) return;
        try {
            const data = await apiRequest(`/api/network/stats/history?minutes=${_thruMinutes}`);
            if (!_alive()) return;
            const points = data.samples || [];
            const canvas = document.getElementById('netThruCanvas');
            _drawSparkline(canvas, points);
            if (canvas) {
                const last = points[points.length - 1];
                canvas.setAttribute('aria-label', points.length
                    ? `Throughput history: last download ${formatSpeed(last.rx_bps)}, upload ${formatSpeed(last.tx_bps)}`
                    : 'Throughput history collecting samples');
            }
            const now = document.getElementById('netThruNow');
            if (now) {
                now.textContent = points.length
                    ? `↓ ${formatSpeed(points[points.length - 1].rx_bps)} · ↑ ${formatSpeed(points[points.length - 1].tx_bps)}`
                    : 'collecting…';
            }
        } catch (err) {
            // #99: never silently stale — mark the current-rate readout as
            // failed so the user sees the history fetch is broken.
            const now = document.getElementById('netThruNow');
            if (now) {
                now.textContent = 'history unavailable';
                now.classList.add('error');  // .ui-muted.error — red, no new CSS
            }
            logError('Network: throughput history unavailable', err?.detail || err?.message);
        }
    };

    await draw();
    if (!_alive()) return;
    _thruStop = poll(draw, 30_000, { appId: 'network', immediate: false, name: 'network-draw' });
}

async function loadTopTalkers() {
    if (!_alive()) return;
    const body = shell.view.querySelector('#netTopTalkersBody');
    if (!body) return;
    try {
        const data = await apiRequest(`/api/network/traffic/devices?minutes=${_topTalkersMinutes}`);
        if (!_alive()) return;
        const devices = Array.isArray(data.devices) ? data.devices : [];
        const shares = Array.isArray(data.shares) ? data.shares : [];
        const samplesCount = data.samples_count || 0;
        const meta = shell.view.querySelector('#netTopTalkersMeta');
        if (meta) {
            meta.textContent = samplesCount ? `${samplesCount} sample${samplesCount === 1 ? '' : 's'}` : 'collecting…';
        }
        const topDevices = devices.slice(0, 5);
        const topShares = shares.slice(0, 5);
        if (samplesCount === 0) {
            body.innerHTML = emptyState({ icon: 'network', title: 'Collecting samples', hint: 'Traffic accounting is gathering data. Top talkers will appear once enough samples are collected.' });
            return;
        }
        const deviceRows = topDevices.map(d => {
            const rx = formatBytes(d.rx_total || 0);
            const tx = formatBytes(d.tx_total || 0);
            return `<tr data-testid="net-top-device-row-${escapeAttr(d.ip)}">
                <td class="mono">${escapeHtml(d.ip || '—')} ${d.mac ? `<span class="ui-muted">(${escapeHtml(d.mac)})</span>` : ''}</td>
                <td class="num">${escapeHtml(rx)}</td>
                <td class="num">${escapeHtml(tx)}</td>
            </tr>`;
        }).join('');
        const shareRows = topShares.map(s => {
            const rx = formatBytes(s.rx_total || 0);
            const tx = formatBytes(s.tx_total || 0);
            return `<tr data-testid="net-top-share-row-${escapeAttr(s.name)}">
                <td class="mono">${escapeHtml(s.name || '—')}</td>
                <td class="num">${escapeHtml(rx)}</td>
                <td class="num">${escapeHtml(tx)}</td>
            </tr>`;
        }).join('');
        body.innerHTML = `
            <div class="ui-row ui-gap-4xl">
                <div class="ui-flex-1-320">
                    <h3 class="ui-h3 ui-mb-lg">Top devices</h3>
                    <div class="ui-table-wrap"><table class="ui-table" data-testid="net-top-devices-table">
                        <thead><tr><th>IP / MAC</th><th class="num">RX</th><th class="num">TX</th></tr></thead>
                        <tbody>${deviceRows || `<tr><td colspan="3" class="ui-muted">No devices yet</td></tr>`}</tbody>
                    </table></div>
                </div>
                <div class="ui-flex-1-320">
                    <h3 class="ui-h3 ui-mb-lg">Top shares</h3>
                    <div class="ui-table-wrap"><table class="ui-table" data-testid="net-top-shares-table">
                        <thead><tr><th>Name</th><th class="num">RX</th><th class="num">TX</th></tr></thead>
                        <tbody>${shareRows || `<tr><td colspan="3" class="ui-muted">No shares yet</td></tr>`}</tbody>
                    </table></div>
                </div>
            </div>`;
    } catch (err) {
        logError('Network: top talkers unavailable', err?.detail || err?.message);
        if (!body) return;
        body.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(body, { retry: () => loadTopTalkers() });
    }
}

// ── DDNS + Wake-on-LAN cards (ticket 621, EPIC 613; moved from Settings → Remote/Power) ──

function _ddnsCard() {
    return `<div data-testid="net-ddns-card"><p class="ui-muted">Loading DDNS settings…</p></div>`;
}


function _wolCard() {
    return `<div data-testid="net-wol-card"><p class="ui-muted">Loading power entries…</p></div>`;
}

const WOL_MAC_RE = /^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$/;
const WOL_SCHEDULE_RE = /^([01]\d|2[0-3]):[0-5]\d$/;

const DDNS_PROVIDERS = [
    { id: 'custom', label: 'Custom update URL' },
    { id: 'duckdns', label: 'DuckDNS (token)' },
    { id: 'no-ip', label: 'No-IP (user + password)' },
    { id: 'dynv6', label: 'Dynv6 (token)' },
    { id: 'desec', label: 'deSEC / dedyn.io (user + password)' },
    { id: 'dynu', label: 'Dynu (user + password)' },
];

function _powerEntryRow(entry, isAdmin) {
    const sent = entry.last_sent_at ? escapeHtml(String(entry.last_sent_at).replace('T', ' ').slice(0, 16)) : '—';
    const resultTag = entry.last_result
        ? ` <span class="ui-tag" title="${escapeAttr(entry.last_result)}">${String(entry.last_result).startsWith('Magic packet sent') ? 'sent' : 'failed'}</span>`
        : '';
    const actions = isAdmin
        ? `<td class="num">
                <button class="ui-btn small" data-action="power-send" data-id="${escapeAttr(entry.id)}" data-testid="net-wol-send">${uiIcon('play', ICON_SIZES.sm)} Send now</button>
                <button class="ui-btn small" data-action="power-edit" data-id="${escapeAttr(entry.id)}" data-testid="net-wol-edit">${uiIcon('edit', ICON_SIZES.sm)} Edit</button>
                <button class="ui-btn small danger" data-action="power-delete" data-id="${escapeAttr(entry.id)}" data-testid="net-wol-delete">${uiIcon('trash', ICON_SIZES.sm)} Delete</button>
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

async function _openPowerEditor(entry) {
    const isEdit = Boolean(entry?.id);
    await showFormModal({
        title: isEdit ? `Edit power entry — ${entry.name}` : 'Add power entry',
        confirmLabel: isEdit ? 'Save changes' : 'Add entry',
        bodyHtml: `
            <div class="ui-field">
                <label>Name</label>
                <input class="ui-input" type="text" name="name" maxlength="64" value="${escapeAttr(entry?.name || '')}" placeholder="Living room PC" aria-label="Entry name" data-testid="net-wol-name-input">
            </div>
            <div class="ui-field">
                <label>MAC address</label>
                <input class="ui-input" type="text" name="mac" maxlength="29" value="${escapeAttr(entry?.mac || '')}" placeholder="AA:BB:CC:DD:EE:FF" aria-label="MAC address" data-testid="net-wol-mac-input">
            </div>
            <div class="ui-field">
                <label>IP address (optional)</label>
                <input class="ui-input" type="text" name="ip" maxlength="45" value="${escapeAttr(entry?.ip || '')}" placeholder="Directed-send fallback" aria-label="IP address, optional" data-testid="net-wol-ip-input">
            </div>
            <div class="ui-field">
                <label>Scheduled time HH:MM (optional)</label>
                <input class="ui-input" type="text" name="schedule" maxlength="5" value="${escapeAttr(entry?.schedule || '')}" placeholder="07:30" aria-label="Scheduled time, optional" data-testid="net-wol-schedule-input">
            </div>
            <div class="ui-field">
                <label>Weekly plan JSON (optional)</label>
                <textarea class="ui-input" name="weekly_plan" rows="3" placeholder='[{"day":0,"time":"07:30"}]' aria-label="Weekly plan JSON">${escapeAttr(entry?.weekly_plan ? JSON.stringify(entry.weekly_plan) : '')}</textarea>
            </div>
            <div class="ui-field">
                <label>Exceptions (comma-separated YYYY-MM-DD, optional)</label>
                <input class="ui-input" type="text" name="exceptions" value="${escapeAttr(entry?.exceptions ? entry.exceptions.join(',') : '')}" placeholder="2026-01-01,2026-12-25" aria-label="Exceptions dates">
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
                const wpRaw = String(values.weekly_plan ?? '').trim();
                if (wpRaw) {
                    body.weekly_plan = JSON.parse(wpRaw);
                }
                const excRaw = String(values.exceptions ?? '').trim();
                if (excRaw) {
                    body.exceptions = excRaw.split(',').map(s => s.trim()).filter(Boolean);
                }
                if (isEdit) {
                    await apiRequest(`/api/power/entries/${encodeURIComponent(entry.id)}`, { method: 'PATCH', body });
                } else {
                    await apiRequest('/api/power/entries', { method: 'POST', body });
                }
                loadWakeOnLan();
            } catch (err) {
                logError('Network: power entry save failed', err?.detail || err?.message);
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
        loadWakeOnLan();
    } catch (err) {
        logError('Network: WoL send failed', err?.detail || err?.message);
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
        loadWakeOnLan();
    } catch (err) {
        logError('Network: power entry delete failed', err?.detail || err?.message);
        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete the entry.' });
    }
}

async function loadDdns() {
    const isCurrent = _alive;
    const host = shell?.view?.querySelector('[data-testid="net-ddns-card"]');
    if (!host) return;
    let cfgData;
    let statusData;
    try {
        [cfgData, statusData] = await Promise.all([
            apiRequest('/api/ddns/config'),
            apiRequest('/api/ddns/status'),
        ]);
    } catch (err) {
        logError('Network: DDNS config unavailable', err?.detail || err?.message);
        _setHtml(host, errorState({ detail: err?.detail || err?.message }));
        wireStateActions(host, { retry: () => loadDdns() });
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

    _setHtml(host, `
        <div class="ui-grid ui-grid-2">
            <section class="ui-panel" data-testid="ddns-config-panel">
                <h2>${uiIcon('network', ICON_SIZES.md)} DDNS updater</h2>
                <p class="ui-muted">Updates a DNS record whenever the public IP changes. The token/password is stored encrypted and never shown again.</p>
                <div class="ui-panel-body ui-fields">
                    <label class="ui-check full"><input type="checkbox" id="ddnsEnabled"${cfg.enabled ? ' checked' : ''}> Enable DDNS updates</label>
                    <div class="ui-field"><label for="ddnsProvider" class="ui-label">Provider</label>
                        <select class="ui-select" id="ddnsProvider" aria-label="DDNS provider">
                            ${DDNS_PROVIDERS.map((p) => `<option value="${p.id}"${provider === p.id ? ' selected' : ''}>${escapeHtml(p.label)}</option>`).join('')}
                        </select></div>
                    <div class="ui-field" id="ddnsHostField"><label for="ddnsHost" class="ui-label">Hostname</label><input class="ui-input" id="ddnsHost" value="${escapeAttr(cfg.hostname || '')}" placeholder="nas.example.com"></div>
                    <div class="ui-field full" id="ddnsUrlField"><label for="ddnsUrl" class="ui-label">Update URL (custom)</label><input class="ui-input" id="ddnsUrl" value="${escapeAttr(cfg.update_url || '')}" placeholder="https://example.com/nic?ip={ip}"></div>
                    <p class="ui-muted full" id="ddnsUrlHint">Custom URLs must contain the <span class="mono">{ip}</span> placeholder; <span class="mono">{host}</span> is optional.</p>
                    <div class="ui-field" id="ddnsUserField"><label for="ddnsUser" class="ui-label">Username</label><input class="ui-input" id="ddnsUser" value="${escapeAttr(cfg.username || '')}" autocomplete="off"></div>
                    <div class="ui-field" id="ddnsSecretField"><label for="ddnsSecret" class="ui-label">Token / password</label><input class="ui-input" id="ddnsSecret" type="password" autocomplete="new-password" placeholder="${hasSecret ? '•••••••• (stored — leave blank to keep)' : 'not set'}"></div>
                    <div class="ui-field"><label for="ddnsInterval" class="ui-label">Check interval (minutes)</label><input class="ui-input" id="ddnsInterval" type="number" min="1" max="1440" value="${Number(cfg.interval_minutes) || 5}"></div>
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
        </div>`);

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
            loadDdns();
        } catch (err) {
            logError('Network: DDNS config save failed', err?.detail || err?.message);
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
            logError('Network: DDNS test failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'DDNS check failed', message: err?.detail || err?.message || 'Unknown error' });
        }
        loadDdns();
    }

    document.getElementById('ddnsSave')?.addEventListener('click', save);
    document.getElementById('ddnsTest')?.addEventListener('click', testNow);

}
async function loadWakeOnLan() {
    const isCurrent = _alive;
    const host = shell?.view?.querySelector('[data-testid="net-wol-card"]');
    if (!host) return;
    const adminUser = isAdmin();
    let data = null;
    if (adminUser) {
        try {
            data = await apiRequest('/api/power/entries');
        } catch (err) {
            logError('Network: power entries unavailable', err?.detail || err?.message);
        }
    } else {
        data = { items: [] };
    }
    if (!isCurrent()) return;

    const cols = adminUser ? 7 : 6;
    const entries = Array.isArray(data?.items) ? data.items : [];
    const bodyRows = !data
        ? `<tr><td colspan="${cols}">${emptyState({ title: 'Power entries unavailable', hint: 'Check the Logs app for the backend error.', action: { label: 'Retry', id: 'retry' } })}</td></tr>`
        : entries.length
            ? entries.map((entry) => _powerEntryRow(entry, adminUser)).join('')
            : `<tr><td colspan="${cols}">${emptyState({ title: 'No power entries', hint: adminUser ? 'Add a Wake-on-LAN entry to wake a machine on your network.' : 'An admin has not added any power entries yet.' })}</td></tr>`;

    _setHtml(host, `
        <section class="ui-panel" data-testid="net-wol-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('activity', ICON_SIZES.md)} Wake-on-LAN</h2>
                    <p class="ui-muted">Entries persist across restarts. "Send now" fires the magic packet immediately; a scheduled time is stored for a future trigger.</p>
                </div>
                <div class="ui-row">
                    ${adminUser
                        ? `<button class="ui-btn small primary" data-action="power-add" data-testid="net-wol-add">${uiIcon('plus', ICON_SIZES.sm)} Add entry</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Name</th><th>Type</th><th>MAC</th><th>IP</th><th>Schedule</th><th>Last sent</th>${adminUser ? '<th>Actions</th>' : ''}</tr></thead>
                    <tbody>${bodyRows}</tbody>
                </table>
            </div>
        </section>`);

    wireStateActions(host, { retry: () => loadWakeOnLan() });
    if (!adminUser) return;
    host.querySelector('[data-action="power-add"]')?.addEventListener('click', () => { _openPowerEditor(null); });
    host.querySelectorAll('[data-action="power-send"]').forEach((btn) => {
        btn.addEventListener('click', async () => { await _sendPowerNow(btn.dataset.id, btn); });
    });
    host.querySelectorAll('[data-action="power-edit"]').forEach((btn) => {
        btn.addEventListener('click', () => { _openPowerEditor(entries.find((item) => item.id === btn.dataset.id) || null); });
    });
    host.querySelectorAll('[data-action="power-delete"]').forEach((btn) => {
        btn.addEventListener('click', async () => { await _deletePowerEntry(btn.dataset.id, entries); });
    });
}


// Advanced network UI
function _bondsCard() {
    return `<section class="ui-panel" data-testid="net-bonds-card">
        <div class="ui-toolbar">
            <h2>Link Aggregation (Bonds)</h2>
            ${isAdmin() ? `<button class="ui-btn small" id="netBondsAdd">Add bond</button>` : ''}
        </div>
        <div class="ui-panel-body" id="netBondsBody">${skeletonRows(2)}</div>
    </section>`;
}
function _vlansCard() {
    return `<section class="ui-panel" data-testid="net-vlans-card">
        <div class="ui-toolbar">
            <h2>VLAN Interfaces</h2>
            ${isAdmin() ? `<button class="ui-btn small" id="netVlansAdd">Add VLAN</button>` : ''}
        </div>
        <div class="ui-panel-body" id="netVlansBody">${skeletonRows(2)}</div>
    </section>`;
}
function _routesCard() {
    return `<section class="ui-panel" data-testid="net-routes-card">
        <div class="ui-toolbar">
            <h2>Static Routes</h2>
            ${isAdmin() ? `<button class="ui-btn small" id="netRoutesAdd">Add route</button>` : ''}
        </div>
        <div class="ui-panel-body" id="netRoutesBody">${skeletonRows(2)}</div>
    </section>`;
}

function _qosCard() {
    return `<section class="ui-panel" data-testid="net-qos-card">
        <div class="ui-toolbar">
            <h2>Bandwidth limits</h2>
            ${isAdmin() ? `<button class="ui-btn small" id="netQosAdd">Add limit</button>` : ''}
        </div>
        <div class="ui-panel-body" id="netQosBody">${skeletonRows(2)}</div>
    </section>`;
}

// Advanced network editors
async function _openBondEditor() {
  await showFormModal({
    title: 'Add bond',
    confirmLabel: 'Add',
    bodyHtml: `
      <div class="ui-field">
        <label>Name</label>
        <input class="ui-input" type="text" name="name" maxlength="64" placeholder="bond0" aria-label="Bond name" data-testid="net-bond-name">
      </div>
      <div class="ui-field">
        <label>Mode</label>
        <input class="ui-input" type="text" name="mode" maxlength="32" placeholder="active-backup" aria-label="Bond mode" data-testid="net-bond-mode">
      </div>
      <div class="ui-field">
        <label>Slaves (comma-separated)</label>
        <input class="ui-input" type="text" name="slaves" maxlength="256" placeholder="eth0, eth1" aria-label="Bond slaves" data-testid="net-bond-slaves">
      </div>
      <div class="ui-field">
        <label>MTU (optional)</label>
        <input class="ui-input" type="number" name="mtu" min="576" max="9000" placeholder="1500" aria-label="Bond MTU" data-testid="net-bond-mtu">
      </div>
    `,
    validate: (values) => {
      const name = String(values.name || '').trim();
      const mode = String(values.mode || '').trim();
      const slavesRaw = String(values.slaves || '').trim();
      if (!name) return 'Name is required.';
      if (!mode) return 'Mode is required.';
      if (!slavesRaw) return 'Slaves are required.';
      const slaves = slavesRaw.split(',').map(s => s.trim()).filter(Boolean);
      if (slaves.length === 0) return 'Enter at least one slave interface.';
      const mtu = values.mtu ? Number(values.mtu) : null;
      if (mtu !== null && (!Number.isInteger(mtu) || mtu < 576 || mtu > 9000)) return 'MTU must be between 576 and 9000.';
      return null;
    },
    onSubmit: async (values, { setError }) => {
      const name = String(values.name || '').trim();
      const mode = String(values.mode || '').trim();
      const slaves = String(values.slaves || '').split(',').map(s => s.trim()).filter(Boolean);
      const mtu = values.mtu ? Number(values.mtu) : null;
      try {
        await apiRequest('/api/network/bonds', { method: 'POST', body: { name, mode, slaves, mtu } });
        loadBonds();
        return true;
      } catch (err) {
        logError('Network: bond create failed', err?.detail || err?.message);
        setError(err?.detail || err?.message || 'Could not create bond.');
        return false;
      }
    },
  });
}

async function _openVlanEditor() {
  await showFormModal({
    title: 'Add VLAN',
    confirmLabel: 'Add',
    bodyHtml: `
      <div class="ui-field">
        <label>Name</label>
        <input class="ui-input" type="text" name="name" maxlength="64" placeholder="vlan100" aria-label="VLAN name" data-testid="net-vlan-name">
      </div>
      <div class="ui-field">
        <label>Parent interface</label>
        <input class="ui-input" type="text" name="parent" maxlength="32" placeholder="eth0" aria-label="Parent interface" data-testid="net-vlan-parent">
      </div>
      <div class="ui-field">
        <label>VID</label>
        <input class="ui-input" type="number" name="vid" min="1" max="4094" placeholder="100" aria-label="VLAN ID" data-testid="net-vlan-vid">
      </div>
      <div class="ui-field">
        <label>MTU (optional)</label>
        <input class="ui-input" type="number" name="mtu" min="576" max="9000" placeholder="1500" aria-label="VLAN MTU" data-testid="net-vlan-mtu">
      </div>
    `,
    validate: (values) => {
      const name = String(values.name || '').trim();
      const parent = String(values.parent || '').trim();
      const vid = Number(values.vid);
      if (!name) return 'Name is required.';
      if (!parent) return 'Parent interface is required.';
      if (!Number.isInteger(vid) || vid < 1 || vid > 4094) return 'VID must be between 1 and 4094.';
      const mtu = values.mtu ? Number(values.mtu) : null;
      if (mtu !== null && (!Number.isInteger(mtu) || mtu < 576 || mtu > 9000)) return 'MTU must be between 576 and 9000.';
      return null;
    },
    onSubmit: async (values, { setError }) => {
      const name = String(values.name || '').trim();
      const parent = String(values.parent || '').trim();
      const vid = Number(values.vid);
      const mtu = values.mtu ? Number(values.mtu) : null;
      try {
        await apiRequest('/api/network/vlans', { method: 'POST', body: { name, parent, vid, mtu } });
        loadVlans();
        return true;
      } catch (err) {
        logError('Network: VLAN create failed', err?.detail || err?.message);
        setError(err?.detail || err?.message || 'Could not create VLAN.');
        return false;
      }
    },
  });
}

async function _openRouteEditor() {
  await showFormModal({
    title: 'Add static route',
    confirmLabel: 'Add',
    bodyHtml: `
      <div class="ui-field">
        <label>ID</label>
        <input class="ui-input" type="text" name="route_id" maxlength="64" placeholder="r1" aria-label="Route ID" data-testid="net-route-id">
      </div>
      <div class="ui-field">
        <label>Destination (CIDR)</label>
        <input class="ui-input" type="text" name="dst" maxlength="45" placeholder="10.0.0.0/24" aria-label="Destination CIDR" data-testid="net-route-dst">
      </div>
      <div class="ui-field">
        <label>Gateway</label>
        <input class="ui-input" type="text" name="gateway" maxlength="45" placeholder="192.168.1.1" aria-label="Gateway IP" data-testid="net-route-gateway">
      </div>
      <div class="ui-field">
        <label>Device</label>
        <input class="ui-input" type="text" name="dev" maxlength="32" placeholder="eth0" aria-label="Device interface" data-testid="net-route-dev">
      </div>
    `,
    validate: (values) => {
      const route_id = String(values.route_id || '').trim();
      const dst = String(values.dst || '').trim();
      const gateway = String(values.gateway || '').trim();
      const dev = String(values.dev || '').trim();
      if (!route_id) return 'ID is required.';
      if (!dst) return 'Destination is required.';
      if (!gateway) return 'Gateway is required.';
      if (!dev) return 'Device is required.';
      if (!/^([0-9]{1,3}\.){3}[0-9]{1,3}\/\d{1,2}$/.test(dst)) return 'Destination must be CIDR like 10.0.0.0/24.';
      if (!/^([0-9]{1,3}\.){3}[0-9]{1,3}$/.test(gateway)) return 'Gateway must be an IPv4 address.';
      return null;
    },
    onSubmit: async (values, { setError }) => {
      const route_id = String(values.route_id || '').trim();
      const dst = String(values.dst || '').trim();
      const gateway = String(values.gateway || '').trim();
      const dev = String(values.dev || '').trim();
      try {
        await apiRequest('/api/network/routes', { method: 'POST', body: { route_id, dst, gateway, dev } });
        loadRoutes();
        return true;
      } catch (err) {
        logError('Network: route create failed', err?.detail || err?.message);
        setError(err?.detail || err?.message || 'Could not create route.');
        return false;
      }
    },
  });
}

async function loadBonds() {
    const host = document.getElementById('netBondsBody');
    if (!host) return;
    try {
        const data = await apiRequest('/api/network/bonds');
        if (!_alive()) return;
        const bonds = data.bonds || [];
        const admin = isAdmin();
        if (!bonds.length) {
            _setHtml(host, emptyState({ icon: 'network', title: 'No bonds configured', hint: 'Create LACP/active-backup bonds for link aggregation.' }));
            return;
        }
        const rows = bonds.map(b => {
            const actionCell = admin ? `<td><button class="ui-btn small" data-action="bond-delete" data-id="${escapeAttr(b.name)}">Delete</button></td>` : '';
            return `<tr><td>${escapeHtml(b.name)}</td><td>${escapeHtml(b.mode||'')}</td><td>${escapeHtml((b.slaves||[]).join(', '))}</td><td>${escapeHtml(String(b.mtu||''))}</td>${actionCell}</tr>`;
        }).join('');
        const header = admin ? '<th>Actions</th>' : '';
        _setHtml(host, `<div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>Name</th><th>Mode</th><th>Slaves</th><th>MTU</th>${header}</tr></thead><tbody>${rows}</tbody></table></div>`);
        if (admin) {
            host.querySelectorAll('[data-action="bond-delete"]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const name = btn.dataset.id;
                    const ok = await showConfirm('Delete bond', `Remove "${name}"? This cannot be undone.`);
                    if (!ok) return;
                    try {
                        await apiRequest(`/api/network/bonds/${encodeURIComponent(name)}`, { method: 'DELETE' });
                        loadBonds();
                    } catch (err) {
                        logError('Network: bond delete failed', err?.detail || err?.message);
                        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete the bond.' });
                    }
                });
            });
        }
    } catch (e) {
        logError('Network: bonds unavailable', e?.detail || e?.message);
        _setHtml(host, errorState({ detail: e?.detail || e?.message || 'Bonds unavailable' }));
        wireStateActions(host, { retry: () => loadBonds() });
    }
}
async function loadVlans() {
    const host = document.getElementById('netVlansBody');
    if (!host) return;
    try {
        const data = await apiRequest('/api/network/vlans');
        if (!_alive()) return;
        const vlans = data.vlans || [];
        const admin = isAdmin();
        if (!vlans.length) {
            _setHtml(host, emptyState({ icon: 'network', title: 'No VLANs configured', hint: 'Add VLAN interfaces for segmented networks.' }));
            return;
        }
        const rows = vlans.map(v => {
            const actionCell = admin ? `<td><button class="ui-btn small" data-action="vlan-delete" data-id="${escapeAttr(v.name)}">Delete</button></td>` : '';
            return `<tr><td>${escapeHtml(v.name)}</td><td>${escapeHtml(v.parent||'')}</td><td>${escapeHtml(String(v.vid))}</td><td>${escapeHtml(String(v.mtu||''))}</td>${actionCell}</tr>`;
        }).join('');
        const header = admin ? '<th>Actions</th>' : '';
        _setHtml(host, `<div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>Name</th><th>Parent</th><th>VID</th><th>MTU</th>${header}</tr></thead><tbody>${rows}</tbody></table></div>`);
        if (admin) {
            host.querySelectorAll('[data-action="vlan-delete"]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const name = btn.dataset.id;
                    const ok = await showConfirm('Delete VLAN', `Remove "${name}"? This cannot be undone.`);
                    if (!ok) return;
                    try {
                        await apiRequest(`/api/network/vlans/${encodeURIComponent(name)}`, { method: 'DELETE' });
                        loadVlans();
                    } catch (err) {
                        logError('Network: VLAN delete failed', err?.detail || err?.message);
                        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete the VLAN.' });
                    }
                });
            });
        }
    } catch (e) {
        logError('Network: VLANs unavailable', e?.detail || e?.message);
        _setHtml(host, errorState({ detail: e?.detail || e?.message || 'VLANs unavailable' }));
        wireStateActions(host, { retry: () => loadVlans() });
    }
}
async function loadRoutes() {
    const host = document.getElementById('netRoutesBody');
    if (!host) return;
    try {
        const data = await apiRequest('/api/network/routes');
        if (!_alive()) return;
        const routes = data.routes || [];
        const admin = isAdmin();
        if (!routes.length) {
            _setHtml(host, emptyState({ icon: 'network', title: 'No static routes configured', hint: 'Add static routes for multi-VLAN routing.' }));
            return;
        }
        const rows = routes.map(r => {
            const actionCell = admin ? `<td><button class="ui-btn small" data-action="route-delete" data-id="${escapeAttr(r.id)}">Delete</button></td>` : '';
            return `<tr><td>${escapeHtml(r.id)}</td><td>${escapeHtml(r.dst||'')}</td><td>${escapeHtml(r.gateway||'')}</td><td>${escapeHtml(r.dev||'')}</td>${actionCell}</tr>`;
        }).join('');
        const header = admin ? '<th>Actions</th>' : '';
        _setHtml(host, `<div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>ID</th><th>Destination</th><th>Gateway</th><th>Device</th>${header}</tr></thead><tbody>${rows}</tbody></table></div>`);
        if (admin) {
            host.querySelectorAll('[data-action="route-delete"]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const id = btn.dataset.id;
                    const ok = await showConfirm('Delete route', `Remove "${id}"? This cannot be undone.`);
                    if (!ok) return;
                    try {
                        await apiRequest(`/api/network/routes/${encodeURIComponent(id)}`, { method: 'DELETE' });
                        loadRoutes();
                    } catch (err) {
                        logError('Network: route delete failed', err?.detail || err?.message);
                        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete the route.' });
                    }
                });
            });
        }
    } catch (e) {
        logError('Network: routes unavailable', e?.detail || e?.message);
        _setHtml(host, errorState({ detail: e?.detail || e?.message || 'Routes unavailable' }));
        wireStateActions(host, { retry: () => loadRoutes() });
    }
}

async function loadQos() {
    const host = document.getElementById('netQosBody');
    if (!host) return;
    try {
        const data = await apiRequest('/api/network/qos');
        if (!_alive()) return;
        const interfaces = data.interfaces || [];
        const admin = isAdmin();
        if (!interfaces.length) {
            _setHtml(host, emptyState({ icon: 'network', title: 'No bandwidth limits configured', hint: 'Add a limit to control egress per interface.' }));
            return;
        }
        const rows = interfaces.map(i => {
            const rate = i.rate_mbit != null ? `${i.rate_mbit} Mbit` : '—';
            const active = i.active ? '<span class="ui-tag is-ok">Active</span>' : '<span class="ui-tag is-warn">Inactive</span>';
            const actionCell = admin ? `<td><button class="ui-btn small" data-action="qos-edit" data-iface="${escapeAttr(i.interface)}">Edit</button><button class="ui-btn small" data-action="qos-delete" data-iface="${escapeAttr(i.interface)}">Delete</button></td>` : '';
            return `<tr data-testid="net-qos-row-${escapeAttr(i.interface)}"><td>${escapeHtml(i.interface)}</td><td>${escapeHtml(rate)}</td><td>${active}</td>${actionCell}</tr>`;
        }).join('');
        const header = admin ? '<th>Actions</th>' : '';
        _setHtml(host, `<div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>Interface</th><th>Limit</th><th>Status</th>${header}</tr></thead><tbody>${rows}</tbody></table></div>`);
        if (admin) {
            host.querySelectorAll('[data-action="qos-edit"]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const iface = btn.dataset.iface;
                    const current = interfaces.find(i => i.interface === iface)?.rate_mbit;
                    await showFormModal({
                        title: `Edit bandwidth limit for ${iface}`,
                        confirmLabel: 'Save',
                        bodyHtml: `<div class="ui-field"><label>Rate (Mbit)</label><input class="ui-input" type="number" name="rate" min="1" max="10000" value="${current ?? ''}" aria-label="Rate" data-testid="net-qos-rate-${escapeAttr(iface)}"></div>`,
                        validate: (vals) => {
                            const r = Number(vals.rate);
                            if (!Number.isInteger(r) || r < 1 || r > 10000) return 'Rate must be integer between 1 and 10000 Mbit.';
                            return null;
                        },
                        onSubmit: async (vals, { setError }) => {
                            try {
                                await apiRequest(`/api/network/qos/${encodeURIComponent(iface)}`, { method: 'PUT', body: { rate_mbit: Number(vals.rate) } });
                                loadQos();
                                return true;
                            } catch (err) {
                                logError('Network: QoS update failed', err?.detail || err?.message);
                                setError(err?.detail || err?.message || 'Could not update limit.');
                                return false;
                            }
                        },
                    });
                });
            });
            host.querySelectorAll('[data-action="qos-delete"]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const iface = btn.dataset.iface;
                    const ok = await showConfirm('Delete bandwidth limit', `Remove limit for "${iface}"?`);
                    if (!ok) return;
                    try {
                        await apiRequest(`/api/network/qos/${encodeURIComponent(iface)}`, { method: 'DELETE' });
                        loadQos();
                    } catch (err) {
                        logError('Network: QoS delete failed', err?.detail || err?.message);
                        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete limit.' });
                    }
                });
            });
        }
    } catch (e) {
        logError('Network: QoS unavailable', e?.detail || e?.message);
        _setHtml(host, errorState({ detail: e?.detail || e?.message || 'QoS unavailable' }));
        wireStateActions(host, { retry: () => loadQos() });
    }
}

