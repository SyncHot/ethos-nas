/* Sync Client App — minimal UI for parity ticket #674 */
import { mountShell } from '../core/ui-shell.js';
const API = '/api/sync/client';

function mountSyncClient(host) {
  const state = { jobs: [], paused: {} };

  const el = document.createElement('div');
  el.className = 'ui-app';
  el.innerHTML = `
    <div class="ui-header"><h2>Sync Client</h2><span class="ui-tag">beta</span></div>
    <div class="ui-card">
      <h3>Status</h3>
      <div id="sc-status">Loading…</div>
      <button id="sc-refresh" class="ui-btn">Refresh</button>
      <button id="sc-pair" class="ui-btn">Show Pairing Code</button>
    </div>
    <div class="ui-card">
      <h3>Selective Sync</h3>
      <div id="sc-selective"></div>
    </div>
  `;
  host.appendChild(el);

  async function load() {
    const r = await fetch(API + '/status', { headers: { 'Authorization': 'Bearer ' + (window.apiToken || '') }});
    if (!r.ok) { document.getElementById('sc-status').textContent = 'Error loading status'; return; }
    const data = await r.json();
    state.jobs = data.jobs || [];
    const box = document.getElementById('sc-status');
    if (state.jobs.length === 0) {
      box.innerHTML = '<em>No jobs configured</em>';
    } else {
      box.innerHTML = state.jobs.map(j => `
        <div class="ui-row">
          <strong>${j.name}</strong> <span class="ui-tag ${j.paused?'is-warn':'is-ok'}">${j.paused?'paused':'active'}</span>
          <button data-id="${j.id}" class="sc-toggle ui-btn-sm">${j.paused?'Resume':'Pause'}</button>
        </div>
      `).join('');
    }
    document.querySelectorAll('.sc-toggle').forEach(btn => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const paused = !(state.jobs.find(j=>j.id===id).paused);
        await fetch(API + '/pause', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({job_id:id, paused})});
        load();
      };
    });
  }

  document.getElementById('sc-refresh').onclick = load;
  document.getElementById('sc-pair').onclick = async () => {
    const r = await fetch(API + '/pairing');
    const d = await r.json();
    alert('Pairing code: ' + d.pairing_code);
  };

  load();
}

window.syncClientApp = { mount: mountSyncClient };