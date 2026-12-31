/* Migration Assistant app */

import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';

export function mount(host, ctx){
  mountShell(host, {
    title: 'Migration Assistant',
    subtitle: 'Import shares/users from Synology/QNAP',
    content: async (sectionHost) => {
      sectionHost.innerHTML = `<div class="ui-panel"><h2>Migration Assistant</h2><p>Import shares/users from Synology/QNAP.</p><button id="dry-run">Dry-run</button><pre id="output"></pre></div>`;
      sectionHost.querySelector('#dry-run').onclick = async () => {
        const out = sectionHost.querySelector('#output');
        out.textContent = 'Running...';
        try {
          const r = await ctx.api.post('/api/migration/assistant/dry-run', {source_path: ''});
          out.textContent = JSON.stringify(r, null, 2);
        } catch(e){
          out.textContent = 'Error: '+e;
          logError('migration_assistant dry-run failed', e);
        }
      };
    }
  });
}