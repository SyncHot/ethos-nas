// Watch Rules UI
import { mountShell } from '../core/ui-shell.js';
import { apiRequest } from '../core/api.js';
import { notify } from '../core/notification-center.js';
import { showConfirm } from '../core/modal.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError } from '../core/logger.js';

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
  const el = document.getElementById('rules-list');
  if (!el) return;
  el.innerHTML = skeletonRows(5);
  try {
    const rules = await apiRequest('/api/watch-rules/rules');
    if (!rules || rules.length === 0) {
      el.innerHTML = emptyState({ icon: 'folder', title: 'No watch rules', hint: 'Create a rule to monitor folders.' });
      return;
    }
    el.innerHTML = rules.map(r => `
    <div class="ui-row" data-id="${r.id}">
      <div class="ui-col">
        <strong>${r.name}</strong> <span class="ui-tag">${r.enabled ? 'enabled' : 'disabled'}</span><br/>
        <span class="ui-muted">${r.watch_path} / ${r.glob}</span>
      </div>
      <div class="ui-col">
        <button class="ui-btn small" data-action="toggle" data-id="${r.id}">${r.enabled ? 'Disable' : 'Enable'}</button>
        <button class="ui-btn small danger" data-action="delete" data-id="${r.id}">Delete</button>
      </div>
    </div>
  `).join('');
  } catch (err) {
    el.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load watch rules', retry: true });
    wireStateActions(el, { retry: () => loadRules() });
    logError('Watch rules: could not load rules', err?.detail || err?.message || String(err));
  }
}

async function loadHistory() {
  const el = document.getElementById('history-list');
  if (!el) return;
  el.innerHTML = skeletonRows(5);
  try {
    const hist = await apiRequest('/api/watch-rules/history?limit=50');
    if (!hist || hist.length === 0) {
      el.innerHTML = emptyState({ icon: 'history', title: 'No history', hint: 'History will appear here after events.' });
      return;
    }
    el.innerHTML = hist.map(h => `
    <div class="ui-row">
      <div class="ui-col"><span class="ui-tag">${h.status}</span> ${h.rule_name} → ${h.file_path}</div>
      <div class="ui-col ui-muted">${h.started_at}</div>
    </div>
  `).join('');
  } catch (err) {
    el.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load history', retry: true });
    wireStateActions(el, { retry: () => loadHistory() });
    logError('Watch rules: could not load history', err?.detail || err?.message || String(err));
  }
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
      let ruleName = 'rule';
      try {
        const rules = await apiRequest('/api/watch-rules/rules');
        const r = rules.find(x => x.id === id);
        if (r) ruleName = r.name;
      } catch {}
      const ok = await showConfirm('Delete watch rule', `Remove "${ruleName}"? This cannot be undone.`, { danger: true });
      if (!ok) return;
      try {
        await apiRequest(`/api/watch-rules/rules/${id}`, {method:'DELETE'});
        notify({ kind: 'success', title: 'Watch rule deleted', message: ruleName });
        loadRules();
      } catch (err) {
        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete rule' });
        logError('Watch rules: delete rule failed', err?.detail || err?.message || String(err));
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