// Watch Rules UI
import { mountShell } from '../core/ui-shell.js';
import { apiRequest } from '../core/api.js';

function render() {
  return `
    <div class="ui-shell">
      <div class="ui-title">Watch Folder Rules</div>
      <div class="ui-toolbar">
        <button class="ui-btn small" data-action="refresh">Refresh</button>
        <button class="ui-btn small primary" data-action="new-rule">New rule</button>
      </div>
      <div class="ui-panel" id="rules-list"></div>
      <div class="ui-title" style="margin-top:16px">History</div>
      <div class="ui-panel" id="history-list"></div>
    </div>
  `;
}

async function loadRules() {
  const rules = await apiRequest('/api/watch-rules/rules');
  const el = document.getElementById('rules-list');
  if (!el) return;
  if (!rules || rules.length === 0) {
    el.innerHTML = '<div class="ui-muted">No rules</div>';
    return;
  }
  el.innerHTML = rules.map(r => `
    <div class="ui-row" data-id="${r.id}">
      <div class="ui-col">
        <strong>${r.name}</strong> <span class="ui-tag">${r.enabled ? 'enabled' : 'disabled'}</span><br/>
        <span class="ui-muted">${r.watch_path} / ${r.glob}</span>
      </div>
      <div class="ui-col" style="width:160px;text-align:right">
        <button class="ui-btn small" data-action="toggle" data-id="${r.id}">${r.enabled ? 'Disable' : 'Enable'}</button>
        <button class="ui-btn small danger" data-action="delete" data-id="${r.id}">Delete</button>
      </div>
    </div>
  `).join('');
}

async function loadHistory() {
  const hist = await apiRequest('/api/watch-rules/history?limit=50');
  const el = document.getElementById('history-list');
  if (!el) return;
  if (!hist || hist.length === 0) {
    el.innerHTML = '<div class="ui-muted">No history</div>';
    return;
  }
  el.innerHTML = hist.map(h => `
    <div class="ui-row">
      <div class="ui-col"><span class="ui-tag">${h.status}</span> ${h.rule_name} → ${h.file_path}</div>
      <div class="ui-col ui-muted" style="width:180px;text-align:right">${h.started_at}</div>
    </div>
  `).join('');
}

function init() {
  mountShell('watch-rules', render());
  loadRules();
  loadHistory();
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.getAttribute('data-action');
    if (action === 'refresh') {
      loadRules(); loadHistory();
    } else if (action === 'toggle') {
      const id = btn.getAttribute('data-id');
      const r = await apiRequest('/api/watch-rules/rules').then(rs => rs.find(x => x.id === id));
      await apiRequest(`/api/watch-rules/rules/${id}`, {method:'PATCH', body:{ enabled: !r.enabled }});
      loadRules();
    } else if (action === 'delete') {
      const id = btn.getAttribute('data-id');
      if (confirm('Delete rule?')) {
        await apiRequest(`/api/watch-rules/rules/${id}`, {method:'DELETE'});
        loadRules();
      }
    } else if (action === 'new-rule') {
      const name = prompt('Rule name');
      if (!name) return;
      const path = prompt('Watch path');
      if (!path) return;
      const glob = prompt('Glob', '*');
      await apiRequest('/api/watch-rules/rules', {method:'POST', body:{ name, watch_path: path, glob, actions: [] }});
      loadRules();
    }
  });
}

export function renderWatchRulesPage() {
  init();
}