// EthOS NAS — Storage (rail: Disks · Partitions · USB)
import { escapeAttr, escapeHtml, formatBytes } from '../core/utils.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { apiRequest, isAdmin } from '../core/api.js';
import { showAlert, showConfirm, showFormModal } from '../core/modal.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { logError } from '../core/logger.js';
import { notify } from '../core/notification-center.js';
import { startTask } from '../core/progress.js';
import { mountShell, applyBarWidths } from '../core/ui-shell.js';
import { showRestartOverlay } from '../core/window-manager.js';
import { t } from '../core/i18n.js';

const SECTIONS = [
    { id: 'disks', label: 'Disks', title: 'Physical Disks', subtitle: 'Drives attached to this host.', testId: 'storage-tab-disks' },
    // RAID is admin-only (#517): every /api/storage/raid* endpoint is require_admin,
    // so the rail section is hidden for non-admins (see renderStoragePage).
    { id: 'raid', label: 'RAID', title: 'RAID Arrays', subtitle: 'mdadm arrays, member health and RAID1 management (admin).', testId: 'storage-tab-raid' },
    { id: 'partitions', label: 'Partitions', title: 'Mounted Partitions', subtitle: 'Mounted filesystems and their usage.', testId: 'storage-tab-partitions' },
    { id: 'shares', label: 'Shares', title: 'Shared Folders', subtitle: 'Per-folder usage and quota limits (admin).', testId: 'storage-tab-shares' },
    { id: 'usb', label: 'USB', title: 'USB Storage', subtitle: 'Removable drives, partitions and mount state.', testId: 'storage-tab-usb' },
    { id: 'snapshots', label: 'Snapshots', title: 'Snapshots (btrfs/zfs)', subtitle: 'Browse, restore and roll back filesystem snapshots.', testId: 'storage-tab-snapshots' },
    { id: 'zfs', label: 'ZFS', title: 'ZFS Management', subtitle: 'Datasets, pools, replication and statistics (admin).', testId: 'storage-tab-zfs' },
    { id: 'users', label: 'Users', title: 'User Quotas', subtitle: 'Per-account disk usage and quota limits (admin).', testId: 'storage-tab-users' },
    { id: 'maintenance', label: 'Maintenance', title: 'Caches & Cleanup', subtitle: 'Cache areas, recycle-bin retention and the danger zone.', testId: 'storage-tab-maintenance' },
    { id: 'disk-power', label: 'Disk Power', title: 'Disk Power / Spin-down', subtitle: 'Per-disk idle timeout, quiet hours and spin-down settings (admin).', testId: 'storage-tab-disk-power' },
];

let shell = null;
let navToken = 0;
let _usbFilesystems = []; // [{name, value}] — filesystems this host can create
// [{value, tool, apt}] — mkfs tools absent on this host; surfaced as a hint (#402)
let _usbMissingFilesystems = [];

export async function renderStoragePage(body) {
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'storage',
        title: 'Storage',
        subtitle: 'Disks, partitions and removable media.',
        icon: 'disk',
        sections: isAdmin() ? SECTIONS : SECTIONS.filter((s) => s.id !== 'raid'),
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
                    <h2>${uiIcon('disk', ICON_SIZES.md)} Physical Disks</h2>
                    <p class="ui-muted">Drives attached to this host.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${disks.length} disk${disks.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-disks data-testid="storage-refresh-disks">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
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
                    <h2>${uiIcon('partition', ICON_SIZES.md)} Mounted Partitions</h2>
                    <p class="ui-muted">Mounted filesystems and their usage.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${parts.length} partition${parts.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-partitions data-testid="storage-refresh-partitions">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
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
        _usbMissingFilesystems = data.missing_filesystems || [];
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
                    let forgetButton = '';
                    if (!part.mountable) {
                        status = `<span class="ui-tag is-warn" data-testid="usb-status-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.status_unsupported'))}${part.fstype ? ` · ${escapeHtml(part.fstype)}` : ''}</span>`;
                    } else if (part.mounted) {
                        status = `<span class="ui-tag is-ok" data-testid="usb-status-${escapeAttr(part.name)}">${escapeHtml(part.mountpoint)}</span>`;
                        mountButton = `<button class="ui-btn small" data-class="usb-unmount" data-device="${escapeAttr(part.device)}" data-testid="usb-unmount-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.btn_eject'))}</button>`;
                    } else if (part.status === 'ejected' || part.ejected) {
                        status = `<span class="ui-tag is-warn" data-testid="usb-status-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.status_ejected'))}${part.last_mountpoint ? ` · ${escapeHtml(part.last_mountpoint)}` : ''}</span>`;
                        mountButton = `<button class="ui-btn small primary" data-class="usb-mount" data-device="${escapeAttr(part.device)}" data-folder="${escapeAttr(part.last_mountpoint || part.label || (`usb_${part.name}`))}" data-testid="usb-mount-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.btn_mount'))}</button>`;
                        forgetButton = `<button class="ui-btn small danger" data-class="usb-forget" data-device="${escapeAttr(part.device)}" data-name="${escapeAttr(part.label || part.device)}" data-testid="usb-forget-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.btn_forget'))}</button>`;
                    } else {
                        status = `<span class="ui-tag is-info" data-testid="usb-status-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.status_ready'))}${part.last_mountpoint ? ` · ${escapeHtml(part.last_mountpoint)}` : ''}</span>`;
                        mountButton = `<button class="ui-btn small" data-class="usb-mount" data-device="${escapeAttr(part.device)}" data-folder="${escapeAttr(part.last_mountpoint || part.label || (`usb_${part.name}`))}" data-testid="usb-mount-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.btn_mount'))}</button>`;
                        forgetButton = part.last_mountpoint || part.managed
                            ? `<button class="ui-btn small" data-class="usb-forget" data-device="${escapeAttr(part.device)}" data-name="${escapeAttr(part.label || part.device)}" data-testid="usb-forget-${escapeAttr(part.name)}">${escapeHtml(t('storage.usb.btn_forget'))}</button>`
                            : '';
                    }
                    return `<div class="ui-list-row">
                        <span class="ui-tag">${escapeHtml(part.name)}</span>
                        ${part.label ? `<span>${escapeHtml(part.label)}</span>` : ''}
                        ${part.mountable ? `<span class="ui-tag is-info">${escapeHtml(part.fstype || '—')}</span>` : ''}
                        <span class="ui-tag">${size}</span>
                        ${part.managed || part.status === 'mounted' ? `<span class="ui-tag is-ok">${escapeHtml(t('storage.usb.tag_automount'))}</span>` : ''}
                        <span class="ui-list-row-main">${status}</span>
                        ${canManage ? mountButton : ''}
                        ${canManage ? forgetButton : ''}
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
                        <button class="ui-btn small" data-class="usb-addpart" data-device="${escapeAttr(device.device)}" data-name="${escapeAttr(device.name)}" data-testid="usb-addpart-${escapeAttr(device.name)}">${uiIcon('plus', ICON_SIZES.sm)} Partition</button>
                        <button class="ui-btn small danger" data-class="usb-init" data-device="${escapeAttr(device.device)}" data-name="${escapeAttr(device.name)}" data-testid="usb-init-${escapeAttr(device.name)}">${uiIcon('refresh', ICON_SIZES.sm)} Initialize</button>
                    </div>` : ''}
                </div>
                <div class="ui-panel-body ui-list">${partitionRows}</div>
            </section>`;
        }).join('');

        const connectedKeys = new Set();
        devices.forEach((device) => {
            (device.partitions || []).forEach((part) => { if (part.key) connectedKeys.add(part.key); });
        });
        const remembered = (data.remembered_volumes || []).filter((vol) => vol.key && !connectedKeys.has(vol.key));
        const rememberedHtml = remembered.length
            ? `<section class="ui-panel" data-testid="storage-usb-remembered">
                <div class="ui-toolbar">
                    <div>
                        <h2>${escapeHtml(t('storage.usb.remembered_title'))}</h2>
                        <p class="ui-muted">${escapeHtml(t('storage.usb.remembered_hint'))}</p>
                    </div>
                    <span class="ui-tag">${remembered.length}</span>
                </div>
                <div class="ui-panel-body ui-list">
                    ${remembered.map((vol) => {
                        const label = vol.label || vol.path || vol.key;
                        const ejected = vol.status === 'ejected';
                        const statusText = ejected ? t('storage.usb.status_ejected') : t('storage.usb.status_absent');
                        const action = canManage
                            ? `<button class="ui-btn small danger" data-class="usb-forget" data-key="${escapeAttr(vol.key)}" data-mountpoint="${escapeAttr(vol.path || '')}" data-name="${escapeAttr(label)}" data-testid="usb-forget-missing-${escapeAttr(vol.key)}">${escapeHtml(t('storage.usb.btn_forget'))}</button>`
                            : '';
                        return `<div class="ui-list-row">
                            <span>${escapeHtml(label)}</span>
                            <span class="ui-tag">${escapeHtml(vol.path || '—')}</span>
                            <span class="ui-tag ${ejected ? 'is-warn' : ''}">${escapeHtml(statusText)}</span>
                            <span class="ui-list-row-main ui-muted">${escapeHtml(vol.key)}</span>
                            ${action}
                        </div>`;
                    }).join('')}
                </div>
            </section>`
            : '';

        // Admins only: explain why XFS/Btrfs (or any fs) is missing from the
        // format/partition pickers instead of hiding it silently (#402).
        const missingHint = canManage && _usbMissingFilesystems.length
            ? `<p class="ui-callout" data-testid="storage-usb-missing-fs-hint">${uiIcon('alert', ICON_SIZES.md)} `
                + `${_usbMissingFilesystems.map((fs) => escapeHtml(fs.value.toUpperCase())).join(' / ')} unavailable — `
                + `install <code class="ui-code">${escapeHtml(_usbMissingFilesystems.map((fs) => fs.apt).join(' '))}</code> `
                + `to enable formatting (${escapeHtml(_usbMissingFilesystems.map((fs) => fs.tool).join(', '))} not found on this host).`
            + '</p>'
            : '';

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('usb', ICON_SIZES.md)} USB Storage Devices</h2>
                    <p class="ui-muted">${escapeHtml(t('storage.usb.intro'))}</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${devices.length} device${devices.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-usb data-testid="storage-refresh-usb">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                </div>
            </div>
            ${missingHint}
            ${devices.length
                ? `<div class="ui-grid">${cards}</div>`
                : emptyState({ icon: 'usb', title: 'No USB storage connected', hint: 'Plug a drive in and refresh this view.' })}
            ${rememberedHtml}`;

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
    content.querySelectorAll('[data-class="usb-forget"]').forEach((btn) => {
        btn.addEventListener('click', () => usbForgetAction(btn));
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

// ════════════════════════════════════════════════════════════════════════════
// Maintenance — caches, recycle-bin retention and the danger zone (#618,
// moved from Settings; health thresholds live in the Overview app, #617)
// ════════════════════════════════════════════════════════════════════════════

const CACHE_LABELS = {
    temp_chunks: 'Abandoned uploads',
    transcodes: 'Playback transcodes',
    trash: 'Recycle bin',
    thumbnails: 'Image thumbnails',
    video_thumbs: 'Video thumbnails',
};


function _numberField(id, label, value, min, max, step = 1) {
    const text = value == null ? '' : escapeAttr(String(value));
    return `<div class="ui-field">
        <label for="${escapeAttr(id)}">${escapeHtml(label)}</label>
        <input class="ui-input" id="${escapeAttr(id)}" type="number" min="${min}" max="${max}" step="${step}" value="${text}">
    </div>`;
}

async function loadMaintenanceTab(isCurrent) {
    const [usage, policy, btrfsPools, btrfsSchedule] = await Promise.all([
        apiRequest('/api/system/storage-usage').catch((err) => {
            logError('Storage: cache usage unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/system/retention/policy').catch((err) => {
            logError('Storage: retention policy unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/storage/btrfs/pools').catch((err) => {
            logError('Storage: btrfs pools unavailable', err?.detail || err?.message);
            return null;
        }),
        apiRequest('/api/storage/btrfs/maintenance/schedule').catch((err) => {
            logError('Storage: btrfs schedule unavailable', err?.detail || err?.message);
            return null;
        }),
    ]);
    if (!isCurrent()) return;

    const areas = Object.entries(usage?.areas || {})
        .sort((a, b) => (Number(b[1]?.bytes) || 0) - (Number(a[1]?.bytes) || 0));

    // Retention policy card body (ticket 155): admin gets an editable field, others a tag.
    // NOTE: no '#NNN' tokens here — the app-UI guard scans this whole file for hex colours.
    const retentionHint = policy?.source === 'env'
        ? `Currently the server-environment default (${Number(policy?.env_default) || 30} day(s)).`
        : 'Stored — survives restarts.';
    const retentionBody = isAdmin()
        ? `<div class="ui-fields">
                ${_numberField('trashRetentionDays', 'Trash retention (days)', policy?.trash_retention_days ?? policy?.env_default, 1, 3650)}
            </div>
            <p class="ui-muted">${escapeHtml(retentionHint)}</p>
            <div class="ui-form-actions">
                <button class="ui-btn primary" data-testid="retention-save" data-action="retention-save">${uiIcon('check', ICON_SIZES.sm)} Save</button>
            </div>`
        : '<span class="ui-tag">Admin required</span>';

    const cacheRows = areas.length
        ? areas.map(([name, area]) => `<tr>
                <td>${escapeHtml(CACHE_LABELS[name] || name)}</td>
                <td class="num">${escapeHtml(formatBytes(area.bytes || 0))}</td>
                <td class="num">${Number(area.files) || 0}</td>
            </tr>`).join('')
        : `<tr><td colspan="3">${emptyState({ title: 'Nothing cached', hint: 'Caches and the recycle bin are empty.' })}</td></tr>`;

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="storage-caches-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('disk', ICON_SIZES.md)} Caches &amp; recycle bin</h2>
                    <p class="ui-muted">${usage
                        ? `${escapeHtml(formatBytes(usage.total_bytes || 0))} in ${Number(usage.total_files) || 0} file(s) — swept automatically`
                        : 'Cache usage is unavailable.'}</p>
                </div>
                <div class="ui-row">
                    ${isAdmin()
                        ? `<button class="ui-btn small" data-action="cache-sweep">${uiIcon('trash', ICON_SIZES.sm)} Clean now</button>`
                        : '<span class="ui-tag">Admin required</span>'}
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Area</th><th class="num">Size</th><th class="num">Files</th></tr></thead>
                    <tbody>${usage ? cacheRows : `<tr><td colspan="3">${emptyState({ title: 'Storage usage unavailable', hint: 'Check the Logs app for the backend error.' })}</td></tr>`}</tbody>
                </table>
            </div>
            <div class="ui-panel-body" data-testid="retention-policy-row">
                <p class="ui-muted">Recycle-bin items older than the retention below are removed automatically by the sweeper.</p>
                ${retentionBody}
            </div>
        </section>

        ${isAdmin() && btrfsPools ? `
        <section class="ui-panel" data-testid="storage-btrfs-card">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('disk', ICON_SIZES.md)} Btrfs maintenance</h2>
                    <p class="ui-muted">${btrfsPools.pools.length} pool(s) detected — scheduled scrub ${btrfsSchedule?.schedule?.enabled ? 'enabled' : 'disabled'} (${btrfsSchedule?.schedule?.cron || '—'}).</p>
                </div>
                <div class="ui-row">
                    ${isAdmin() ? `<button class="ui-btn small" data-action="btrfs-scrub-all">${uiIcon('refresh', ICON_SIZES.sm)} Scrub all</button>` : ''}
                </div>
            </div>
            <div class="ui-panel-body ui-table-wrap">
                <table class="ui-table">
                    <thead><tr><th>Mountpoint</th><th>Device</th><th class="num">Used</th><th class="num">Total</th><th>Last scrub</th><th>Errors</th></tr></thead>
                    <tbody>${btrfsPools.pools.map(p => `<tr>
                        <td>${escapeHtml(p.mountpoint)}</td>
                        <td class="mono">${escapeHtml(p.device)}</td>
                        <td class="num">${escapeHtml(formatBytes(p.usage.used || 0))}</td>
                        <td class="num">${escapeHtml(formatBytes(p.usage.total || 0))}</td>
                        <td>${escapeHtml(p.last_scrub || '—')}</td>
                        <td>${p.scrub_errors || 0}</td>
                    </tr>`).join('') || `<tr><td colspan="6">${emptyState({ title: 'No btrfs pools', hint: 'Mount a btrfs filesystem to see maintenance options.' })}</td></tr>`}</tbody>
                </table>
            </div>
        </section>
        ` : ''}

        <section class="ui-panel">
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('alert', ICON_SIZES.md)} Danger zone</h2>
                    <p class="ui-muted">These actions interrupt everyone using the NAS. Settings stay saved.</p>
                </div>
                ${isAdmin() ? '' : '<span class="ui-tag">Admin required</span>'}
            </div>
            <div class="ui-panel-body ui-row">
                <button class="ui-btn" data-action="restart" ${isAdmin() ? '' : 'disabled'}>${uiIcon('refresh', ICON_SIZES.sm)} Restart application</button>
                <button class="ui-btn danger" data-action="reboot" ${isAdmin() ? '' : 'disabled'}>${uiIcon('refresh', ICON_SIZES.sm)} Reboot server</button>
            </div>
        </section>`;

    shell.view.querySelector('[data-action="cache-sweep"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const summary = await apiRequest('/api/system/retention/sweep', { method: 'POST' });
            notify({
                kind: 'success',
                title: 'Caches cleaned',
                message: `Freed ${formatBytes(summary?.freed_bytes || 0)} (${summary?.removed_files || 0} item(s))`,
            });
            _runSection('maintenance');
        } catch (err) {
            logError('Storage: cache sweep failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Cleanup failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="btrfs-scrub-all"]')?.addEventListener('click', async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/storage/btrfs/scrub/all', { method: 'POST' });
            notify({ kind: 'success', title: 'Btrfs scrub', message: 'Scrub started for all pools — check logs for progress.' });
            _runSection('maintenance');
        } catch (err) {
            logError('Storage: btrfs scrub failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Btrfs scrub failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="retention-save"]')?.addEventListener('click', async (event) => {
        const input = document.getElementById('trashRetentionDays');
        const days = Number(input?.value);
        if (!Number.isFinite(days) || days < 1 || days > 3650) {
            notify({ kind: 'error', title: 'Invalid retention', message: 'Enter a whole number of days between 1 and 3650.' });
            return;
        }
        const button = event.currentTarget;
        button.disabled = true;
        try {
            await apiRequest('/api/system/retention/policy', { method: 'PUT', body: { trash_retention_days: days } });
            notify({ kind: 'success', title: 'Retention policy', message: `Trash items are kept for ${days} day(s)` });
            _runSection('maintenance');
        } catch (err) {
            logError('Storage: retention policy save failed', err?.detail || err?.message);
            notify({ kind: 'error', title: 'Save failed', message: err?.detail || err?.message || 'Unknown error' });
            button.disabled = false;
        }
    });

    shell.view.querySelector('[data-action="restart"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Restart EthOS NAS', 'Restart the web server? This page reconnects automatically.');
        if (!ok) return;
        try {
            await apiRequest('/api/system/restart', { method: 'POST' });
            // #751: wait for the old server to actually stop before probing — see
            // window-manager.js topbar handler (os.execv runs after child teardown).
            showRestartOverlay({ waitForDown: true });
        } catch (err) {
            logError('Storage: restart failed', err?.detail || err?.message);
            showAlert('Restart failed', err?.detail || err?.message || 'Could not reach the server');
        }
    });

    shell.view.querySelector('[data-action="reboot"]')?.addEventListener('click', async () => {
        const ok = await showConfirm('Reboot server', 'Reboot the entire server? This disconnects all users.', { danger: true });
        if (!ok) return;
        try {
            await apiRequest('/api/system/shutdown', { method: 'POST', body: { action: 'reboot', confirm: true } });
            notify({ kind: 'info', title: 'Reboot', message: 'The server is rebooting…' });
        } catch (err) {
            logError('Storage: reboot failed', err?.detail || err?.message);
            showAlert('Reboot failed', err?.detail || err?.message || 'Could not reach the server');
        }
    });

}

// ════════════════════════════════════════════════════════════════════════════
// Disk Power / Spin-down
// ════════════════════════════════════════════════════════════════════════════

async function loadDiskPowerTab(isCurrent) {
    const content = shell.view;
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading disk power settings…');
    try {
        const data = await apiRequest('/api/storage/disks/power/settings');
        if (!isCurrent()) return;
        const items = data.items || [];
        const rows = items.map(item => {
            const enabledTag = item.enabled ? '<span class="ui-tag is-ok">Enabled</span>' : '<span class="ui-tag is-warn">Disabled</span>';
            const quiet = (item.quiet_start && item.quiet_end) ? `${escapeHtml(item.quiet_start)}–${escapeHtml(item.quiet_end)}` : '—';
            return `<tr><td class="mono">${escapeHtml(item.disk_id)}</td><td>${escapeHtml(item.group||'—')}</td><td class="num">${item.timeout_idle_minutes} min</td><td>${escapeHtml(quiet)}</td><td>${enabledTag}</td><td class="ui-row"><button class="ui-btn small" data-action="edit" data-id="${escapeAttr(item.id)}">Edit</button><button class="ui-btn small danger" data-action="delete" data-id="${escapeAttr(item.id)}">Delete</button></td></tr>`;
        }).join('');
        content.innerHTML = `<div class="ui-toolbar"><div><h2>${uiIcon('power', ICON_SIZES.md)} Disk Power / Spin-down</h2><p class="ui-muted">Per-disk idle timeout, quiet hours and spin-down settings.</p></div><div class="ui-row"><span class="ui-tag">${items.length} setting${items.length===1?'':'s'}</span><button class="ui-btn small" data-action="refresh">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button><button class="ui-btn small primary" data-action="create">${uiIcon('plus', ICON_SIZES.sm)} New</button></div></div>${items.length?`<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>Disk ID</th><th>Group</th><th class="num">Timeout</th><th>Quiet hours</th><th>Status</th><th></th></tr></thead><tbody>${rows}</tbody></table></div></div>`:emptyState({icon:'power',title:'No settings',hint:'Create a setting.'})}`;
        content.querySelector('[data-action="refresh"]')?.addEventListener('click',()=>_runSection('disk-power'));
        content.querySelector('[data-action="create"]')?.addEventListener('click',()=>openDiskPowerDialog(null));
        content.querySelectorAll('[data-action="edit"]').forEach(btn=>{btn.addEventListener('click',()=>{const id=btn.dataset.id;const item=items.find(i=>i.id===id);if(item)openDiskPowerDialog(item);});});
        content.querySelectorAll('[data-action="delete"]').forEach(btn=>{btn.addEventListener('click',async()=>{const id=btn.dataset.id;if(!await showConfirm('Delete','Remove setting?'))return;try{await apiRequest(`/api/storage/disks/power/settings/${id}`,{method:'DELETE'});notify({kind:'success',message:'Deleted'});_runSection('disk-power');}catch(e){notify({kind:'error',message:e?.detail||e?.message});}});});
        shell.setStatus(`${items.length} setting(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error' });
        wireStateActions(content,{retry:()=>_runSection('disk-power')});
        shell.setStatus('Could not load disk power settings','error');
        logError('Storage: disk power unavailable',err?.detail||err?.message);
    }
}

async function openDiskPowerDialog(item){
    const isEdit=!!item;
    const values=await showFormModal({title:isEdit?'Edit':'New',confirmLabel:isEdit?'Save':'Create',bodyHtml:`<div style="${FIELD_LABEL}">Disk ID<input class="ethos-modal-input" name="disk_id" value="${escapeAttr(item?.disk_id||'')}" /></div><div style="${FIELD_LABEL};margin-top:8px;">Timeout<input class="ethos-modal-input" name="timeout_idle_minutes" type="number" value="${item?.timeout_idle_minutes??30}" /></div>`,validate:v=>!v.disk_id?'Required':null});
    if(!values)return;
    const payload={disk_id:values.disk_id.trim(),timeout_idle_minutes:Number(values.timeout_idle_minutes)};
    try{await apiRequest(isEdit?`/api/storage/disks/power/settings/${item.id}`:'/api/storage/disks/power/settings',{method:isEdit?'PATCH':'POST',body:payload});notify({kind:'success',message:'Saved'});}catch(e){notify({kind:'error',message:e?.detail||e?.message});return;}
    _runSection('disk-power');
}

const LOADERS = {
    disks: loadDisksTab,
    raid: loadRaidTab,
    partitions: loadPartitionsTab,
    shares: loadSharesTab,
    usb: loadUsbTab,
    snapshots: loadSnapshotsTab,
    zfs: loadZfsTab,
    users: loadUsersTab,
    maintenance: loadMaintenanceTab,
    'disk-power': loadDiskPowerTab,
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
                <td>${uiIcon('users', ICON_SIZES.md)} ${escapeHtml(user.username)}</td>
                <td><span class="ui-tag ${user.role === 'admin' ? 'is-warn' : 'is-info'}">${escapeHtml(user.role || 'user')}</span></td>
                <td class="num">${escapeHtml(formatBytes(used))}</td>
                ${quotaCell}
            </tr>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('users', ICON_SIZES.md)} User Quotas</h2>
                    <p class="ui-muted">Home directory + recycle bin usage per account. Limits are set in Settings → Users.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${users.length} account${users.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-users data-testid="storage-refresh-users">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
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

// ── Shared-folder quotas (#451) ─────────────────────────────────────────────

async function openShareQuotaDialog(share) {
    const currentGib = share.limit_bytes > 0 ? String(Math.round((share.limit_bytes / 1024 ** 3) * 100) / 100) : '';
    const values = await showFormModal({
        title: `Quota — ${share.name}`,
        confirmLabel: 'Save',
        bodyHtml: `
            <div style="${FIELD_LABEL}">Limit (GiB) — 0 or empty means unlimited</div>
            <input class="ethos-modal-input" name="limit_gib" type="number" min="0" step="any" value="${escapeAttr(currentGib)}" placeholder="Unlimited" style="margin-top:4px;">
            <p style="${FIELD_NOTE}">Uploads, copies and moves into ${escapeHtml(share.path)} are refused with a clear message once the folder reaches this limit. Existing data is never deleted.</p>`,
    });
    if (!values) return;
    const raw = String(values.limit_gib ?? '').trim();
    let gib = 0;
    if (raw) {
        gib = Number(raw);
        if (!Number.isFinite(gib) || gib < 0) {
            notify({ kind: 'error', message: 'Limit must be a number of GiB ≥ 0 (0 = unlimited)' });
            return;
        }
    }
    const limitBytes = Math.round(gib * 1024 ** 3);
    try {
        await apiRequest('/api/storage/shares/quota', { method: 'PUT', body: { key: share.key, limit_bytes: limitBytes } });
        notify({
            kind: 'success',
            message: limitBytes ? `Quota for ${share.name} set to ${formatBytes(limitBytes)}` : `Quota for ${share.name} cleared`,
        });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
        logError('Storage: share quota update failed', String(msg));
        return;
    }
    _runSection('shares');
}

// ── Per-share WebDAV toggle (#514, backend #513) ────────────────────────────

// Backend name rule (webdav_service._NAME_RE): ^[A-Za-z0-9_][A-Za-z0-9_\-.]{0,63}$.
function _webdavName(share) {
    let name = String(share?.name || share?.key || '').replace(/[^A-Za-z0-9_\-.]/g, '-');
    if (!/^[A-Za-z0-9_]/.test(name)) name = `dav-${name}`;
    return name.slice(0, 64);
}

async function enableWebdavShare(shares, btn) {
    const share = shares.find((item) => item.key === btn.getAttribute('data-webdav-enable'));
    if (!share) return;
    const name = _webdavName(share);
    btn.disabled = true;
    try {
        await apiRequest('/api/shares/webdav', { method: 'POST', body: { name, path: share.path } });
        notify({ kind: 'success', message: `WebDAV share "${name}" enabled (${share.path})` });
    } catch (err) {
        btn.disabled = false;
        const msg = err?.detail || err?.message || 'Unknown error';
        notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
        logError('Storage: WebDAV enable failed', String(msg));
        return;
    }
    _runSection('shares');
}

async function disableWebdavShare(btn) {
    const name = btn.getAttribute('data-webdav-disable');
    if (!name) return;
    btn.disabled = true;
    try {
        await apiRequest(`/api/shares/webdav/${encodeURIComponent(name)}`, { method: 'DELETE' });
        notify({ kind: 'success', message: `WebDAV share "${name}" disabled` });
    } catch (err) {
        btn.disabled = false;
        const msg = err?.detail || err?.message || 'Unknown error';
        notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
        logError('Storage: WebDAV disable failed', String(msg));
        return;
    }
    _runSection('shares');
}

async function loadSharesTab(isCurrent) {
    const content = shell.view;
    // The shares surface is admin-only (require_admin) — show the friendly
    // message instead of firing a request that ends in a raw 403 (#271 pattern).
    if (!isAdmin()) {
        content.innerHTML = errorState({ detail: 'Admin access required — shared folder quotas are managed by admins only.' });
        shell.setStatus('');
        return;
    }
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading shared folders…');

    try {
        // WebDAV state (#514) is best-effort: an older backend without the
        // toggle API must not break the quota table — it degrades to "off".
        // Share snapshots (ethos-os-release#59) degrade the same way.
        const [data, davData, snapData] = await Promise.all([
            apiRequest('/api/storage/shares'),
            apiRequest('/api/shares/webdav').catch(() => ({ shares: [] })),
            apiRequest('/api/snapshots').catch(() => ({ snapshots: [], schedule: null })),
        ]);
        if (!isCurrent()) return;
        const shares = data.shares || [];
        const davByPath = new Map((davData.shares || []).map((s) => [s.path, s]));
        const snapshots = snapData.snapshots || [];
        const schedule = snapData.schedule || { enabled: false, cron: '0 3 * * *', keep_count: 7, keep_days: 0 };

        const rows = shares.map((share) => {
            const used = Number(share.used_bytes) || 0;
            const limit = Number(share.limit_bytes) || 0;
            const percent = limit > 0 ? Math.max(0, Math.min(100, Math.round((used / limit) * 100))) : 0;
            const tone = _quotaTone(percent);
            const limitCell = limit > 0
                ? `<td class="num">${escapeHtml(formatBytes(limit))}</td>
                   <td class="num">
                       <div class="ui-row">
                           <div class="ui-bar" title="${escapeAttr(share.key)} quota usage">
                               <div class="ui-bar-fill ${tone}" data-width="${percent}"></div>
                           </div>
                           <span class="ui-tag is-${tone}">${percent}%</span>
                       </div>
                   </td>`
                : `<td class="num"><span class="ui-muted">unlimited</span></td><td class="num"><span class="ui-muted">—</span></td>`;
            const dav = davByPath.get(share.path);
            const davCell = dav
                ? `<td><span class="ui-tag is-success" title="/dav/${escapeAttr(dav.name)}" data-testid="storage-share-webdav-on-${escapeAttr(share.key)}">on</span>
                       <button class="ui-btn small" data-webdav-disable="${escapeAttr(dav.name)}" data-testid="storage-share-webdav-toggle-${escapeAttr(share.key)}">Disable</button></td>`
                : `<td><button class="ui-btn small" data-webdav-enable="${escapeAttr(share.key)}" data-testid="storage-share-webdav-toggle-${escapeAttr(share.key)}">Enable WebDAV</button></td>`;
            return `<tr data-testid="storage-shares-row-${escapeAttr(share.key)}">
                <td>${uiIcon('folder', ICON_SIZES.md)} ${escapeHtml(share.name)}</td>
                <td><span class="ui-tag is-info">${escapeHtml(share.path)}</span></td>
                <td class="num">${escapeHtml(formatBytes(used))}</td>
                ${limitCell}
                ${davCell}
                <td class="num"><button class="ui-btn small" data-share-quota="${escapeAttr(share.key)}" data-testid="storage-share-edit-${escapeAttr(share.key)}">Edit limit</button></td>
            </tr>`;
        }).join('');

        const snapshotRows = snapshots.map((snap) => {
            const created = snap.created_at ? new Date(snap.created_at).toLocaleString() : '—';
            const missing = snap.exists === false;
            return `<tr data-testid="storage-snapshot-row-${escapeAttr(snap.id)}">
                <td>${uiIcon('folder', ICON_SIZES.sm)} ${escapeHtml(snap.key)}</td>
                <td>${escapeHtml(created)}${missing ? ' <span class="ui-tag is-bad" title="Snapshot tree missing (unmounted volume?)">missing</span>' : ''}</td>
                <td class="num">${escapeHtml(formatBytes(Number(snap.size_bytes) || 0))}</td>
                <td class="num">${Number(snap.file_count) || 0}</td>
                <td><span class="ui-tag is-info" title="${snap.backend === 'btrfs' ? 'read-only btrfs subvolume snapshot' : 'hardlink snapshot — survives deletion, not in-place edits'}">${escapeHtml(snap.backend)}</span></td>
                <td>${escapeHtml(snap.note || '—')}</td>
                <td class="num">
                    <button class="ui-btn small" data-snapshot-restore="${escapeAttr(snap.id)}" data-testid="storage-snapshot-restore-${escapeAttr(snap.id)}">Restore</button>
                    <button class="ui-btn small" data-snapshot-delete="${escapeAttr(snap.id)}" data-testid="storage-snapshot-delete-${escapeAttr(snap.id)}">Delete</button>
                </td>
            </tr>`;
        }).join('');

        content.innerHTML = `
            <div class="ui-toolbar">
                <div>
                    <h2>${uiIcon('folder', ICON_SIZES.md)} Shared Folders</h2>
                    <p class="ui-muted">Top-level folders under /mnt and /media. Limits are enforced on upload, copy and move.</p>
                </div>
                <div class="ui-row">
                    <span class="ui-tag">${shares.length} folder${shares.length === 1 ? '' : 's'}</span>
                    <button class="ui-btn small" data-refresh-shares data-testid="storage-refresh-shares">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                </div>
            </div>
            ${shares.length ? `<div class="ui-panel"><div class="ui-table-wrap"><table class="ui-table">
                    <thead><tr><th>Share</th><th>Path</th><th class="num">Used</th><th class="num">Limit</th><th class="num">Use%</th><th>WebDAV</th><th class="num"></th></tr></thead>
                    <tbody>${rows}</tbody>
                </table></div></div>`
                : emptyState({ icon: 'folder', title: 'No shared folders', hint: 'Mount a volume or create a folder under /mnt or /media.' })}
            <div class="ui-panel" style="margin-top:16px;" data-testid="storage-share-snapshots-panel">
                <div class="ui-toolbar">
                    <div>
                        <h3>${uiIcon('camera', ICON_SIZES.md)} Point-in-time snapshots</h3>
                        <p class="ui-muted">Restore shares after deletion or ransomware. btrfs subvolume snapshots where available, hardlink snapshots elsewhere.</p>
                    </div>
                    <div class="ui-row">
                        <span class="ui-tag" data-testid="storage-snapshots-count">${snapshots.length} snapshot${snapshots.length === 1 ? '' : 's'}</span>
                        <button class="ui-btn small" data-snapshot-create data-testid="storage-snapshot-create">${uiIcon('plus', ICON_SIZES.sm)} Create snapshot…</button>
                    </div>
                </div>
                <div class="ui-row" style="margin:8px 0;flex-wrap:wrap;" data-testid="storage-snapshot-schedule">
                    <label class="ui-row"><input type="checkbox" data-snap-sched-enabled ${schedule.enabled ? 'checked' : ''}> Scheduled</label>
                    <input class="ethos-modal-input" data-snap-sched-cron value="${escapeAttr(schedule.cron)}" placeholder="0 3 * * *" style="width:130px;" aria-label="Snapshot cron schedule">
                    <span class="ui-muted">keep</span>
                    <input class="ethos-modal-input" data-snap-sched-count type="number" min="0" max="365" value="${Number(schedule.keep_count) || 0}" style="width:60px;" aria-label="Snapshots kept per share">
                    <span class="ui-muted">per share /</span>
                    <input class="ethos-modal-input" data-snap-sched-days type="number" min="0" max="3650" value="${Number(schedule.keep_days) || 0}" style="width:60px;" aria-label="Days to keep snapshots">
                    <span class="ui-muted">days (0 = unlimited)</span>
                    <button class="ui-btn small" data-snap-sched-save data-testid="storage-snapshot-schedule-save">Save schedule</button>
                </div>
                ${snapshots.length ? `<div class="ui-table-wrap"><table class="ui-table">
                    <thead><tr><th>Share</th><th>Created</th><th class="num">Size</th><th class="num">Files</th><th>Backend</th><th>Note</th><th class="num"></th></tr></thead>
                    <tbody>${snapshotRows}</tbody>
                </table></div>` : '<p class="ui-muted" style="padding:8px 0;">No snapshots yet — create one to protect a folder against deletion.</p>'}
            </div>`;

        content.querySelectorAll('[data-share-quota]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const share = shares.find((item) => item.key === btn.getAttribute('data-share-quota'));
                if (share) openShareQuotaDialog(share);
            });
        });
        content.querySelectorAll('[data-webdav-enable]').forEach((btn) => {
            btn.addEventListener('click', () => enableWebdavShare(shares, btn));
        });
        content.querySelectorAll('[data-webdav-disable]').forEach((btn) => {
            btn.addEventListener('click', () => disableWebdavShare(btn));
        });
        content.querySelector('[data-refresh-shares]')?.addEventListener('click', () => _runSection('shares'));
        content.querySelector('[data-snapshot-create]')?.addEventListener('click', () => openShareSnapshotDialog(shares));
        content.querySelectorAll('[data-snapshot-restore]').forEach((btn) => {
            btn.addEventListener('click', () => restoreShareSnapshot(snapshots.find((s) => s.id === btn.getAttribute('data-snapshot-restore'))));
        });
        content.querySelectorAll('[data-snapshot-delete]').forEach((btn) => {
            btn.addEventListener('click', () => deleteShareSnapshot(snapshots.find((s) => s.id === btn.getAttribute('data-snapshot-delete'))));
        });
        content.querySelector('[data-snap-sched-save]')?.addEventListener('click', () => saveSnapshotSchedule(content));
        applyBarWidths(content);
        shell.setStatus(`${shares.length} shared folder(s)`, 'ok');
    } catch (err) {
        if (!isCurrent()) return;
        const detail = err?.detail || err?.message || 'Unknown error';
        content.innerHTML = errorState({ detail: err?.status === 403 ? 'Admin access required — shared folder quotas are visible to admins only.' : detail });
        wireStateActions(content, { retry: () => _runSection('shares') });
        shell.setStatus('Could not read shared folders', 'error');
        logError('Storage: shared folders unavailable', detail);
    }
}

// ════════════════════════════════════════════════════════════════════════════
// Share snapshots (ethos-os-release#59)
// ════════════════════════════════════════════════════════════════════════════

async function openShareSnapshotDialog(shares) {
    if (!shares.length) {
        notify({ kind: 'error', message: 'No shared folders to snapshot' });
        return;
    }
    const options = shares
        .map((s) => `<option value="${escapeAttr(s.key)}">${escapeHtml(s.name)} (${escapeHtml(s.path)})</option>`)
        .join('');
    const values = await showFormModal({
        title: 'Create point-in-time snapshot',
        confirmLabel: 'Create',
        bodyHtml: `
            <div style="${FIELD_LABEL}">Shared folder</div>
            <select class="ethos-modal-input" name="key" aria-label="Key" style="margin-top:4px;">${options}</select>
            <div style="${FIELD_LABEL};margin-top:10px;">Note (optional)</div>
            <input class="ethos-modal-input" name="note" maxlength="200" placeholder="before upgrade…" style="margin-top:4px;">
            <p style="${FIELD_NOTE}">btrfs shares get a read-only subvolume snapshot; other filesystems get a hardlink snapshot that survives deletion (in-place edits are not reverted).</p>`,
    });
    if (!values) return;
    try {
        const result = await apiRequest('/api/snapshots', {
            method: 'POST',
            body: { key: String(values.key || ''), note: String(values.note || '') },
        });
        const snap = result.snapshot || {};
        notify({ kind: 'success', message: `Snapshot of ${snap.key} created (${snap.file_count ?? 0} files, ${snap.backend})` });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
        logError('Storage: share snapshot creation failed', String(msg));
    }
    _runSection('shares');
}

function restoreShareSnapshot(snap) {
    if (!snap) return;
    showConfirm(
        'Restore snapshot',
        `Copy every file of snapshot ${snap.id} (${snap.key}) back into the share? Existing files are overwritten from the snapshot; extra live files are kept.`,
        {
            danger: true,
            confirmLabel: 'Restore',
            onConfirm: async () => {
                try {
                    const result = await apiRequest(`/api/snapshots/${encodeURIComponent(snap.id)}/restore`, {
                        method: 'POST',
                        body: { confirm: true },
                    });
                    notify({ kind: 'success', message: `Restored ${result.restored ?? 0} file(s) from ${snap.id}` });
                } catch (err) {
                    const msg = err?.detail || err?.message || 'Unknown error';
                    notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
                    logError('Storage: share snapshot restore failed', String(msg));
                }
                _runSection('shares');
            },
        },
    );
}

function deleteShareSnapshot(snap) {
    if (!snap) return;
    showConfirm(
        'Delete snapshot',
        `Delete snapshot ${snap.id} of ${snap.key}? The stored tree is removed; the live folder is not touched.`,
        {
            danger: true,
            confirmLabel: 'Delete',
            onConfirm: async () => {
                try {
                    await apiRequest(`/api/snapshots/${encodeURIComponent(snap.id)}`, { method: 'DELETE' });
                    notify({ kind: 'success', message: `Snapshot ${snap.id} deleted` });
                } catch (err) {
                    const msg = err?.detail || err?.message || 'Unknown error';
                    notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
                    logError('Storage: share snapshot delete failed', String(msg));
                }
                _runSection('shares');
            },
        },
    );
}

async function saveSnapshotSchedule(content) {
    const enabled = !!content.querySelector('[data-snap-sched-enabled]')?.checked;
    const cron = String(content.querySelector('[data-snap-sched-cron]')?.value || '').trim();
    const keep_count = Number(content.querySelector('[data-snap-sched-count]')?.value) || 0;
    const keep_days = Number(content.querySelector('[data-snap-sched-days]')?.value) || 0;
    try {
        await apiRequest('/api/snapshots/schedule', { method: 'PUT', body: { enabled, cron, keep_count, keep_days } });
        notify({ kind: 'success', message: 'Snapshot schedule saved' });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        notify({ kind: 'error', message: typeof msg === 'string' ? msg : JSON.stringify(msg) });
        logError('Storage: snapshot schedule save failed', String(msg));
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

// Filesystems whose mkfs tool is missing on this host — shown as disabled
// options with the apt package hint so the picker never silently hides them (#402).
function fsSelectWithMissingHtml(name, current) {
    const missing = _usbMissingFilesystems;
    if (!missing.length) return fsSelectHtml(name, current);
    const options = [..._usbFilesystems];
    for (const fs of missing) {
        options.push({ name: `${fs.value.toUpperCase()} (unavailable — install ${fs.apt})`, value: fs.value, disabled: true });
    }
    return `<select class="ethos-modal-input" name="${name}" aria-label="${name}" style="margin-top:4px;">`
        + options.map((fs) => `<option value="${escapeAttr(fs.value)}"${fs.disabled ? ' disabled' : ''}${fs.value === current && !fs.disabled ? ' selected' : ''}>${escapeHtml(fs.name)}</option>`).join('')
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
            <p style="${FIELD_DANGER}">${uiIcon('alert', ICON_SIZES.lg)} All data on ${escapeHtml(device)} will be permanently erased.</p>
            <div style="${FIELD_LABEL}">Filesystem</div>
            ${fsSelectWithMissingHtml('fstype', currentFstype)}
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
            ${fsSelectWithMissingHtml('fstype', 'ext4')}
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
            <p style="${FIELD_DANGER}">${uiIcon('alert', ICON_SIZES.lg)} All partitions and data on ${escapeHtml(diskDevice)} will be destroyed.</p>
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

async function usbForgetAction(btn) {
    const device = btn.dataset.device || '';
    const key = btn.dataset.key || '';
    const mountpoint = btn.dataset.mountpoint || '';
    const name = btn.dataset.name || device || key || mountpoint;
    const ok = await showConfirm(
        t('storage.usb.btn_forget'),
        t('storage.usb.forget_confirm', { name }),
    );
    if (!ok) return;
    const previous = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        await apiRequest('/api/storage/usb/forget', {
            method: 'POST',
            body: device ? { device } : { key, mountpoint },
        });
        notify({ kind: 'success', message: t('storage.usb.forget_success', { name }) });
    } catch (err) {
        const msg = err?.detail || err?.message || '';
        logError('Storage: USB forget failed', String(msg));
        notify({ kind: 'error', message: `${t('storage.usb.forget_failed')}: ${msg}` });
        btn.disabled = false;
        btn.innerHTML = previous;
        return;
    }
    _runSection('usb');
}

async function usbUnmountAction(btn) {
    const device = btn.dataset.device;
    const ok = await showConfirm(
        t('storage.usb.btn_eject'),
        t('storage.usb.eject_confirm', { device }),
    );
    if (!ok) return;

    const previous = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        await apiRequest('/api/storage/usb/unmount', { method: 'POST', body: { device } });
        notify({ kind: 'success', message: t('storage.usb.eject_success', { device }) });
    } catch (err) {
        const msg = err?.detail || err?.message || '';
        logError('Storage: USB unmount failed', String(msg));
        notify({ kind: 'error', message: `${t('storage.usb.btn_eject')}: ${msg}` });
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

// ════════════════════════════════════════════════════════════════════════════
// ZFS Management (#656)
// ════════════════════════════════════════════════════════════════════════════

async function loadZfsTab(isCurrent) {
    const content = shell.view;
    if (!isAdmin()) {
        content.innerHTML = errorState({ detail: 'Admin access required — ZFS management is admin only.' });
        shell.setStatus('');
        return;
    }
    content.innerHTML = skeletonRows(4);
    shell.setStatus('Loading ZFS…');
    try {
        const poolsData = await apiRequest('/api/storage/zfs/pools');
        if (!isCurrent()) return;
        const pools = poolsData.pools || [];
        if (!pools.length) {
            content.innerHTML = emptyState({
                icon: 'disk',
                title: 'No ZFS pools detected',
                hint: 'Create a pool with zpool create or import an existing one.',
            });
            shell.setStatus('');
            return;
        }
        const poolOptions = pools.map(p => `<option value="${escapeAttr(p.name)}">${escapeHtml(p.name)} — ${escapeHtml(p.health)}</option>`).join('');
        content.innerHTML = `
            <div class="ui-panel" style="margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
                <label for="zfs-pool-select" style="font-size:12px;color:var(--text-2);">Pool</label>
                <select id="zfs-pool-select" class="ethos-modal-input" aria-label="Pool" data-testid="zfs-pool-select" style="min-width:240px;">${poolOptions}</select>
                <button class="ui-btn small" data-class="zfs-refresh" data-testid="zfs-refresh">Refresh</button>
            </div>
            <div id="zfs-pools-list" data-testid="zfs-pools-list"></div>
            <div id="zfs-datasets-list" data-testid="zfs-datasets-list" style="margin-top:16px;"></div>
        `;
        const select = content.querySelector('#zfs-pool-select');
        const poolsListEl = content.querySelector('#zfs-pools-list');
        const datasetsListEl = content.querySelector('#zfs-datasets-list');
        const loadPools = async () => {
            if (!poolsListEl) return;
            poolsListEl.innerHTML = skeletonRows(3);
            try {
                const statsData = await apiRequest(`/api/storage/zfs/pool/${encodeURIComponent(select.value)}/stats`);
                const stats = statsData.stats || {};
                poolsListEl.innerHTML = `<div class="ui-panel"><h3>Pool ${escapeHtml(select.value)} stats</h3><dl class="ui-kv">
                    <div><dt>Health</dt><dd>${escapeHtml(pools.find(p=>p.name===select.value)?.health||'—')}</dd></div>
                    <div><dt>Size</dt><dd>${escapeHtml(pools.find(p=>p.name===select.value)?.size||'—')}</dd></div>
                    <div><dt>Allocated</dt><dd>${escapeHtml(pools.find(p=>p.name===select.value)?.alloc||'—')}</dd></div>
                    <div><dt>Free</dt><dd>${escapeHtml(pools.find(p=>p.name===select.value)?.free||'—')}</dd></div>
                    <div><dt>Compression</dt><dd>${escapeHtml(stats.compression||'—')}</dd></div>
                    <div><dt>Dedup</dt><dd>${escapeHtml(stats.dedup||'—')}</dd></div>
                    <div><dt>Autoexpand</dt><dd>${escapeHtml(stats.autoexpand||'—')}</dd></div>
                </dl></div>`;
            } catch (e) {
                poolsListEl.innerHTML = errorState({ detail: e?.detail || 'Failed to load pool stats' });
            }
        };
        const loadDatasets = async () => {
            if (!datasetsListEl) return;
            datasetsListEl.innerHTML = skeletonRows(3);
            try {
                const dsData = await apiRequest(`/api/storage/zfs/datasets?${new URLSearchParams({ pool: select.value })}`);
                const datasets = dsData.datasets || [];
                if (!datasets.length) {
                    datasetsListEl.innerHTML = emptyState({ icon: 'folder', title: 'No datasets', hint: 'Create a dataset with the button below.' });
                    return;
                }
                const rows = datasets.map(ds => `
                    <tr data-testid="zfs-dataset-row-${escapeAttr(ds.name)}">
                        <td>${escapeHtml(ds.name)}</td>
                        <td>${escapeHtml(ds.type||'—')}</td>
                        <td>${escapeHtml(ds.mountpoint||'—')}</td>
                        <td>${escapeHtml(ds.used||'—')}</td>
                        <td>${escapeHtml(ds.compressratio||'—')}</td>
                        <td>${escapeHtml(ds.dedupratio||'—')}</td>
                        <td style="text-align:right;white-space:nowrap;">
                            <button class="ui-btn small" data-class="zfs-destroy" data-name="${escapeAttr(ds.name)}" data-testid="zfs-destroy-${escapeAttr(ds.name)}">Destroy</button>
                        </td>
                    </tr>`).join('');
                datasetsListEl.innerHTML = `<div class="ui-panel"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;"><h3>Datasets</h3><button class="ui-btn small" data-class="zfs-create" data-testid="zfs-create">Create dataset</button></div><div class="ui-table-wrap"><table class="ui-table"><thead><tr><th>Name</th><th>Type</th><th>Mountpoint</th><th>Used</th><th>Compress</th><th>Dedup</th><th></th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
                datasetsListEl.querySelectorAll('[data-class="zfs-destroy"]').forEach(btn => {
                    btn.addEventListener('click', () => {
                        const name = btn.dataset.name;
                        showConfirm({
                            title: 'Destroy dataset',
                            message: `Are you sure you want to destroy ${name}? This cannot be undone.`,
                            confirmText: 'Destroy',
                            onConfirm: async () => {
                                try {
                                    await apiRequest('/api/storage/zfs/datasets/destroy', { method: 'POST', body: JSON.stringify({ name, recursive: true }) });
                                    notify({ kind: 'success', title: 'Dataset destroyed', message: name });
                                    loadDatasets();
                                } catch (e) {
                                    showAlert({ title: 'Error', message: e?.detail || 'Failed to destroy dataset' });
                                }
                            }
                        });
                    });
                });
                datasetsListEl.querySelector('[data-class="zfs-create"]')?.addEventListener('click', () => {
                    showFormModal({
                        title: 'Create ZFS dataset',
                        fields: [
                            { name: 'name', label: 'Dataset name (pool/dataset)', type: 'text', required: true },
                            { name: 'mountpoint', label: 'Mountpoint (optional)', type: 'text' }
                        ],
                        onSubmit: async (values) => {
                            try {
                                await apiRequest('/api/storage/zfs/datasets/create', { method: 'POST', body: JSON.stringify(values) });
                                notify({ kind: 'success', title: 'Dataset created', message: values.name });
                                loadDatasets();
                            } catch (e) {
                                showAlert({ title: 'Error', message: e?.detail || 'Failed to create dataset' });
                            }
                        }
                    });
                });
            } catch (e) {
                datasetsListEl.innerHTML = errorState({ detail: e?.detail || 'Failed to load datasets' });
            }
        };
        select.addEventListener('change', () => { loadPools(); loadDatasets(); });
        content.querySelector('[data-class="zfs-refresh"]')?.addEventListener('click', () => { loadPools(); loadDatasets(); });
        await loadPools();
        await loadDatasets();
        shell.setStatus('');
    } catch (err) {
        if (!isCurrent()) return;
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Failed to load ZFS' });
        wireStateActions(content, { retry: () => _runSection('zfs') });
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
            ? `<a href="#" class="snap-dir-link" data-rel="${escapeAttr(rel)}" style="color:var(--text-1);font-weight:600;">${uiIcon('folder', ICON_SIZES.lg)} ${escapeHtml(entry.name)}/</a>`
            : `${uiIcon('fileText', ICON_SIZES.lg)} ${escapeHtml(entry.name)}`;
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
// RAID (admin) — mdadm array management (#517; backend endpoints from #516)
// ════════════════════════════════════════════════════════════════════════════

let _raidArrays = []; // last loaded arrays — members are excluded from the create dialog

async function loadRaidTab(isCurrent) {
    const content = shell.view;
    // Defense in depth: the rail hides this section for non-admins, but a stale
    // navigation token could still land here — every /api/storage/raid* endpoint
    // is require_admin anyway.
    if (!isAdmin()) {
        content.innerHTML = errorState({ detail: 'Admin access required — RAID arrays are managed by admins only.' });
        return;
    }
    content.innerHTML = skeletonRows(3);
    shell.setStatus('Loading RAID arrays…');
    try {
        // The arrays list is the shared mdstat read path (same source as the
        // Smart app). Reading it also triggers the server-side degradation
        // check (raid_service.check_degradation → emit_event, deduped), so a
        // degraded array surfaces through the global notification center —
        // this panel never builds its own toast for it.
        const [data, scrubData] = await Promise.all([
            apiRequest('/api/smart/raid'),
            apiRequest('/api/storage/raid/scrub').catch(() => ({ arrays: {} }))
        ]);
        if (!isCurrent()) return;
        _raidArrays = data.arrays || [];
        _renderRaidTab(data, scrubData.arrays || {});
    } catch (err) {
        if (!isCurrent()) return;
        shell.setStatus('');
        content.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load RAID status.' });
        logError('Storage: RAID status failed', err?.detail || err?.message || String(err));
    }
}

function _raidMemberTone(role) {
    if (role === 'faulty' || role === 'removed') return 'is-bad';
    if (role === 'spare' || role === 'blocked') return 'is-warn';
    return '';
}

async function _renderRaidTab(data, scrubMap = {}) {
    const content = shell.view;
    const arrays = data.arrays || [];
    shell.setStatus('');
    const degradedAny = arrays.some((a) => a.degraded);
    let body;
    if (!arrays.length) {
        body = emptyState({
            icon: 'disk',
            title: 'No RAID arrays',
            hint: data.mdstat_available === false
                ? 'The md driver is not loaded (no /proc/mdstat) on this host.'
                : 'Create a RAID1 mirror from the disks attached to this host.',
        });
    } else {
        // Fetch spare assignments for each array
        const spareMap = new Map();
        await Promise.all(arrays.map(async (arr) => {
            try {
                const resp = await apiRequest(`/api/storage/raid/${encodeURIComponent(arr.name)}/spare`);
                spareMap.set(arr.name, resp.spares || []);
            } catch {
                spareMap.set(arr.name, []);
            }
        }));
        body = arrays.map((a) => _raidArrayCard(a, scrubMap[a.name], spareMap.get(a.name) || [])).join('');
    }

    content.innerHTML = `
        <div class="ui-toolbar">
            <span class="ui-tag ${degradedAny ? 'is-bad' : 'is-ok'}" data-testid="storage-raid-count">${arrays.length} array${arrays.length === 1 ? '' : 's'}${degradedAny ? ' · degraded' : ''}</span>
            <button class="ui-btn small primary" data-testid="storage-raid-create-btn">${uiIcon('plus', ICON_SIZES.sm)} New RAID1</button>
            <button class="ui-btn small" data-testid="storage-raid-refresh-btn">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
        </div>
        <div data-testid="storage-raid-list">${body}</div>`;

    content.querySelector('[data-testid="storage-raid-create-btn"]')?.addEventListener('click', openRaidCreateDialog);
    content.querySelector('[data-testid="storage-raid-refresh-btn"]')?.addEventListener('click', () => _runSection('raid'));
    content.addEventListener('click', (event) => {
        const detailBtn = event.target.closest('[data-raid-detail]');
        if (detailBtn) { raidDetailAction(detailBtn.dataset.raidDetail); return; }
        const stopBtn = event.target.closest('[data-raid-stop]');
        if (stopBtn) { raidStopAction(stopBtn.dataset.raidStop); return; }
        const scrubBtn = event.target.closest('[data-raid-scrub]');
        if (scrubBtn) { raidScrubAction(scrubBtn.dataset.raidScrub); }
        const spareBtn = event.target.closest('[data-raid-spare]');
        if (spareBtn) { openRaidSpareDialog(spareBtn.dataset.raidSpare); }
        const growBtn = event.target.closest('[data-raid-grow]');
        if (growBtn) { openRaidGrowDialog(growBtn.dataset.raidGrow); return; }
        const replaceBtn = event.target.closest('[data-raid-replace]');
        if (replaceBtn) { openRaidReplaceWizard(replaceBtn.dataset.raidReplace); }
    });
}

function _raidArrayCard(array, scrubInfo, spares = []) {
    const name = array.name || '?';
    const safe = escapeAttr(name);
    let tone = 'is-ok';
    let label = 'Active';
    if (array.state !== 'active') { tone = 'is-bad'; label = 'Inactive'; }
    else if (array.degraded) { tone = 'is-warn'; label = 'Degraded'; }
    const members = (array.members || []).map((member) => {
        const device = member.device || '?';
        return `<span class="ui-tag ${_raidMemberTone(member.role)}" title="${escapeAttr(member.role)}" data-testid="storage-raid-member-${safe}-${escapeAttr(device)}">${escapeHtml(device)}${member.slot != null ? ` [${escapeHtml(String(member.slot))}]` : ''} · ${escapeHtml(member.role || '?')}</span>`;
    }).join(' ');
    const disks = array.total_disks != null
        ? `${array.active_disks ?? '?'}/${array.total_disks} disks` : '';
    const scrubStatus = scrubInfo?.status || 'idle';
    const mismatch = scrubInfo?.mismatch_count ?? 0;
    const lastScrub = scrubInfo?.last_scrub ? new Date(scrubInfo.last_scrub).toLocaleString() : '—';
    const scrubTone = mismatch > 0 ? 'is-bad' : scrubStatus === 'running' ? 'is-warn' : 'is-ok';
    const scrubLabel = scrubStatus === 'running' ? 'Scrubbing…' : mismatch > 0 ? `Mismatches: ${mismatch}` : 'Scrub OK';
    const spareInfo = spares.length ? `<span class="ui-tag is-info" data-testid="storage-raid-spare-${safe}">${spares.length} spare${spares.length > 1 ? 's' : ''}</span>` : '<span class="ui-muted">No spares assigned</span>';
    const spareList = spares.length ? spares.map(s => `<span class="ui-tag is-warn">${escapeHtml(s)}</span>`).join(' ') : '';
    const replaceBtn = array.degraded ? `<button class="ui-btn small primary" data-raid-replace="${safe}" data-testid="storage-raid-replace-${safe}">Replace disk</button>` : '';
    const syncPercent = array.sync_percent != null ? `${array.sync_percent}%` : null;
    const syncAction = array.sync_action ? `${array.sync_action}` : null;
    const syncRow = syncPercent ? `<div class="ui-row" style="margin-top:6px;"><span class="ui-muted">Sync:</span> <span class="ui-tag is-warn" data-testid="storage-raid-sync-${safe}">${syncAction ? escapeHtml(syncAction) + ' ' : ''}${escapeHtml(syncPercent)}</span></div>` : '';
    return `<section class="ui-panel" data-testid="storage-raid-${safe}">
        <div class="ui-toolbar">
            <div>
                <h2>${escapeHtml(name)}${array.level ? ` · ${escapeHtml(array.level)}` : ''}</h2>
                <p class="ui-muted">${escapeHtml(disks)}${array.size_bytes ? ` · ${escapeHtml(formatBytes(array.size_bytes))}` : ''}</p>
            </div>
            <span class="ui-tag ${tone}" data-testid="storage-raid-status-${safe}">${label}</span>
        </div>
        <div class="ui-panel-body">
            <div class="ui-row">${members || '<span class="ui-muted">No members reported</span>'}</div>
            ${syncRow}
            <div class="ui-row" style="margin-top:6px;">
                <span class="ui-tag ${scrubTone}" data-testid="storage-raid-scrub-${safe}">${scrubLabel}</span>
                <span class="ui-muted" style="font-size:12px;">Last scrub: ${escapeHtml(lastScrub)}</span>
            </div>
            <div class="ui-row" style="margin-top:8px;">
                <span class="ui-muted">Spares:</span>
                ${spareInfo}
            </div>
            ${spareList ? `<div class="ui-row" style="margin-top:4px;">${spareList}</div>` : ''}
            <div class="ui-row ui-row-actions-end" style="margin-top:10px;">
                ${replaceBtn}
                <button class="ui-btn small" data-raid-detail="${safe}" data-testid="storage-raid-detailbtn-${safe}">Member health</button>
                <button class="ui-btn small" data-raid-scrub="${safe}" data-testid="storage-raid-scrubbtn-${safe}">Start scrub</button>
                <button class="ui-btn small" data-raid-spare="${safe}" data-testid="storage-raid-sparebtn-${safe}">Manage spares</button>
                <button class="ui-btn small" data-raid-grow="${safe}" data-testid="storage-raid-grow-${safe}">Grow array</button>
                <button class="ui-btn small danger" data-raid-stop="${safe}" data-testid="storage-raid-stop-${safe}">Stop array</button>
            </div>
            <div data-raid-detail-host="${safe}" data-testid="storage-raid-detail-${safe}" style="display:none;"></div>
        </div>
    </section>`;
}

async function raidDetailAction(md) {
    const host = shell.view.querySelector(`[data-raid-detail-host="${CSS.escape(md)}"]`);
    if (!host) return;
    if (host.style.display !== 'none') { host.style.display = 'none'; return; }
    host.style.display = 'block';
    host.innerHTML = skeletonRows(2);
    try {
        const detail = await apiRequest(`/api/storage/raid/${encodeURIComponent(md)}`);
        if (!shell.root.isConnected) return;
        const members = (detail.members || []).map((m) => {
            const tone = m.healthy ? 'is-ok' : 'is-bad';
            return `<tr>
                <td>${escapeHtml(String(m.number ?? '?'))}</td>
                <td>${escapeHtml(m.device || '—')}</td>
                <td><span class="ui-tag ${tone}" data-testid="storage-raid-memberhealth-${escapeAttr(md)}-${escapeAttr(m.device || String(m.number))}">${escapeHtml(m.state || '?')}</span></td>
            </tr>`;
        }).join('');
        host.innerHTML = `
            <div class="ui-toolbar" style="margin-top:10px;">
                <h3>${escapeHtml(detail.md || md)}${detail.level ? ` · ${escapeHtml(detail.level)}` : ''}</h3>
                <span class="ui-tag ${/healthy|clean/i.test(detail.state || '') ? 'is-ok' : 'is-warn'}" data-testid="storage-raid-state-${escapeAttr(md)}">${escapeHtml(detail.state || 'unknown')}</span>
            </div>
            ${members ? `<table class="ui-table">
                <thead><tr><th>#</th><th>Device</th><th>State</th></tr></thead>
                <tbody>${members}</tbody>
            </table>` : '<p class="ui-muted">No member table reported by mdadm.</p>'}`;
    } catch (err) {
        host.innerHTML = errorState({ detail: err?.detail || err?.message || 'Could not load array detail.' });
        logError(`Storage: RAID detail ${md} failed`, err?.detail || err?.message || String(err));
    }
}

async function raidStopAction(md) {
    const ok = await showConfirm(
        `Stop RAID array ${md}`,
        `This stops /dev/${md} and removes its mdadm superblocks from the member disks. The data on the array becomes inaccessible (the disks keep their partition tables). Continue?`,
    );
    if (!ok) return;
    const task = startTask({
        appId: 'storage',
        title: `Stopping RAID array ${md}`,
        detail: 'mdadm --stop via the ethos-raid helper…',
        testIdPrefix: 'raid-op',
    });
    try {
        await apiRequest('/api/storage/raid/stop', { method: 'POST', body: { md } });
        task.finish('done', { detail: `Stopped ${md}` });
        notify({ kind: 'success', message: `RAID array ${md} stopped` });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        task.finish('failed', { detail: msg });
        logError(`Storage: RAID stop ${md} failed`, msg);
        notify({ kind: 'error', message: msg });
        _runSection('raid');
        return;
    }
    _runSection('raid');
}

async function raidScrubAction(md) {
    const ok = await showConfirm(
        `Start RAID scrub ${md}`,
        `This starts a read-only consistency check (scrub) for /dev/${md}. The array will be scanned for mismatches/bad blocks. This may take a long time and will increase disk load. Continue?`,
    );
    if (!ok) return;
    const task = startTask({
        appId: 'storage',
        title: `Scrubbing RAID array ${md}`,
        detail: 'mdadm --action=check via the ethos-raid helper…',
        testIdPrefix: 'raid-op',
    });
    try {
        await apiRequest(`/api/storage/raid/${encodeURIComponent(md)}/scrub`, { method: 'POST' });
        task.finish('done', { detail: `Scrub started for ${md}` });
        notify({ kind: 'success', message: `RAID scrub started for ${md}` });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        task.finish('failed', { detail: msg });
        logError(`Storage: RAID scrub ${md} failed`, msg);
        notify({ kind: 'error', message: msg });
        _runSection('raid');
        return;
    }
    _runSection('raid');
}

async function openRaidReplaceWizard(md) {
    // Simple wizard: select faulty disk to remove and replacement disk to add
    try {
        const data = await apiRequest(`/api/storage/raid/${encodeURIComponent(md)}`);
        const members = data.members || [];
        const faulty = members.filter(m => m.role === 'faulty' || m.role === 'removed');
        if (!faulty.length) {
            notify({ kind: 'error', message: 'No faulty member found for ' + md });
            return;
        }
        // Load disks
        const disksData = await apiRequest('/api/storage/disks');
        const disks = disksData.disks || [];
        const memberDevices = new Set(members.map(m => m.device));
        const candidates = disks.filter(d => d.name && !memberDevices.has(d.name));
        const diskOptions = candidates.map(d => `<option value="${d.name}">${d.name} — ${d.size_human || ''}</option>`).join('');
        const faultyOptions = faulty.map(f => `<option value="${f.device}">${f.device} (${f.role})</option>`).join('');
        const values = await showFormModal({
            title: `Replace disk — ${md}`,
            confirmLabel: 'Replace',
            bodyHtml: `
                <p style="margin:0 0 12px;">Select faulty disk to remove and replacement disk to add.</p>
                <label>Faulty disk</label>
                <select class="ethos-modal-input" name="faulty" aria-label="Faulty disk">${faultyOptions}</select>
                <div style="margin-top:10px;"><label>Replacement disk</label>
                <select class="ethos-modal-input" name="newdisk" aria-label="Replacement disk">${diskOptions}</select></div>
            `
        });
        if (!values) return;
        // Step 1: remove faulty
        const task = startTask({ appId: 'storage', title: `Replacing disk in ${md}`, detail: 'Removing faulty member…' });
        try {
            await apiRequest('/api/storage/raid/remove', { method: 'POST', body: { md, disk: values.faulty } });
            notify({ kind: 'success', message: `Removed ${values.faulty} from ${md}` });
            task.update({ detail: 'Adding replacement disk…' });
            await apiRequest('/api/storage/raid/add', { method: 'POST', body: { md, disks: [values.newdisk] } });
            task.finish('done', { detail: 'Rebuild started' });
            notify({ kind: 'success', message: `Replacement disk ${values.newdisk} added — rebuild started` });
        } catch (err) {
            task.finish('failed', { detail: err?.detail || err?.message });
            notify({ kind: 'error', message: err?.detail || err?.message || 'Replace failed' });
            return;
        }
        _runSection('raid');
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not start wizard' });
    }
}

function _nextFreeMdName() {
    const used = new Set(_raidArrays.map((a) => a.name));
    for (let i = 0; i < 16; i += 1) {
        const candidate = `md${i}`;
        if (!used.has(candidate)) return candidate;
    }
    return 'md0';
}

async function openRaidCreateDialog() {
    let disks = [];
    try {
        const data = await apiRequest('/api/storage/disks');
        disks = data.disks || [];
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || 'Could not load the disk list.' });
        return;
    }
    // Disks that already belong to an array are never offered — creating over
    // a live member would destroy it. Members are usually partitions
    // (/dev/sdb1, /dev/nvme0n1p1), so the whole-disk parent is excluded too.
    const memberDevices = new Set();
    for (const array of _raidArrays) {
        for (const member of array.members || []) {
            if (!member.device) continue;
            memberDevices.add(member.device);
            const parent = member.device.replace(/p?\d+$/, '');
            if (parent && parent !== member.device) memberDevices.add(parent);
        }
    }
    const candidates = disks.filter((d) => d.name && !memberDevices.has(d.name));
    if (candidates.length < 2) {
        notify({ kind: 'error', message: 'RAID1 needs at least two free disks — none available.' });
        return;
    }
    const diskRows = candidates.map((d) => `
        <label style="display:flex;gap:8px;align-items:center;margin-bottom:6px;font-size:13px;">
            <input type="checkbox" name="${escapeAttr(d.name)}" value="${escapeAttr(d.name)}" data-testid="storage-raid-disk-${escapeAttr(d.name)}">
            <span>${escapeHtml(d.name)} — ${escapeHtml(d.size_human || formatBytes(d.size_bytes) || '?')}${d.model ? ` · ${escapeHtml(d.model)}` : ''}</span>
        </label>`).join('');
    const values = await showFormModal({
        title: 'New RAID1 array',
        danger: true,
        confirmLabel: 'Create',
        bodyHtml: `
            <p style="${FIELD_DANGER}">${uiIcon('alert', ICON_SIZES.lg)} Creating a RAID1 array initializes the selected disks — all data on them is destroyed.</p>
            <div style="${FIELD_LABEL}">Array name</div>
            <input type="text" name="md" value="${_nextFreeMdName()}" data-testid="storage-raid-md-input" style="width:100%;margin-bottom:12px;">
            <div style="${FIELD_LABEL}">Member disks (pick at least 2)</div>
            ${diskRows}
            <p style="${FIELD_NOTE}">RAID1 mirrors data across the picks for redundancy. Disks that are already array members are excluded.</p>`,
        validate: (v) => {
            const md = String(v.md || '').trim();
            if (!/^md[a-z0-9]{1,3}$/i.test(md)) return 'Array name must look like md0 (md + 1–3 characters).';
            const picked = candidates.filter((d) => v[d.name]);
            if (picked.length < 2) return 'Pick at least two disks for a RAID1 mirror.';
            return null;
        },
    });
    if (!values) return;
    const md = String(values.md).trim();
    const picked = candidates.filter((d) => values[d.name]).map((d) => d.name);
    const task = startTask({
        appId: 'storage',
        title: `Creating RAID1 ${md}`,
        detail: `mdadm --create via the ethos-raid helper (${picked.join(', ')})…`,
        testIdPrefix: 'raid-op',
    });
    try {
        await apiRequest('/api/storage/raid', { method: 'POST', body: { md, disks: picked } });
        task.finish('done', { detail: `Created ${md}` });
        notify({ kind: 'success', message: `RAID1 array ${md} created from ${picked.join(', ')}` });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        task.finish('failed', { detail: msg });
        logError(`Storage: RAID create ${md} failed`, msg);
        notify({ kind: 'error', message: msg });
        _runSection('raid');
        return;
    }
    _runSection('raid');
}

async function openRaidGrowDialog(md) {
    const values = await showFormModal({
        title: `Grow RAID array ${md}`,
        danger: true,
        confirmLabel: 'Grow',
        bodyHtml: `
            <p style="${FIELD_DANGER}">${uiIcon('alert', ICON_SIZES.lg)} Growing a RAID array is destructive and may take hours. Data will be reshaped in-place; do not power off the host.</p>
            <div style="${FIELD_LABEL}">Target level (1=RAID1, 5=RAID5, 6=RAID6)</div>
            <input type="number" name="level" value="5" min="1" max="6" data-testid="storage-raid-grow-level" style="width:100%;margin-bottom:12px;">
            <div style="${FIELD_LABEL}">Target raid devices count</div>
            <input type="number" name="raid_devices" value="3" min="1" max="15" data-testid="storage-raid-grow-devices" style="width:100%;margin-bottom:12px;">
            <p style="${FIELD_NOTE}">The array will be reshaped via mdadm --grow. Ensure disks have been added first and the filesystem is unmounted or supports online grow.</p>
        `,
        validate: (v) => {
            const level = Number(v.level);
            const raid_devices = Number(v.raid_devices);
            if (![1,5,6].includes(level)) return 'Level must be 1, 5 or 6.';
            if (!Number.isInteger(raid_devices) || raid_devices < 1) return 'Raid devices must be an integer >= 1.';
            return null;
        },
    });
    if (!values) return;
    const level = Number(values.level);
    const raid_devices = Number(values.raid_devices);
    const task = startTask({
        appId: 'storage',
        title: `Growing RAID ${md}`,
        detail: `mdadm --grow to level ${level} with ${raid_devices} devices…`,
        testIdPrefix: 'raid-op',
    });
    try {
        await apiRequest('/api/storage/raid/grow', { method: 'POST', body: { md, level, raid_devices } });
        task.finish('done', { detail: `Grew ${md}` });
        notify({ kind: 'success', message: `RAID array ${md} grew to level ${level} with ${raid_devices} devices` });
    } catch (err) {
        const msg = err?.detail || err?.message || 'Unknown error';
        task.finish('failed', { detail: msg });
        logError(`Storage: RAID grow ${md} failed`, msg);
        notify({ kind: 'error', message: msg });
        _runSection('raid');
        return;
    }
    _runSection('raid');
}
