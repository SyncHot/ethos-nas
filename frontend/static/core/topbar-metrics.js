// EthOS NAS — Topbar clock & resource chip (#239: extracted from app.js).
//
// Clock: macOS menu-bar style "Sat 22 Aug 14:05:33" in #topbar-clock.
// Chip: CPU / RAM / host uptime + Process Manager entry in .topbar-right;
// live data comes from the shared /ws/stats stream (the same sampler
// Overview uses). Admin-only like the Process Manager app.

import { isAppVisible } from './registry.js';
import { formatUptime } from './utils.js';
import { getToken } from './api.js';
import { connectWs } from './ws.js';

const _DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const _MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function _updateClock() {
    const el = document.getElementById('topbar-clock'); if (!el) return;
    const d = new Date();
    const p2 = n => String(n).padStart(2, '0');
    el.textContent = `${_DAYS[d.getDay()]} ${d.getDate()} ${_MONTHS[d.getMonth()]}  ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`;
}

function _paintTopbarChip(els, s) {
    if (!s) return;
    const cpu = Math.round(Number(s.cpu_percent) || 0);
    const ram = Math.round(Number(s.memory?.percent) || 0);
    const up = formatUptime(s.uptime_seconds);
    if (els.cpu) els.cpu.textContent = `${cpu}%`;
    if (els.ram) els.ram.textContent = `${ram}%`;
    if (els.up) els.up.textContent = up;
    els.chip.title = `Process Manager — CPU ${cpu}%, RAM ${ram}%, host up ${up}`;
}

// Boots both topbar widgets. Called once from the app.js bootstrap.
export function initTopbarMetrics() {
    setInterval(_updateClock, 1000); _updateClock();

    const chip = document.getElementById('topbar-proc-btn');
    if (!chip) return;
    if (!isAppVisible('processes')) { chip.hidden = true; return; }
    const els = {
        chip,
        cpu: document.getElementById('topbar-cpu'),
        ram: document.getElementById('topbar-ram'),
        up: document.getElementById('topbar-uptime'),
    };
    chip.addEventListener('click', () => { window.openApp('processes'); });
    if (!getToken()) return;
    let ws = null;
    const open = () => {
        if (ws || !getToken() || document.hidden) return;
        ws = connectWs('/ws/stats', (msg) => {
            if (!document.hidden) _paintTopbarChip(els, msg);
        }, { name: 'topbar-stats', isJson: true, heartbeatMs: 25_000 });
    };
    document.addEventListener('visibilitychange', () => {
        if (document.hidden && ws) { ws.close(); ws = null; }
        else if (!document.hidden) open();
    });
    open();
}