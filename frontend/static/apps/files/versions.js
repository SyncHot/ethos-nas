// EthOS NAS — File Manager "Version history" dialog (#452).
// Lists the snapshot generations Backup Manager v2 stored for one file and
// restores a chosen generation next to the current file. The dialog is built
// on the unified modal system (core/modal.js) — no bespoke overlay, no style
// injection. Imports from ../files.js are only read inside function bodies,
// so the import cycle stays safe (same pattern as trash.js / search.js).

import { escapeAttr, escapeHtml } from '../../core/utils.js';
import { apiFetch, readErrorDetail } from '../../core/api.js';
import { addNotification } from '../../core/notification-center.js';
import { showAlert, showConfirm, showFormModal } from '../../core/modal.js';
import { fmRefresh } from '../files.js';

function _fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return `${n} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let v = n / 1024; let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    return `${v.toFixed(1)} ${units[i]}`;
}

function _fmtGeneration(gen) {
    return String(gen || '').replace('T', ' ');
}

/** Open the version-history dialog for one file (context menu entry). */
export async function fmShowFileVersions(path, name) {
    let data;
    try {
        const resp = await apiFetch(`/api/files/versions?path=${encodeURIComponent(path)}`);
        if (!resp.ok) throw new Error(await readErrorDetail(resp, 'Could not load versions'));
        data = await resp.json();
    } catch (err) {
        addNotification(err?.message || String(err), 'error');
        return;
    }
    const versions = data.versions || [];
    if (!versions.length) {
        await showAlert('Version history', `No backup snapshot contains "${name}". Configure a folder backup schedule in Backup Manager to build version history.`);
        return;
    }

    const rows = versions.map((v) => `
        <tr data-testid="fm-versions-row" data-generation="${escapeAttr(v.generation)}" data-schedule="${escapeAttr(v.schedule_id || '')}">
            <td style="padding:6px 8px;border-bottom:1px solid var(--border);">${escapeHtml(_fmtGeneration(v.generation))}</td>
            <td style="padding:6px 8px;border-bottom:1px solid var(--border);">${escapeHtml(v.schedule_name || '')}</td>
            <td style="padding:6px 8px;border-bottom:1px solid var(--border);text-align:right;">${escapeHtml(_fmtSize(v.size))}</td>
            <td style="padding:6px 8px;border-bottom:1px solid var(--border);text-align:right;">
                <button class="ethos-modal-btn ethos-modal-btn-primary" data-testid="fm-versions-restore">Restore</button>
            </td>
        </tr>`).join('');

    await showFormModal({
        title: `Version history — ${name}`,
        width: '560px',
        confirmLabel: 'Close',
        bodyHtml: `
            <p class="ethos-modal-message" style="margin-top:0;">Stored by Backup Manager snapshots. Restoring never overwrites the current file — it is copied back next to it.</p>
            <table style="width:100%;border-collapse:collapse;font-size:13px;"><thead><tr>
                <th style="text-align:left;padding:6px 8px;">Snapshot</th>
                <th style="text-align:left;padding:6px 8px;">Schedule</th>
                <th style="text-align:right;padding:6px 8px;">Size</th>
                <th style="padding:6px 8px;"></th>
            </tr></thead><tbody>${rows}</tbody></table>`,
        onReady(body) {
            body.querySelectorAll('[data-testid="fm-versions-restore"]').forEach((btn) => {
                btn.addEventListener('click', async () => {
                    const row = btn.closest('tr');
                    if (!row) return;
                    const generation = row.dataset.generation || '';
                    const scheduleId = row.dataset.schedule || '';
                    const ok = await showConfirm('Restore version', `Restore "${name}" from snapshot ${generation}? It will be copied back next to the current file.`);
                    if (ok !== true) return;
                    btn.disabled = true;
                    try {
                        const resp = await apiFetch('/api/files/versions/restore', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ path, schedule_id: scheduleId, generation }),
                        });
                        if (!resp.ok) throw new Error(await readErrorDetail(resp, 'Restore failed'));
                        const out = await resp.json();
                        addNotification(`Version restored to ${out.restored_to}`, 'success');
                        fmRefresh();
                    } catch (err) {
                        addNotification(err?.message || String(err), 'error');
                    } finally {
                        btn.disabled = false;
                    }
                });
            });
        },
    });
}
