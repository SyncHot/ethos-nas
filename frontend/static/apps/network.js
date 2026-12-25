// EthOS NAS — Network (interfaces, connection, uplink choice and throughput).
// Firewall state and management live in the Firewall & Access Control app.
import { escapeAttr, escapeHtml, formatBytes, formatSpeed } from '../core/utils.js';
import { apiRequest, isAdmin } from '../core/api.js';
import { poll } from '../core/poller.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { showFormModal } from '../core/modal.js';
import { notify } from '../core/notification-center.js';
import { logError } from '../core/logger.js';
import { mountShell, applyBarWidths } from '../core/ui-shell.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';

let shell = null;
let _thruStop = null;
let _ifaceStop = null;
let _connStop = null;
let _lastIfaces = null;
let _thruMinutes = 30;
let _conn = null;
let _wifiData = null;
let _wifiError = '';
let _wifiLoading = false;
let _wifiScanToken = 0;
let _uplinkError = '';
let _mutationBusy = false;
let _busySsid = '';
let _peersData = null;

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
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'network',
        title: 'Network',
        subtitle: 'Interfaces, LAN/Wi-Fi connection and throughput.',
        icon: 'network',
        sections: [],
        rail: false,
    });
    loadInterfaces();
}

// ── Interfaces ──────────────────────────────────────────────────────────────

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

        const interfaces = Array.isArray(data) ? data : (data.interfaces || []);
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
            ${_connectionCard(netStatus)}
            ${_uplinkCard()}
            ${_wifiCard()}
            ${_peersCard()}
            <div class="ui-toolbar">
                <h2>Interfaces</h2>
                <div class="ui-row">
                    <span class="ui-tag">${interfaces.length} interface${interfaces.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-ifaces data-testid="net-refresh-ifaces">Refresh</button>
                </div>
            </div>
            ${interfaces.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table" data-testid="net-interfaces-table">
                    <thead><tr><th>Interface</th><th>IP</th><th>MAC</th><th>Status</th><th>Speed</th><th class="num">RX</th><th class="num">TX</th><th class="num">Errors</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'network', title: 'No network interfaces found', hint: 'Check the host network configuration.' })}`);

        _wireThroughputWindow(content);
        _wireInterfaceActions(content);
        _wireConnectivityActions(content);
        _wirePeersActions(content);
        applyBarWidths(content);
        _lastIfaces = { t: Date.now(), map: _ifaceCounters(interfaces) };
        _startIfaceRates();
        _startConnectivityPolling();
        loadConnectivity();
        if (isAdmin()) {
            if (_wifiData) renderWifi();
            else loadWifiNetworks({ initial: true });
        }
        loadPeers();
        await loadThroughput(isCurrent);
        if (!isCurrent()) return;
        shell.setStatus(`${interfaces.length} interface(s)`, 'ok');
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
        return `<div class="ui-row" style="justify-content:space-between;gap:8px;flex-wrap:wrap;padding:4px 0;" data-testid="net-peer-row">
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
        ${admin ? `<div class="ui-row" style="margin-top:12px;">
            <button class="ui-btn small${preferred === 'lan' ? ' primary' : ''}" data-uplink-mode="lan" data-testid="net-uplink-lan" ${lanDisabled ? 'disabled' : ''}>Stay on LAN</button>
            <button class="ui-btn small${preferred === 'wifi' ? ' primary' : ''}" data-uplink-mode="wifi" data-testid="net-uplink-wifi" ${wifiDisabled ? 'disabled' : ''}>Use Wi-Fi${lastSsid ? `: ${escapeHtml(lastSsid)}` : ''}</button>
        </div>
        <p class="ui-muted" style="margin-top:8px;" data-testid="net-uplink-fallback-note">LAN remains connected as fallback while Wi-Fi is preferred.</p>`
        : '<p class="ui-muted" style="margin-top:10px;" data-testid="net-uplink-readonly">Only administrators can change the connection mode.</p>'}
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
        _conn = conn;
        _uplinkError = '';
        _renderConnectivity();
        if (isAdmin()) renderWifi();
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
            <canvas id="netThruCanvas" class="ui-canvas"></canvas>
        </div>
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

function _wireInterfaceActions(content) {
    content.querySelector('[data-refresh-ifaces]')?.addEventListener('click', () => loadInterfaces());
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
            _drawSparkline(document.getElementById('netThruCanvas'), points);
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
