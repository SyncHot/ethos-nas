/* Cert Manager UI – minimal implementation for unified certificate manager */

import { mountShell } from '/static/core/ui-shell.js';
import { poll } from '/static/core/poller.js';

const state = {
    certs: [],
    selected: null,
};

async function api(path, opts = {}) {
    const res = await fetch(path, { credentials: 'include', ...opts });
    if (!res.ok) throw new Error(await res.text());
    return res.json();
}

async function loadCerts() {
    state.certs = await api('/api/certificates');
    render();
}

function render() {
    const host = document.getElementById('cert-host');
    if (!host) return;
    host.innerHTML = `
        <div class="ui-pane">
            <h3>Certificates</h3>
            <table class="ui-table">
                <thead><tr><th>Service</th><th>Domain</th><th>Type</th><th>Days left</th><th>Actions</th></tr></thead>
                <tbody>
                ${state.certs.map(c => `
                    <tr>
                        <td>${c.service || '-'}</td>
                        <td>${c.domain || '-'}</td>
                        <td>${c.type}</td>
                        <td>${c.days_left ?? '?'}</td>
                        <td><button data-id="${c.id}">View</button></td>
                    </tr>
                `).join('')}
                </tbody>
            </table>
            <div class="ui-form">
                <input id="acme-domain" placeholder="domain.example.com">
                <input id="acme-service" placeholder="core-ui">
                <button id="acme-request">Request ACME</button>
            </div>
            <div class="ui-form">
                <input id="import-service" placeholder="service">
                <input id="import-domain" placeholder="domain">
                <input type="file" id="import-file">
                <button id="import-btn">Import</button>
            </div>
        </div>
    `;
    host.querySelectorAll('button[data-id]').forEach(btn => {
        btn.onclick = () => { state.selected = state.certs.find(c => c.id === btn.dataset.id); alert(JSON.stringify(state.selected, null, 2)); };
    });
    host.querySelector('#acme-request').onclick = async () => {
        const domain = host.querySelector('#acme-domain').value;
        const service = host.querySelector('#acme-service').value || 'core-ui';
        await api('/api/certificates/acme/request', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({domain, service}) });
        await loadCerts();
    };
    host.querySelector('#import-btn').onclick = async () => {
        const fileInput = host.querySelector('#import-file');
        if (!fileInput.files[0]) return;
        const fd = new FormData();
        fd.append('file', fileInput.files[0]);
        fd.append('service', host.querySelector('#import-service').value);
        fd.append('domain', host.querySelector('#import-domain').value);
        await api('/api/certificates/import', { method: 'POST', body: fd });
        await loadCerts();
    };
}

export async function mount(host, ctx) {
    host.id = 'cert-host';
    await loadCerts();
    poll(loadCerts, 15000);
}