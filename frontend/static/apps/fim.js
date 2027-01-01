// FIM UI – Security → File Integrity Monitoring
import { mountShell } from '../core/ui-shell.js';
import { apiRequest } from '../core/api.js';
import { notify } from '../core/notification-center.js';
import { showConfirm } from '../core/modal.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError } from '../core/logger.js';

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
  const el = document.getElementById('rules-list');
  if (!el) return;
  el.innerHTML = skeletonRows(5);
  try {
    const rules = await apiRequest('/api/fim/rules');
    if (!rules || rules.length === 0) {
      el.innerHTML = emptyState({ icon: 'shield', title: 'No FIM rules', hint: 'Create a rule to monitor files for changes.' });
      return;
    }
    el.innerHTML = rules.map(r => `
    <div class="ui-row" data-id="${r.id}">
      <div class="ui-col">
        <strong>${r.name}</strong> <span class="ui-tag">${r.enabled ? 'enabled' : 'disabled'}</span><br/>
        <span class="ui-muted">${r.path}</span>
        <span class="ui-tag" style="margin-left:8px">${r.worm_enabled ? 'WORM' : ''}</span>
      </div>
      <div class="ui-col">
        <button class="ui-btn small" data-action="baseline" data-id="${r.id}">Baseline</button>
        <button class="ui-btn small" data-action="toggle-worm" data-id="${r.id}">${r.worm_enabled ? 'WORM off' : 'WORM on'}</button>
        <button class="ui-btn small danger" data-action="delete" data-id="${r.id}">Delete</button>
      </div>
    </div>
  `).join('');
  } catch (err) {
    el.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load FIM rules', retry: true });
    wireStateActions(el, { retry: () => loadRules() });
    logError('FIM: could not load rules', err?.detail || err?.message || String(err));
  }
}

async function loadHistory() {
  const el = document.getElementById('history-list');
  if (!el) return;
  el.innerHTML = skeletonRows(5);
  try {
    const hist = await apiRequest('/api/fim/history?limit=100');
    if (!hist || hist.length === 0) {
      el.innerHTML = emptyState({ icon: 'history', title: 'No drift alerts', hint: 'Drift history will appear here after scans.' });
      return;
    }
    el.innerHTML = hist.map(h => `
    <div class="ui-row">
      <div class="ui-col"><span class="ui-tag is-warn">DRIFT</span> ${h.rule_name} → ${h.path} (${h.drift_count} files)</div>
      <div class="ui-col ui-muted">${h.timestamp}</div>
    </div>
  `).join('');
  } catch (err) {
    el.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load drift history', retry: true });
    wireStateActions(el, { retry: () => loadHistory() });
    logError('FIM: could not load drift history', err?.detail || err?.message || String(err));
  }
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
      let ruleName = 'rule';
      try {
        const rules = await apiRequest('/api/fim/rules');
        const r = rules.find(x => x.id === id);
        if (r) ruleName = r.name;
      } catch {}
      const ok = await showConfirm('Delete FIM rule', `Remove "${ruleName}"? This cannot be undone.`, { danger: true });
      if (!ok) return;
      try {
        await apiRequest(`/api/fim/rules/${id}`, {method:'DELETE'});
        notify({ kind: 'success', title: 'FIM rule deleted', message: ruleName });
        loadRules();
      } catch (err) {
        notify({ kind: 'error', title: 'Delete failed', message: err?.detail || err?.message || 'Could not delete rule' });
        logError('FIM: delete rule failed', err?.detail || err?.message || String(err));
      }
    }
  });
}

export function renderFimPage() {
  init();
}