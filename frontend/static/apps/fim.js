// FIM UI – Security → File Integrity Monitoring
import { mountShell } from '../core/ui-shell.js';
import { apiRequest } from '../core/api.js';
import { notify } from '../core/notification-center.js';

function render() {
  return `
    <div class="ui-shell">
      <div class="ui-title">File Integrity Monitoring</div>
      <div class="ui-toolbar">
        <button class="ui-btn small primary" data-action="new-rule">New rule</button>
        <button class="ui-btn small" data-action="scan">Run scan now</button>
      </div>
      <div class="ui-panel" id="rules-list"></div>
      <div class="ui-title" style="margin-top:16px">Drift History</div>
      <div class="ui-panel" id="history-list"></div>
    </div>
  `;
}

async function loadRules() {
  const rules = await apiRequest('/api/fim/rules');
  const el = document.getElementById('rules-list');
  if (!el) return;
  if (!rules || rules.length === 0) {
    el.innerHTML = '<div class="ui-muted">No FIM rules</div>';
    return;
  }
  el.innerHTML = rules.map(r => `
    <div class="ui-row" data-id="${r.id}">
      <div class="ui-col">
        <strong>${r.name}</strong> <span class="ui-tag">${r.enabled ? 'enabled' : 'disabled'}</span><br/>
        <span class="ui-muted">${r.path}</span>
        <span class="ui-tag" style="margin-left:8px">${r.worm_enabled ? 'WORM' : ''}</span>
      </div>
      <div class="ui-col" style="width:260px;text-align:right">
        <button class="ui-btn small" data-action="baseline" data-id="${r.id}">Baseline</button>
        <button class="ui-btn small" data-action="toggle-worm" data-id="${r.id}">${r.worm_enabled ? 'WORM off' : 'WORM on'}</button>
        <button class="ui-btn small danger" data-action="delete" data-id="${r.id}">Delete</button>
      </div>
    </div>
  `).join('');
}

async function loadHistory() {
  const hist = await apiRequest('/api/fim/history?limit=100');
  const el = document.getElementById('history-list');
  if (!el) return;
  if (!hist || hist.length === 0) {
    el.innerHTML = '<div class="ui-muted">No drift alerts</div>';
    return;
  }
  el.innerHTML = hist.map(h => `
    <div class="ui-row">
      <div class="ui-col"><span class="ui-tag is-warn">DRIFT</span> ${h.rule_name} → ${h.path} (${h.drift_count} files)</div>
      <div class="ui-col ui-muted" style="width:180px;text-align:right">${h.timestamp}</div>
    </div>
  `).join('');
}

function init() {
  mountShell('fim', render());
  loadRules();
  loadHistory();

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.getAttribute('data-action');
    if (action === 'new-rule') {
      const name = prompt('Rule name');
      if (!name) return;
      const path = prompt('Path to monitor');
      if (!path) return;
      await apiRequest('/api/fim/rules', {method:'POST', body:{ name, path }});
      notify({ kind: 'info', title: 'FIM rule created', message: name });
      loadRules();
    } else if (action === 'scan') {
      const res = await apiRequest('/api/fim/scan', {method:'POST', body:{}});
      notify({ kind: 'info', title: 'FIM scan', message: `${res.alerts} alerts` });
      loadHistory();
    } else if (action === 'baseline') {
      const id = btn.getAttribute('data-id');
      await apiRequest(`/api/fim/rules/${id}/baseline`, {method:'POST', body:{}});
      notify({ kind: 'info', title: 'Baseline', message: 'Baseline computed' });
      loadRules();
    } else if (action === 'toggle-worm') {
      const id = btn.getAttribute('data-id');
      const r = (await apiRequest('/api/fim/rules')).find(x => x.id === id);
      if (!r) return;
      const url = r.worm_enabled ? `/api/fim/rules/${id}/worm/disable` : `/api/fim/rules/${id}/worm/enable`;
      await apiRequest(url, {method:'POST', body:{}});
      notify({ kind: 'info', title: 'WORM', message: r.worm_enabled ? 'disabled' : 'enabled' });
      loadRules();
    } else if (action === 'delete') {
      const id = btn.getAttribute('data-id');
      if (confirm('Delete rule?')) {
        await apiRequest(`/api/fim/rules/${id}`, {method:'DELETE'});
        loadRules();
      }
    }
  });
}

export function renderFimPage() {
  init();
}