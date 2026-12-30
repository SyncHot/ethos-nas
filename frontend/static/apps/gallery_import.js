import { logError } from '../core/logger.js';
const { mountShell } = window.Core.uiShell;

export function mount(host, ctx) {
  const container = document.createElement('div');
  container.className = 'ui-container';
  container.innerHTML = `
    <div class="ui-header"><h1>Import Photos</h1><p>Google Photos / Immich takeout importer</p></div>
    <div class="ui-body">
      <div class="ui-card">
        <label>Source path (zip or folder)</label>
        <input id="src" class="ui-input" placeholder="/mnt/photos/takeout.zip or /mnt/photos/takeout">
        <label>Target library folder</label>
        <input id="tgt" class="ui-input" placeholder="/media/photos">
        <button id="go" class="ui-btn primary">Start import</button>
        <pre id="out" class="ui-pre"></pre>
      </div>
    </div>
  `;
  host.appendChild(container);
  const src = container.querySelector('#src');
  const tgt = container.querySelector('#tgt');
  const out = container.querySelector('#out');
  container.querySelector('#go').addEventListener('click', async () => {
    out.textContent = 'Importing…';
    try {
      const r = await ctx.api.post('/api/gallery/import', { source_path: src.value.trim(), target_folder: tgt.value.trim() });
      out.textContent = JSON.stringify(r, null, 2);
      ctx.notifications.toast('Import finished', 'ok');
    } catch (e) {
      out.textContent = 'Error: ' + e.message;
      ctx.notifications.toast('Import failed', 'error');
      logError('gallery_import failed', e);
    }
  });
}

if (window.__ethosAppMount) {
  window.__ethosAppMount.mount = mount;
}