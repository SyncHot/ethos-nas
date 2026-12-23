// EthOS NAS — Storage (rail: Disks · Partitions · USB)
import { escapeAttr, escapeHtml, formatBytes } from '../core/utils.js';
import { uiIcon } from '../core/icons.js';
import { apiRequest, isAdmin } from '../core/api.js';
import { showConfirm, showFormModal } from '../core/modal.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError } from '../core/logger.js';
import { notify } from '../core/notification-center.js';
import { startTask } from '../core/progress.js';
import { mountShell, applyBarWidths } from '../core/ui-shell.js';

const SECTIONS = [
    { id: 'disks', label: 'Disks', title: 'Physical Disks', subtitle: 'Drives attached to this host.', testId: 'storage-tab-disks' },
    { id: 'partitions', label: 'Partitions', title: 'Mounted Partitions', subtitle: 'Mounted filesystems and their usage.', testId: 'storage-tab-partitions' },
    { id: 'usb', label: 'USB', title: 'USB Storage', subtitle: 'Removable drives, partitions and mount state.', testId: 'storage-tab-usb' },
    { id: 'snapshots', label: 'Snapshots', title: 'Snapshots (btrfs/zfs)', subtitle: 'Browse, restore and roll back filesystem snapshots.', testId: 'storage-tab-snapshots' },
    { id: 'users', label: 'Users', title: 'User Quotas', subtitle: 'Per-account disk usage and quota limits (admin).', testId: 'storage-tab-users' },
    { id: 'nfs', label: 'NFS', title: 'NFS Exports', subtitle: 'EthOS-managed NFS exports (admin).', testId: 'storage-tab-nfs' },
];

let shell = null;
let navToken = 0;
let _usbFilesystems = []; // [{name, value}] — filesystems this host can create

export async function renderStoragePage(body) {
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'storage',
        title: 'Storage',
        subtitle: 'Disks, partitions and removable media.',
        icon: 'disk',
        sections: SECTIONS,
        note: 'Formatting and partition changes are destructive.',
    });
    shell.onSection(_runSection);
    shell.setActive('disks');
}

function _runSection(id) {
    const token = ++navToken;
    const isCurrent = () => token === navToken && shell && shell.root.isConnected;
    const loader = LOADERS[id];
    if (loader) loader(isCurrent);
}

// ════════════════════════════════════════════════════════════════════════════
// Disks
// ════════════════════════════════════════════════════════════════════════════

async function loadDisksTab(isCurrent) {
    const content = shell.view;
    content.innerHTML = skeletonRows(5);
    shell.setStatus('Loading disks…');

    try {
        const data = await apiRequest('/api/storage/disks');
        if (!isCurrent()) return;
        const disks = data.disks || [];

        const cards = disks.map((disk) => {
            const smart = (disk.smart && typeof disk.smart.healthy === 'boolean') ? disk.smart.healthy : null;
            const rotational = typeof disk.rotational === 'boolean' ? disk.rotational : null;
            const kind = rotational === null ? 'USB drive' : (rotational ? 'HDD' : 'SSD');
            const kindIcon = rotational === null ? 'usb' : (rotational ? 'disk' : 'ssd');
            const sizeLabel = disk.size_bytes ? formatBytes(disk.size_bytes) : '—';
            const smartTag = smart === null
                ? '<span class="ui-tag" title="Health is measured by the SMART Health app (smartctl)">SMART —</span>'
                : `<span class="ui-tag ${smart ? 'is-ok' : 'is-bad'}">${smart ? 'Healthy' : 'Warning'}</span>`;
            return `<section class="ui-panel">
                <div class="ui-toolbar">
                    <div class="ui-row">
                        <span class="ui-muted">${uiIcon(kindIcon, 22)}</span>
                        <div>
                            <h2>${escapeHtml(disk.label || disk.model || disk.name)}</h2>
                            <p class="ui-muted path">${escapeHtml(disk.name)}</p>
                        </div>
                    </div>
                    ${smartTag}
                </div>
                <div class="ui-panel-body">
                    <dl class="ui-kv">
                        <div><dt class="ui-kv-key">Size</dt><dd class="ui-kv-value mono">${sizeLabel}</dd></div>
                        <div><dt class="ui-kv-key">Type</dt><dd class="ui-kv-value">${kind}</dd></div>
                        <div><dt class="ui-kv-key">Interface</dt><dd class="ui-kv-value">${escapeHtml(disk.transport || '—')}</dd></div>
                        <div><dt class="ui-kv-key">Partitions</dt><dd class="ui-kv-value">${Number(disk.partitions ?? 0)}</dd></div>
                        <div><dt class="ui-kv-key">Model</dt><dd class="ui-kv-value">${escapeHtml(disk.model || '—')}</dd></div>
                    </dl>
                    ${disk.filesystem ? `<p class="ui-muted ui-panel-body">Filesystem <code class="ui-code">${escapeHtml(disk.filesystem)}</code>${disk.mountpoint ? ` · mounted at <code class="ui-code">${escapeHtml(disk.mountpoint)}</code>` : ''}</p>` : ''}
                </div>
            </section>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('disk', 13)} Physical Disks</h2>
                    <p class="ui-muted">Drives attached to this host.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${disks.length} disk${disks.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-disks data-testid="storage-refresh-disks">${uiIcon('refresh', 12)} Refresh</button>
                </div>
            </div>
            ${disks.length
                ? `<div class="ui-grid">${cards}</div>`
                : emptyState({ icon: 'disk', title: 'No disks detected', hint: 'Attached drives appear here.' })}`;

        content.querySelector('[data-refresh-disks]')?.addEventListener('click', () => _runSection('disks'));
        shell.setStatus(`${disks.length} disk(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(content, { retry: () => _runSection('disks') });
        shell.setStatus('Could not read disks', 'error');
        logError('Storage: disks unavailable', err?.detail || err?.message);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Partitions
// ════════════════════════════════════════════════════════════════════════════

async function loadPartitionsTab(isCurrent) {
    const content = shell.view;
    content.innerHTML = skeletonRows(5);
    shell.setStatus('Loading partitions…');

    try {
        const data = await apiRequest('/api/storage/partitions');
        if (!isCurrent()) return;
        const parts = data.partitions || [];

        const rows = parts.map((part) => {
            const percent = Math.max(0, Math.min(100, Number(part.percent) || 0));
            const tone = percent > 85 ? 'bad' : percent > 60 ? 'warn' : 'ok';
            return `<tr>
                <td class="path">${escapeHtml(part.device)}</td>
                <td class="path">${escapeHtml(part.mountpoint)}</td>
                <td><span class="ui-tag is-info">${escapeHtml(part.fstype || '—')}</span></td>
                <td class="num">${escapeHtml(part.total_human || formatBytes(part.total || 0))}</td>
                <td class="num">${escapeHtml(part.used_human || formatBytes(part.used || 0))}</td>
                <td class="num">${escapeHtml(part.free_human || formatBytes(part.free || 0))}</td>
                <td class="num">
                    <div class="ui-row">
                        <div class="ui-bar" title="${escapeAttr(part.mountpoint)} usage">
                            <div class="ui-bar-fill ${tone}" data-width="${percent}"></div>
                        </div>
                        <span class="ui-tag is-${tone}">${percent}%</span>
                    </div>
                </td>
            </tr>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('partition', 13)} Mounted Partitions</h2>
                    <p class="ui-muted">Mounted filesystems and their usage.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${parts.length} partition${parts.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-partitions data-testid="storage-refresh-partitions">${uiIcon('refresh', 12)} Refresh</button>
                </div>
            </div>
            ${parts.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table">
                    <thead><tr><th>Device</th><th>Mountpoint</th><th>Filesystem</th>
                        <th class="num">Size</th><th class="num">Used</th><th class="num">Free</th><th class="num">Use%</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'partition', title: 'No partitions detected', hint: 'Attached disks have no mounted filesystems.' })}`;

        content.querySelector('[data-refresh-partitions]')?.addEventListener('click', () => _runSection('partitions'));
        applyBarWidths(content);
        shell.setStatus(`${parts.length} mounted partition(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(content, { retry: () => _runSection('partitions') });
        shell.setStatus('Could not read partitions', 'error');
        logError('Storage: partitions unavailable', err?.detail || err?.message);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// USB
// ════════════════════════════════════════════════════════════════════════════

async function loadUsbTab(isCurrent) {
    const content = shell.view;
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading USB devices…');

    try {
        const data = await apiRequest('/api/storage/usb');
        if (!isCurrent()) return;
        const devices = data.usb_devices || [];
        _usbFilesystems = data.supported_filesystems || [];
        // Every USB mutation is admin-gated on the backend (require_admin) —
        // non-admins get read-only metadata, so the action buttons stay hidden
        // instead of ending in a 403 toast (#271).
        const canManage = isAdmin();

        const cards = devices.map((device) => {
            const sizeLabel = device.size_bytes ? formatBytes(device.size_bytes) : '—';
            const partitions = device.partitions || [];
            const partitionRows = partitions.length
                ? partitions.map((part) => {
                    const size = part.size_bytes ? formatBytes(part.size_bytes) : '—';
                    let status;
                    let mountButton = '';
                    if (!part.mountable) {
                        status = `<span class="ui-tag is-warn">${escapeHtml(part.fstype || 'unformatted')}</span>`;
                    } else if (part.mounted) {
                        status = `<span class="ui-tag is-ok">${escapeHtml(part.mountpoint)}</span>`;
                        mountButton = `<button class="ui-btn small" data-class="usb-unmount" data-device="${escapeAttr(part.device)}" data-testid="usb-unmount-${escapeAttr(part.name)}">Unmount</button>`;
                    } else {
                        status = `<span class="ui-tag is-warn">Not mounted${part.last_mountpoint ? ` (was ${escapeHtml(part.last_mountpoint)})` : ''}</span>`;
                        mountButton = `<button class="ui-btn small primary" data-class="usb-mount" data-device="${escapeAttr(part.device)}" data-folder="${escapeAttr(part.last_mountpoint || part.label || (`usb_${part.name}`))}" data-testid="usb-mount-${escapeAttr(part.name)}">Mount</button>`;
                    }
                    return `<div class="ui-list-row">
                        <span class="ui-tag">${escapeHtml(part.name)}</span>
                        ${part.label ? `<span>${escapeHtml(part.label)}</span>` : ''}
                        ${part.mountable ? `<span class="ui-tag is-info">${escapeHtml(part.fstype || '—')}</span>` : ''}
                        <span class="ui-tag">${size}</span>
                        ${part.managed ? '<span class="ui-tag is-ok">Persistent</span>' : ''}
                        <span class="ui-list-row-main">${status}</span>
                        ${canManage ? mountButton : ''}
                        ${canManage && part.mountable ? `<button class="ui-btn small" data-class="usb-relabel" data-device="${escapeAttr(part.device)}" data-label="${escapeAttr(part.label || '')}" data-fstype="${escapeAttr(part.fstype || '')}" data-testid="usb-relabel-${escapeAttr(part.name)}">Rename</button>` : ''}
                        ${canManage ? `<button class="ui-btn small" data-class="usb-format" data-device="${escapeAttr(part.device)}" data-name="${escapeAttr(part.name)}" data-fstype="${escapeAttr(part.fstype || '')}" data-testid="usb-format-${escapeAttr(part.name)}">Format</button>` : ''}
                        ${canManage ? `<button class="ui-btn small danger" data-class="usb-delete" data-device="${escapeAttr(part.device)}" data-testid="usb-delete-${escapeAttr(part.name)}">Delete</button>` : ''}
                    </div>`;
                }).join('')
                : `<p class="ui-callout">No partition table${canManage ? ' — use Partition or Initialize to set this drive up' : ''}.</p>`;

            return `<section class="ui-panel">
                <div class="ui-toolbar">
                    <div class="ui-row">
                        <span class="ui-muted">${uiIcon('usb', 24)}</span>
                        <div>
                            <h2>${escapeHtml(device.label || device.model || device.name)}</h2>
                            <p class="ui-muted path">${escapeHtml(device.device)} · ${sizeLabel}</p>
                        </div>
                    </div>
                    ${canManage ? `<div class="ui-row">
                        <button class="ui-btn small" data-class="usb-addpart" data-device="${escapeAttr(device.device)}" data-name="${escapeAttr(device.name)}" data-testid="usb-addpart-${escapeAttr(device.name)}">${uiIcon('plus', 12)} Partition</button>
                        <button class="ui-btn small danger" data-class="usb-init" data-device="${escapeAttr(device.device)}" data-name="${escapeAttr(device.name)}" data-testid="usb-init-${escapeAttr(device.name)}">${uiIcon('refresh', 12)} Initialize</button>
                    </div>` : ''}
                </div>
                <div class="ui-panel-body ui-list">${partitionRows}</div>
            </section>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('usb', 13)} USB Storage Devices</h2>
                    <p class="ui-muted">Removable drives, partitions and mount state.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${devices.length} device${devices.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-usb data-testid="storage-refresh-usb">${uiIcon('refresh', 12)} Refresh</button>
                </div>
            </div>
            ${devices.length
                ? `<div class="ui-grid">${cards}</div>`
                : emptyState({ icon: 'usb', title: 'No USB storage connected', hint: 'Plug a drive in and refresh this view.' })}`;

        _wireUsbActions(content);
        content.querySelector('[data-refresh-usb]')?.addEventListener('click', () => _runSection('usb'));
        shell.setStatus(`${devices.length} USB device(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(content, { retry: () => _runSection('usb') });
        shell.setStatus('Could not read USB devices', 'error');
        logError('Storage: USB devices unavailable', err?.detail || err?.message);
    }
}

function _wireUsbActions(content) {
    content.querySelectorAll('[data-class="usb-mount"]').forEach((btn) => {
        btn.addEventListener('click', () => usbMountAction(btn));
    });
    content.querySelectorAll('[data-class="usb-unmount"]').forEach((btn) => {
        btn.addEventListener('click', () => usbUnmountAction(btn));
    });
    content.querySelectorAll('[data-class="usb-relabel"]').forEach((btn) => {
        btn.addEventListener('click', () => openRelabelDialog(btn.dataset.device, btn.dataset.label || '', btn.dataset.fstype || ''));
    });
    content.querySelectorAll('[data-class="usb-format"]').forEach((btn) => {
        btn.addEventListener('click', () => openFormatDialog(btn.dataset.device, btn.dataset.name || btn.dataset.device, btn.dataset.fstype || ''));
    });
    content.querySelectorAll('[data-class="usb-delete"]').forEach((btn) => {
        btn.addEventListener('click', () => usbDeletePartitionAction(btn));
    });
    content.querySelectorAll('[data-class="usb-addpart"]').forEach((btn) => {
        btn.addEventListener('click', () => openPartitionDialog(btn.dataset.device, btn.dataset.name));
    });
    content.querySelectorAll('[data-class="usb-init"]').forEach((btn) => {
        btn.addEventListener('click', () => openInitDialog(btn.dataset.device, btn.dataset.name));
    });
}

const LOADERS = {
    disks: loadDisksTab,
    partitions: loadPartitionsTab,
    usb: loadUsbTab,
    snapshots: loadSnapshotsTab,
    users: loadUsersTab,
    nfs: loadNfsTab,
};

// ════════════════════════════════════════════════════════════════════════════
// Users (quotas)
// ════════════════════════════════════════════════════════════════════════════

function _quotaTone(percent) {
    if (percent > 85) return 'bad';
    if (percent > 60) return 'warn';
    return 'ok';
}

async function loadUsersTab(isCurrent) {
    const content = shell.view;
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading user usage…');

    try {
        const data = await apiRequest('/api/users/usage');
        if (!isCurrent()) return;
        const users = data.users || [];

        const rows = users.map((user) => {
            const quota = Number(user.quota_bytes) || 0;
            const used = Number(user.used_bytes) || 0;
            const percent = quota > 0 ? Math.max(0, Math.min(100, Math.round((used / quota) * 100))) : 0;
            const tone = _quotaTone(percent);
            const quotaCell = quota > 0
                ? `<td class="num">${escapeHtml(formatBytes(quota))}</td>
                   <td class="num">
                       <div class="ui-row">
                           <div class="ui-bar" title="${escapeAttr(user.username)} quota usage">
                               <div class="ui-bar-fill ${tone}" data-width="${percent}"></div>
                           </div>
                           <span class="ui-tag is-${tone}">${percent}%</span>
                       </div>
                   </td>`
                : `<td class="num"><span class="ui-muted">unlimited</span></td><td class="num"><span class="ui-muted">—</span></td>`;
            return `<tr data-testid="storage-users-row-${escapeAttr(user.username)}">
                <td>${uiIcon('users', 13)} ${escapeHtml(user.username)}</td>
                <td><span class="ui-tag ${user.role === 'admin' ? 'is-warn' : 'is-info'}">${escapeHtml(user.role || 'user')}</span></td>
                <td class="num">${escapeHtml(formatBytes(used))}</td>
                ${quotaCell}
            </tr>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('users', 13)} User Quotas</h2>
                    <p class="ui-muted">Home directory + recycle bin usage per account. Limits are set in Settings → Users.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${users.length} account${users.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-users data-testid="storage-refresh-users">${uiIcon('refresh', 12)} Refresh</button>
                </div>
            </div>
            ${users.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table">
                    <thead><tr><th>User</th><th>Role</th><th class="num">Used</th><th class="num">Quota</th><th class="num">Use%</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'users', title: 'No accounts', hint: 'Create an account first.' })}`;

        content.querySelector('[data-refresh-users]')?.addEventListener('click', () => _runSection('users'));
        applyBarWidths(content);
        shell.setStatus(`${users.length} account(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        const detail = err?.detail || err?.message || 'Unknown error';
        content.innerHTML = errorState({ detail: err?.status === 403 ? 'Admin access required — quotas are visible to admins only.' : detail });
        wireStateActions(content, { retry: () => _runSection('users') });
        shell.setStatus('Could not read user usage', 'error');
        logError('Storage: user usage unavailable', detail);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// USB dialogs
// ════════════════════════════════════════════════════════════════════════════

function fsSelectHtml(name, current) {
    const options = _usbFilesystems.length ? _usbFilesystems : [{ name: 'ext4', value: 'ext4' }];
    return `<select class="ethos-modal-input" name="${name}" aria-label="${name}" style="margin-top:4px;">`
        + options.map((fs) => `<option value="${escapeAttr(fs.value)}"${fs.value === current ? ' selected' : ''}>${escapeHtml(fs.name)}</option>`).join('')
        + '</select>';
}

function labelInputHtml(name) {
    return `<input class="ethos-modal-input" name="${name}" maxlength="16" placeholder="Volume label (optional)" style="margin-top:4px;">`;
}

const FIELD_LABEL = 'font-size:12px;color:var(--text-2);opacity:.75;margin-bottom:0;';
const FIELD_DANGER = 'margin:0 0 14px;font-size:13px;color:var(--ui-bad);font-weight:600;';
const FIELD_NOTE = 'margin:12px 0 0;font-size:11px;color:var(--text-3);line-height:1.5;';

// Long mkfs/parted work runs synchronously server-side (backend blocks the
// response until it finishes) — surface every USB mutation in the shared task
// panel so the user sees the operation is alive (#272).
const USB_ACTION_TITLE = {
    '/api/storage/usb/format': 'Formatting',
    '/api/storage/usb/relabel': 'Renaming label on',
    '/api/storage/usb/partition': 'Partitioning',
    '/api/storage/usb/init': 'Initializing',
    '/api/storage/usb/delete-partition': 'Deleting partition on',
};

async function usbPostAction(url, payload, successMessage) {
    const verb = USB_ACTION_TITLE[url] || 'Working on';
    const task = startTask({
        appId: 'storage',
        title: `${verb} ${payload.device || ''}`.trim(),
        detail: 'This can take a while for large drives…',
        testIdPrefix: 'usb-op',
    });
    try {
        await apiRequest(url, { method: 'POST', body: payload });
        task.finish('done', { detail: successMessage });
        notify({ kind: 'success', message: successMessage });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        task.finish('failed', { detail: msg });
        logError(`Storage: ${url} failed`, msg);
        notify({ kind: 'error', message: msg });
        _runSection('usb');
        return false;
    }
    _runSection('usb');
    return true;
}

async function openFormatDialog(device, devName, currentFstype = '') {
    const values = await showFormModal({
        title: `Format ${devName}`,
        danger: true,
        confirmLabel: 'Format',
        bodyHtml: `
            <p style="${FIELD_DANGER}">${uiIcon('alert', 14)} All data on ${escapeHtml(device)} will be permanently erased.</p>
            <div style="${FIELD_LABEL}">Filesystem</div>
            ${fsSelectHtml('fstype', currentFstype)}
            <div style="margin-top:12px;${FIELD_LABEL}">Label</div>
            ${labelInputHtml('label')}
            <p style="${FIELD_NOTE}">If the volume is mounted it will be unmounted, reformatted and remounted automatically.</p>`,
    });
    if (!values) return;
    await usbPostAction('/api/storage/usb/format', {
        device, fstype: values.fstype, label: (values.label || '').trim(),
    }, `Formatted ${device} as ${values.fstype}`);
}

async function openRelabelDialog(device, currentLabel, fstype) {
    const fs = _usbFilesystems.find((item) => item.value === fstype);
    const maxLength = fs ? fs.max_label : 16;
    const values = await showFormModal({
        title: `Rename ${device}`,
        confirmLabel: 'Rename',
        bodyHtml: `
            <div style="${FIELD_LABEL}">New volume label</div>
            <input class="ethos-modal-input" name="label" maxlength="${maxLength}" value="${escapeAttr(currentLabel)}" placeholder="Volume label" style="margin-top:4px;">
            <p style="${FIELD_NOTE}">Letters, digits, dot and dash only (max ${maxLength} chars). No data is touched — if the volume is mounted it is briefly unmounted and remounted at the same path.</p>`,
    });
    if (!values) return;
    const label = (values.label || '').trim();
    if (!label) {
        notify({ kind: 'error', message: 'Label must not be empty' });
        return;
    }
    await usbPostAction('/api/storage/usb/relabel', { device, label }, `Renamed ${device} to “${label}”`);
}

async function openPartitionDialog(diskDevice, diskName) {
    const values = await showFormModal({
        title: `New partition — ${diskName}`,
        confirmLabel: 'Create',
        bodyHtml: `
            <p style="margin:0 0 14px;font-size:13px;color:var(--text-2);line-height:1.6;">A new partition will be created in the free space of <strong>${escapeHtml(diskDevice)}</strong>, formatted and mounted persistently (auto-mount on boot).</p>
            <div style="${FIELD_LABEL}">Size (GB) — leave empty to use all remaining free space</div>
            <input class="ethos-modal-input" name="size_gb" type="number" min="1" step="0.5" placeholder="all remaining free space" style="margin-top:4px;">
            <div style="margin-top:12px;${FIELD_LABEL}">Filesystem</div>
            ${fsSelectHtml('fstype', 'ext4')}
            <div style="margin-top:12px;${FIELD_LABEL}">Label</div>
            ${labelInputHtml('label')}`,
    });
    if (!values) return;
    const sizeGb = values.size_gb ? parseFloat(values.size_gb) : null;
    await usbPostAction('/api/storage/usb/partition', {
        device: diskDevice, size_gb: sizeGb, fstype: values.fstype, label: (values.label || '').trim(), auto_mount: true,
    }, `Created ${values.fstype} partition on ${diskDevice}`);
}

async function openInitDialog(diskDevice, diskName) {
    const ok = await showConfirm(
        'Initialize USB disk',
        `This wipes EVERYTHING on ${diskDevice}: all partitions and all data are permanently destroyed, then a fresh GPT table with one full-size volume is created. Continue?`,
    );
    if (!ok) return;

    const values = await showFormModal({
        title: `Initialize ${diskName}`,
        danger: true,
        confirmLabel: 'Wipe & Initialize',
        bodyHtml: `
            <p style="${FIELD_DANGER}">${uiIcon('alert', 14)} All partitions and data on ${escapeHtml(diskDevice)} will be destroyed.</p>
            <div style="${FIELD_LABEL}">Filesystem for the new volume</div>
            ${fsSelectHtml('fstype', 'ext4')}
            <div style="margin-top:12px;${FIELD_LABEL}">Label</div>
            ${labelInputHtml('label')}`,
    });
    if (!values) return;
    await usbPostAction('/api/storage/usb/init', {
        device: diskDevice, fstype: values.fstype, label: (values.label || '').trim(), auto_mount: true,
    }, `Initialized ${diskDevice} as ${values.fstype}`);
}

async function usbDeletePartitionAction(btn) {
    const device = btn.dataset.device;
    const ok = await showConfirm(
        'Delete partition',
        `Delete ${device}? The partition is removed from the disk and ALL data on it is permanently erased.`,
    );
    if (!ok) return;

    const previous = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = 'Deleting...';
    const done = await usbPostAction('/api/storage/usb/delete-partition', { device }, `Deleted partition ${device}`);
    if (!done) {
        btn.disabled = false;
        btn.innerHTML = previous;
    }
}

async function usbMountAction(btn) {
    const device = btn.dataset.device;
    const values = await showFormModal({
        title: 'Mount USB drive',
        confirmLabel: 'Mount',
        bodyHtml: `
            <p style="margin:0 0 14px;font-size:13px;color:var(--text-2);line-height:1.6;">Mount ${escapeHtml(device)} permanently? An entry with the nofail option is added to /etc/fstab: the drive mounts automatically on every boot, and if it is disconnected at boot time the system still starts normally.</p>
            <div style="${FIELD_LABEL}">Folder name under /mnt</div>
            <input class="ethos-modal-input" name="folder" maxlength="40" value="${escapeAttr(btn.dataset.folder || '')}" placeholder="e.g. Backups — stable across re-mounts" style="margin-top:4px;">
            <p style="${FIELD_NOTE}">The same folder is reused on every mount of this drive, so backup jobs can target a fixed path.</p>`,
    });
    if (!values) return;

    const previous = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = 'Mounting...';
    try {
        const result = await apiRequest('/api/storage/usb/mount', {
            method: 'POST',
            body: { device, folder: (values.folder || '').trim() || null },
        });
        notify({ kind: 'success', message: `Mounted ${device} at ${result.mountpoint}` });
    } catch (err) {
        logError('Storage: USB mount failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Mount failed' });
        btn.disabled = false;
        btn.innerHTML = previous;
        return;
    }
    _runSection('usb');
}

async function usbUnmountAction(btn) {
    const device = btn.dataset.device;
    const ok = await showConfirm(
        'Unmount USB drive',
        `Unmount ${device} permanently? The drive is unmounted now and its /etc/fstab entries are removed, so it will not be mounted automatically on the next boot.`,
    );
    if (!ok) return;

    const previous = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = 'Unmounting...';
    try {
        await apiRequest('/api/storage/usb/unmount', { method: 'POST', body: { device } });
        notify({ kind: 'success', message: `Unmounted ${device}` });
    } catch (err) {
        logError('Storage: USB unmount failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Unmount failed' });
        btn.disabled = false;
        btn.innerHTML = previous;
        return;
    }
    _runSection('usb');
}

// ════════════════════════════════════════════════════════════════════════
// Snapshots (btrfs/zfs) — #144
// ════════════════════════════════════════════════════════════════════════

function _snapDate(epochSeconds) {
    if (!epochSeconds) return '—';
    const d = new Date(epochSeconds * 1000);
    return Number.isNaN(d.getTime()) ? String(epochSeconds) : d.toLocaleString();
}

async function loadSnapshotsTab(isCurrent) {
    const content = shell.view;
    // The whole /api/storage/snapshots* surface is admin-only (require_admin).
    // Show the Users-tab pattern message instead of firing a request that ends
    // in a raw 403 error card (#271).
    if (!isAdmin()) {
        content.innerHTML = errorState({ detail: 'Admin access required — snapshots are managed by admins only.' });
        shell.setStatus('');
        return;
    }
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading snapshots…');
    try {
        const data = await apiRequest('/api/storage/snapshots');
        if (!isCurrent()) return;
        const volumes = data.volumes || [];
        if (!volumes.length) {
            content.innerHTML = emptyState({
                icon: 'camera',
                title: 'No btrfs/zfs volumes detected',
                hint: 'Snapshots need a mounted btrfs or zfs filesystem. Mount one (or attach the pool) and reopen this tab.',
            });
            shell.setStatus('');
            return;
        }
        const options = volumes.map((v) =>
            `<option value="${escapeAttr(v.mountpoint)}">${escapeHtml(v.mountpoint)} — ${escapeHtml(v.fstype)} (${escapeHtml(v.source)})</option>`,
        ).join('');
        content.innerHTML = `
            <div class="ui-panel" style="margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
                <label for="storage-snap-volume" style="font-size:12px;color:var(--text-2);">Volume</label>
                <select id="storage-snap-volume" class="ethos-modal-input" aria-label="Volume" data-testid="storage-snap-volume" style="min-width:320px;">${options}</select>
                <button class="ui-btn small" data-class="snap-refresh" data-testid="storage-snap-refresh">Refresh</button>
            </div>
            <div id="storage-snap-list" data-testid="storage-snap-list"></div>`;
        const select = content.querySelector('#storage-snap-volume');
        const loadList = async () => {
            const listEl = content.querySelector('#storage-snap-list');
            if (!listEl) return;
            listEl.innerHTML = skeletonRows(3);
            try {
                const items = await apiRequest(`/api/storage/snapshots/items?${new URLSearchParams({ mountpoint: select.value })}`);
                if (!isCurrent()) return;
                _renderSnapshotList(listEl, items.snapshots || [], select.value);
            } catch (err) {
                if (!isCurrent()) return;
                listEl.innerHTML = errorState({ detail: err?.detail || err?.message || 'Failed to list snapshots' });
                wireStateActions(listEl, { retry: loadList });
            }
        };
        select.addEventListener('change', loadList);
        content.querySelector('[data-class="snap-refresh"]').addEventListener('click', loadList);
        await loadList();
        shell.setStatus('');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Failed to load snapshots' });
        wireStateActions(content, { retry: () => _runSection('snapshots') });
        shell.setStatus('');
    }
}

function _renderSnapshotList(listEl, snapshots, mountpoint) {
    if (!snapshots.length) {
        listEl.innerHTML = emptyState({ icon: 'camera', title: 'No snapshots on this volume', hint: 'Create one with your snapshot tool (snapper/timeshift/zfs auto-snap) — it will show up here.' });
        return;
    }
    const rows = snapshots.map((snap) => `
        <tr data-testid="storage-snap-row-${escapeAttr(snap.name)}">
            <td style="font-weight:600;">${escapeHtml(snap.name)}</td>
            <td><span class="ui-tag ${snap.type === 'snapshot' ? 'is-info' : ''}">${escapeHtml(snap.type)}</span></td>
            <td>${escapeHtml(_snapDate(snap.created))}</td>
            <td>${snap.size_bytes != null ? escapeHtml(formatBytes(snap.size_bytes)) : '—'}</td>
            <td style="text-align:right;white-space:nowrap;">
                <button class="ui-btn small" data-class="snap-browse" data-mount="${escapeAttr(mountpoint)}" data-snap="${escapeAttr(snap.name)}" data-testid="storage-snap-browse-${escapeAttr(snap.name)}">Browse &amp; restore</button>
                <button class="ui-btn small" data-class="snap-rollback" data-mount="${escapeAttr(mountpoint)}" data-snap="${escapeAttr(snap.name)}" data-testid="storage-snap-rollback-${escapeAttr(snap.name)}">Rollback</button>
            </td>
        </tr>`).join('');
    listEl.innerHTML = `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table">
        <thead><tr><th>Name</th><th>Type</th><th>Created</th><th>Size</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
    </table></div></div>`;
    listEl.querySelectorAll('[data-class="snap-browse"]').forEach((btn) => {
        btn.addEventListener('click', () => openSnapshotBrowseDialog(btn.dataset.mount, { name: btn.dataset.snap }));
    });
    listEl.querySelectorAll('[data-class="snap-rollback"]').forEach((btn) => {
        btn.addEventListener('click', () => snapshotRollbackAction(btn.dataset.mount, btn.dataset.snap));
    });
}

function _snapBrowseHtml(data, mountpoint, snapName, curPath) {
    const rows = data.entries.map((entry) => {
        const rel = curPath ? `${curPath}/${entry.name}` : entry.name;
        const check = `<input type="checkbox" name="sel" value="${escapeAttr(rel)}" data-testid="snap-sel-${escapeAttr(rel)}">`;
        const nameCell = entry.is_dir
            ? `<a href="#" class="snap-dir-link" data-rel="${escapeAttr(rel)}" style="color:var(--text-1);font-weight:600;">${uiIcon('folder', 14)} ${escapeHtml(entry.name)}/</a>`
            : `${uiIcon('fileText', 14)} ${escapeHtml(entry.name)}`;
        return `<tr>
            <td style="width:28px;">${check}</td>
            <td>${nameCell}</td>
            <td>${entry.is_dir ? '—' : escapeHtml(formatBytes(entry.size_bytes || 0))}</td>
            <td>${escapeHtml(_snapDate(entry.modified))}</td>
        </tr>`;
    }).join('');
    const parent = curPath.includes('/') ? curPath.slice(0, curPath.lastIndexOf('/')) : '';
    return `
        <div style="display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap;">
            <button class="ui-btn small" data-class="snap-up" data-parent="${escapeAttr(parent)}" ${curPath ? '' : 'disabled'}>↑ Up</button>
            <span class="ui-tag is-info">${escapeHtml(mountpoint)}@${escapeHtml(snapName)}</span>
            <span data-class="snap-path" style="font-size:12px;color:var(--text-2);">/${escapeHtml(curPath || '')}</span>
        </div>
        <div data-class="snap-entries" class="ui-table-wrap" style="max-height:300px;overflow:auto;">
            ${data.entries.length ? `<table class="ui-table">
                <thead><tr><th></th><th>Name</th><th>Size</th><th>Modified</th></tr></thead>
                <tbody>${rows}</tbody></table>`
                : '<p class="ui-callout">Empty directory.</p>'}
        </div>
        ${data.truncated ? '<p class="ui-callout">Listing truncated — narrow the folder and browse again.</p>' : ''}
        <label for="snap-dest" style="display:block;margin-top:12px;font-size:12px;color:var(--text-2);">Restore selected items into</label>
        <input id="snap-dest" class="ethos-modal-input" name="dest" value="${escapeAttr(mountpoint)}" data-testid="snap-dest" style="width:100%;margin-top:4px;">
        <p style="margin:8px 0 0;font-size:12px;color:var(--text-2);line-height:1.5;">Files are copied back into the live volume — the snapshot itself is never modified.</p>`;
}

async function openSnapshotBrowseDialog(mountpoint, snap) {
    const fetchDir = (path) => apiRequest(`/api/storage/snapshots/browse?${new URLSearchParams({ mountpoint, snapshot: snap.name, path })}`);
    let first;
    try {
        first = await fetchDir('');
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || err?.message || 'Cannot open snapshot' });
        return;
    }
    let modalBody = null;
    const wireBody = (body) => {
        modalBody = body;
        const navigate = async (path) => {
            try {
                const data = await fetchDir(path);
                if (!body.isConnected) return;
                const fresh = document.createElement('div');
                fresh.innerHTML = _snapBrowseHtml(data, mountpoint, snap.name, path);
                const oldEntries = body.querySelector('[data-class="snap-entries"]');
                const oldUp = body.querySelector('[data-class="snap-up"]');
                const oldPath = body.querySelector('[data-class="snap-path"]');
                if (oldEntries) oldEntries.replaceWith(fresh.querySelector('[data-class="snap-entries"]'));
                if (oldUp) oldUp.replaceWith(fresh.querySelector('[data-class="snap-up"]'));
                if (oldPath) oldPath.replaceWith(fresh.querySelector('[data-class="snap-path"]'));
                wireBody(body);
            } catch (err) {
                notify({ kind: 'error', message: err?.detail || err?.message || 'Cannot list directory' });
            }
        };
        body.querySelectorAll('.snap-dir-link').forEach((link) => {
            link.addEventListener('click', (e) => { e.preventDefault(); navigate(link.dataset.rel); });
        });
        const upBtn = body.querySelector('[data-class="snap-up"]');
        if (upBtn && !upBtn.dataset.wired) {
            upBtn.dataset.wired = '1';
            upBtn.addEventListener('click', () => navigate(upBtn.dataset.parent || ''));
        }
    };
    showFormModal({
        title: `Restore from ${snap.name}`,
        width: '640px',
        confirmLabel: 'Restore selected',
        bodyHtml: _snapBrowseHtml(first, mountpoint, snap.name, ''),
        onReady: (body) => wireBody(body),
        onSubmit: async (_values, { setError, close }) => {
            if (!modalBody) return;
            const checked = [...modalBody.querySelectorAll('input[name="sel"]:checked')].map((el) => el.value);
            if (!checked.length) { setError('Select at least one file or folder.'); return; }
            const dest = (modalBody.querySelector('input[name="dest"]')?.value || '').trim();
            if (!dest) { setError('Enter a destination directory.'); return; }
            try {
                const res = await apiRequest('/api/storage/snapshots/restore', {
                    method: 'POST',
                    body: { mountpoint, snapshot: snap.name, paths: checked, dest },
                });
                close();
                notify({ kind: 'success', message: `Restoring ${checked.length} item${checked.length === 1 ? '' : 's'} from ${snap.name}…` });
                await _trackSnapshotOp(res.op_id, checked.length);
            } catch (err) {
                setError(err?.detail || err?.message || 'Restore failed');
            }
        },
    });
}

async function _trackSnapshotOp(opId, itemCount) {
    const task = startTask({
        appId: 'storage',
        title: `Restoring ${itemCount} item${itemCount === 1 ? '' : 's'}…`,
        total: itemCount,
        testIdPrefix: 'snap-op',
    });
    try {
        let delayMs = 400;
        for (;;) {
            await new Promise((r) => setTimeout(r, delayMs));
            delayMs = 1000;
            const snap = await apiRequest(`/api/storage/snapshots/ops/${opId}`);
            if (snap.status !== 'running') {
                task.finish(snap.failed > 0 ? 'failed' : 'done', {
                    percent: 100,
                    detail: snap.failed > 0
                        ? `${snap.failed} of ${snap.total} items failed`
                        : `Restored ${snap.succeeded} item${snap.succeeded === 1 ? '' : 's'}`,
                });
                if (snap.failed > 0) notify({ kind: 'error', message: `Snapshot restore: ${snap.failed} item(s) failed` });
                return snap;
            }
            task.update({
                percent: snap.percent,
                index: snap.index,
                total: snap.total,
                detail: snap.current || 'Restoring…',
                bytesDone: snap.bytes_done,
                bytesTotal: snap.bytes_total,
            });
        }
    } catch (err) {
        task.finish('failed', { detail: err?.detail || err?.message || 'Restore tracking failed' });
        logError('Storage: snapshot restore tracking failed', err?.detail || err?.message);
    }
}

async function snapshotRollbackAction(mountpoint, snapName) {
    const ok = await showConfirm(
        'Roll back volume',
        `Roll ${mountpoint} back to snapshot '${snapName}'? Everything written after this snapshot is discarded on the live volume. A safety snapshot of the current state is taken first when possible. This cannot be undone from the UI.`,
    );
    if (!ok) return;
    try {
        await apiRequest('/api/storage/snapshots/rollback', {
            method: 'POST',
            body: { mountpoint, snapshot: snapName, confirm: true },
        });
        notify({ kind: 'success', message: `Rolled ${mountpoint} back to '${snapName}'` });
    } catch (err) {
        logError('Storage: snapshot rollback failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Rollback failed' });
        return;
    }
    _runSection('snapshots');
}

// ════════════════════════════════════════════════════════════════════════════
// NFS exports (admin)
// ════════════════════════════════════════════════════════════════════════════

async function loadNfsTab(isCurrent) {
    const content = shell.view;
    // The whole /api/shares/nfs* surface is admin-only (require_admin).
    if (!isAdmin()) {
        content.innerHTML = errorState({ detail: 'Admin access required — NFS exports are managed by admins only.' });
        shell.setStatus('');
        return;
    }
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading NFS exports…');
    try {
        const data = await apiRequest('/api/shares/nfs');
        if (!isCurrent()) return;
        const exports = data.exports || [];
        const status = data.status || {};

        const statusTag = !status.nfs_installed
            ? `<span class="ui-tag is-bad" data-testid="storage-nfs-status">NFS server missing</span>`
            : status.active
                ? `<span class="ui-tag is-ok" data-testid="storage-nfs-status">Active</span>`
                : `<span class="ui-tag is-warn" data-testid="storage-nfs-status">Installed, not running</span>`;

        const rows = exports.map((exp) => `
            <tr data-testid="storage-nfs-row-${escapeAttr(exp.id)}">
                <td><code class="ui-code">${escapeHtml(exp.path)}</code></td>
                <td>${(exp.clients || []).map((c) => `<span class="ui-tag">${escapeHtml(c)}</span>`).join(' ')}</td>
                <td>${exp.enabled
                    ? `<span class="ui-tag is-ok">enabled</span>`
                    : `<span class="ui-tag is-warn">disabled</span>`}</td>
                <td style="text-align:right;white-space:nowrap;">
                    <button class="ui-btn small" data-nfs-toggle="${escapeAttr(exp.id)}" data-enabled="${exp.enabled ? '0' : '1'}" data-testid="storage-nfs-toggle-${escapeAttr(exp.id)}">${exp.enabled ? 'Disable' : 'Enable'}</button>
                    <button class="ui-btn small danger" data-nfs-delete="${escapeAttr(exp.id)}" data-path="${escapeAttr(exp.path)}" data-testid="storage-nfs-delete-${escapeAttr(exp.id)}">Delete</button>
                </td>
            </tr>`).join('');

        content.innerHTML = `
            <div class="ui-panel" style="margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
                ${statusTag}
                ${!status.nfs_installed
                    ? `<span class="ui-muted" style="font-size:12px;">The NFS server package is missing — EthOS can install it through its privileged helper.</span>
                       <button class="ui-btn small primary" data-install-nfs data-testid="storage-nfs-install">${uiIcon('download', 12)} Install NFS server</button>`
                    : ''}
                <span style="flex:1;"></span>
                <button class="ui-btn small" data-refresh-nfs data-testid="storage-refresh-nfs">${uiIcon('refresh', 12)} Refresh</button>
                <button class="ui-btn small primary" data-add-nfs data-testid="storage-add-nfs">Add export</button>
            </div>
            ${exports.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table">
                <thead><tr><th>Path</th><th>Clients</th><th>State</th><th style="text-align:right;">Actions</th></tr></thead>
                <tbody>${rows}</tbody>
            </table></div></div>`
                : emptyState({ icon: 'disk', title: 'No NFS exports', hint: 'Add an export to share a directory over NFS.' })}`;

        content.querySelector('[data-refresh-nfs]')?.addEventListener('click', () => _runSection('nfs'));
        content.querySelector('[data-install-nfs]')?.addEventListener('click', _nfsInstallServer);
        content.querySelector('[data-add-nfs]')?.addEventListener('click', () => _nfsForm(null));
        content.querySelectorAll('[data-nfs-toggle]').forEach((btn) => btn.addEventListener('click', async () => {
            try {
                await apiRequest(`/api/shares/nfs/${encodeURIComponent(btn.dataset.nfsToggle)}`, {
                    method: 'PUT', body: { enabled: btn.dataset.enabled === '1' },
                });
                notify({ kind: 'success', message: btn.dataset.enabled === '1' ? 'Export enabled' : 'Export disabled' });
            } catch (err) {
                logError('Storage: NFS toggle failed', err?.detail || err?.message);
                notify({ kind: 'error', message: err?.detail || err?.message || 'Toggle failed' });
            }
            _runSection('nfs');
        }));
        content.querySelectorAll('[data-nfs-delete]').forEach((btn) => btn.addEventListener('click', () => _nfsDelete(btn.dataset.nfsDelete, btn.dataset.path)));

        shell.setStatus(`${exports.length} export(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Failed to load NFS exports' });
        shell.setStatus('');
        wireStateActions(content, { retry: () => _runSection('nfs') });
    }
}

// #357 — install nfs-kernel-server through the privileged helper. Admin-only
// endpoint; a second call is a no-op while the server is already present.
async function _nfsInstallServer() {
    const ok = await showConfirm(
        'Install NFS server',
        'Install the nfs-kernel-server package through EthOS\'s privileged helper (ethos-system-deps)? The service starts afterwards and /etc/exports is reloaded. No other host software is touched.',
    );
    if (!ok) return;
    const task = startTask({
        appId: 'storage',
        title: 'Installing NFS server…',
        detail: 'apt-get install nfs-kernel-server — this can take a few minutes',
        testIdPrefix: 'nfs-install',
    });
    try {
        const result = await apiRequest('/api/shares/nfs/install-server', { method: 'POST' });
        task.finish('done', {
            percent: 100,
            detail: result.already_installed ? 'NFS server was already installed' : 'nfs-kernel-server installed',
        });
        notify({
            kind: 'success',
            message: result.already_installed ? 'NFS server is already installed' : 'NFS server installed',
        });
    } catch (err) {
        task.finish('failed', { detail: err?.detail || err?.message || 'Install failed' });
        logError('Storage: NFS server install failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'NFS server install failed' });
    }
    _runSection('nfs'); // re-validate the card — the “NFS server missing” state must be gone
}

// Split a comma-separated client list on commas that are OUTSIDE parentheses,
// so option groups like (rw,sync) survive intact.
function _splitNfsClients(text) {
    const out = [];
    let depth = 0;
    let current = '';
    for (const char of String(text || '')) {
        if (char === '(') depth++;
        if (char === ')') depth = Math.max(0, depth - 1);
        if (char === ',' && depth === 0) {
            out.push(current.trim());
            current = '';
        } else {
            current += char;
        }
    }
    out.push(current.trim());
    return out.filter(Boolean);
}

function _nfsForm(existing) {
    showFormModal({
        title: existing ? `Edit NFS export — ${existing.path}` : 'Add NFS export',
        width: '520px',
        confirmLabel: existing ? 'Save' : 'Add export',
        bodyHtml: `
            <p class="ui-muted" style="margin-top:0;">The path must be an existing directory on this host. Clients are hostnames, IPs, CIDR blocks or wildcards, optionally with <code class="ui-code">(options)</code> — e.g. <code class="ui-code">192.168.1.0/24(ro,sync)</code>.</p>
            <label style="display:block;font-size:12px;color:var(--text-2);margin-bottom:4px;">Directory path</label>
            <input class="ethos-modal-input" name="path" maxlength="512" value="${escapeAttr(existing?.path || '')}" placeholder="/mnt/data" style="width:100%;margin-bottom:12px;" data-testid="nfs-form-path">
            <label style="display:block;font-size:12px;color:var(--text-2);margin-bottom:4px;">Clients (comma separated)</label>
            <input class="ethos-modal-input" name="clients" maxlength="2048" value="${escapeAttr((existing?.clients || []).join(', '))}" placeholder="192.168.1.0/24(ro,sync), 10.0.0.5" style="width:100%;" data-testid="nfs-form-clients">`,
        validate(values) {
            if (!values.path || !values.path.startsWith('/')) return 'Path must be an absolute directory path';
            const clients = _splitNfsClients(values.clients);
            if (!clients.length) return 'At least one client is required';
            for (const client of clients) {
                if (!/^@?[A-Za-z0-9*?.:_/-]{1,255}(\([A-Za-z0-9_,=\-]{1,255}\))?$/.test(client)) {
                    return `Invalid client spec: ${client}`;
                }
            }
            return null;
        },
        async onSubmit(values) {
            const clients = _splitNfsClients(values.clients);
            try {
                if (existing) {
                    await apiRequest(`/api/shares/nfs/${encodeURIComponent(existing.id)}`, { method: 'PUT', body: { clients } });
                    notify({ kind: 'success', message: 'NFS export updated' });
                } else {
                    await apiRequest('/api/shares/nfs', { method: 'POST', body: { path: values.path, clients } });
                    notify({ kind: 'success', message: 'NFS export added' });
                }
            } catch (err) {
                logError('Storage: NFS save failed', err?.detail || err?.message);
                return err?.detail || err?.message || 'Save failed';
            }
            _runSection('nfs');
        },
    });
}

async function _nfsDelete(exportId, path) {
    const ok = await showConfirm(
        'Delete NFS export',
        `Remove the NFS export of ${path}? The directory itself is not touched; clients lose access immediately after exportfs reloads.`,
    );
    if (!ok) return;
    try {
        await apiRequest(`/api/shares/nfs/${encodeURIComponent(exportId)}`, { method: 'DELETE' });
        notify({ kind: 'success', message: 'NFS export deleted' });
    } catch (err) {
        logError('Storage: NFS delete failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Delete failed' });
        return;
    }
    _runSection('nfs');
}
