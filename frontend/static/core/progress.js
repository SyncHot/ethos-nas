// EthOS NAS — Unified task/progress center
//
// ONE component for every long-running action: uploads, copy/move, delete,
// trash/purge, package install/update, Docker engine install, backups, …
// Apps must never hand-roll progress bars or their own floating panels — call
// startTask() and drive it with update()/finish().
//
// Two hosts, one design:
//   * default            → row in the floating panel (#taskProgressPanel,
//                          bottom-right, stacks every app's running tasks)
//   * `host: <element>`  → inline row with the same markup/CSS/a11y inside an
//                          app window (Packages banner, Docker box …)
//
// Lifecycle: running → done | failed | cancelled. Finished rows stay visible
// until the user clears them or closes the panel — failed work never
// disappears on a timer. `retry` adds a Retry button on failed tasks.
//
// Events: window `ethos:tasks-changed` with {running, done, failed, cancelled,
// total, percent, byApp} (throttled; immediate on status changes).

import { formatBytes } from './utils.js';

const EVENT_THROTTLE_MS = 150;
const MAX_FINISHED_TASKS = 12;

/** @type {Map<string, object>} */
const _tasks = new Map();
let _seq = 0;
let _lastEventAt = 0;
let _eventTimer = null;
// The user pressed × on the floating panel: keep it closed while the same
// tasks keep streaming updates (a 4 GB download used to un-hide it on every
// progress tick). Any new task or an explicit chip click re-opens it.
let _panelDismissed = false;

// Footprint contract (docs/progress-ui.md → Footprint). The panel is
// `position: fixed` above every app window, so instead of fighting windows over
// z-index it *publishes* the space it occupies and the shell reserves it:
//   --task-panel-h / --task-panel-w   real panel box in px (0px while hidden)
//   data-task-panel-state             hidden | idle | active
// An idle panel (finished rows only) collapses to its header, so the reserved
// strip shrinks back by itself; a running task always keeps it expanded.
const PANEL_ID = 'taskProgressPanel';
const PANEL_GAP_PX = 0;   // reserved space is exactly the measured box
let _panelExpanded = false;   // user expanded the idle panel by hand
let _metricsFrame = null;     // rAF handle for _schedulePanelMetrics()
let _resizeBound = false;

/**
 * Start a task and render its first state.
 *
 * @param {object} opts
 * @param {string} [opts.appId]          owning app id ('files', 'uploads', …)
 * @param {string} opts.title            primary label (file name, job name…)
 * @param {number} [opts.total]          item count for item-based progress
 * @param {string} [opts.detail]         secondary line (bytes, step, current item)
 * @param {Element} [opts.host]          inline host element (default: floating panel)
 * @param {string} [opts.testIdPrefix]   data-testid prefix (default 'task')
 * @param {Function} [opts.retry]        called when the user clicks Retry on a failure
 * @param {Function} [opts.onCancel]     called when the user clicks Cancel on a running task (#460)
 * @param {Function} [opts.onDismiss]    called when the row is cleared/hidden
 * @returns {object} task handle: {id, update, finish, dismiss, snapshot}
 */
export function startTask(opts = {}) {
    const {
        appId = 'system', title = 'Working…', total = 0, detail = '',
        host = null, testIdPrefix = 'task', retry = null, onCancel = null, onDismiss = null,
    } = opts;
    _seq += 1;
    const task = {
        id: `task-${Date.now().toString(36)}-${_seq.toString(36)}`,
        appId, title: String(title), detail: String(detail || ''),
        total: Math.max(0, Number(total) || 0), index: 0, percent: null,
        status: 'running', log: '', startedAt: Date.now(),
        bytesDone: 0, bytesTotal: 0,
        host: host || null, testIdPrefix, retry, onCancel, onDismiss,
        el: null, dismissed: false,
    };
    _tasks.set(task.id, task);
    _panelDismissed = false;   // new work is worth showing again
    _render(task);
    _emit(true);
    return _handle(task);
}

/** Update a running (or finished) task. Unknown fields are left untouched. */
export function updateTask(taskId, patch = {}) {
    const task = _tasks.get(taskId);
    if (task) _update(task, patch);
}

/** Finish a task: status 'done' | 'failed' | 'cancelled'. */
export function finishTask(taskId, status = 'done', patch = {}) {
    const task = _tasks.get(taskId);
    if (task) _finish(task, status, patch);
}

/**
 * Remove finished tasks (all apps, or one app).
 * `globalOnly` keeps inline rows of running apps untouched.
 */
export function clearFinishedTasks(appId = null, { globalOnly = false } = {}) {
    for (const [taskId, task] of [..._tasks]) {
        if (task.status === 'running') continue;
        if (appId && task.appId !== appId) continue;
        if (globalOnly && task.host) continue;
        _dismiss(taskId);
    }
}

/** Re-open the floating panel (also used by the File Manager upload chip). */
export function showTaskPanel() {
    // Nothing running and no finished row left to show — an empty "Tasks" box in
    // the corner reads as a bug (the File Manager chip stays clickable when the
    // queue is empty), so keep the panel hidden instead of unhiding it blank.
    if (!_tasks.size) {
        const panel = document.getElementById(PANEL_ID);
        if (panel) panel.style.display = 'none';
        _refreshPanelChrome();
        return;
    }
    _panelDismissed = false;
    _ensurePanel();
}

/** Aggregate counters — used by status bars/chips. */
export function getTaskStatus() {
    return _snapshot();
}

/** Current task count for one app (e.g. uploads) and their aggregate state. */
export function getAppTaskStatus(appId) {
    const snap = _snapshot();
    return { count: snap.byApp[appId] || 0, ...snap };
}

// ── Task handle ─────────────────────────────────────────────────────────────

function _handle(task) {
    return {
        get id() { return task.id; },
        update(patch = {}) { _update(task, patch); return this; },
        finish(status = 'done', patch = {}) { _finish(task, status, patch); return this; },
        dismiss() { _dismiss(task.id); },
        get snapshot() { return _taskSnapshot(task); },
    };
}

function _update(task, patch) {
    if (!task || task.dismissed) return;
    if (patch.title != null) task.title = String(patch.title);
    if (patch.detail != null) task.detail = String(patch.detail);
    if (patch.log != null) task.log = String(patch.log);
    if (patch.total != null) task.total = Math.max(0, Number(patch.total) || 0);
    if (patch.index != null) task.index = Math.max(0, Number(patch.index) || 0);
    if (patch.bytesDone != null) task.bytesDone = Number(patch.bytesDone) || 0;
    if (patch.bytesTotal != null) task.bytesTotal = Number(patch.bytesTotal) || 0;
    if (patch.percent !== undefined) {
        task.percent = patch.percent == null ? null
            : Math.max(0, Math.min(100, Number(patch.percent) || 0));
    } else if (patch.index != null && task.total > 0) {
        task.percent = Math.min(100, (task.index / task.total) * 100);
    }
    if (patch.status) task.status = patch.status;
    _render(task);
    _emit(false);
}

function _finish(task, status, patch = {}) {
    if (!task || task.dismissed) return;
    const final = status === 'done' ? 'done' : status === 'cancelled' ? 'cancelled' : 'failed';
    if (patch.title != null) task.title = String(patch.title);
    if (patch.detail != null) task.detail = String(patch.detail);
    if (patch.log != null) task.log = String(patch.log);
    if (patch.bytesDone != null) task.bytesDone = Number(patch.bytesDone) || 0;
    if (patch.bytesTotal != null) task.bytesTotal = Number(patch.bytesTotal) || 0;
    if (patch.percent != null) {
        task.percent = Math.max(0, Math.min(100, Number(patch.percent) || 0));
    } else if (final === 'done') {
        task.percent = 100;
    }
    task.status = final;
    _render(task);
    _emit(true);
    _pruneFinished();
}

function _dismiss(taskId) {
    const task = _tasks.get(taskId);
    if (!task) return;
    task.dismissed = true;
    if (task.el && task.el.parentNode) task.el.remove();
    if (task.host) task.host.replaceChildren();
    _tasks.delete(taskId);
    _maybeHidePanel();
    _refreshPanelChrome();
    _emit(true);
    try { if (typeof task.onDismiss === 'function') task.onDismiss(task); } catch { /* non-fatal */ }
}

function _pruneFinished() {
    const finished = [..._tasks.values()].filter(t => t.status !== 'running');
    for (const task of finished.slice(0, Math.max(0, finished.length - MAX_FINISHED_TASKS))) {
        _dismiss(task.id);
    }
}

// ── Rendering (one markup for every host) ───────────────────────────────────

function _render(task) {
    if (task.host) _renderInline(task);
    else _renderPanelRow(task);
}

function _buildRow(task) {
    const p = task.testIdPrefix;
    const row = document.createElement('div');
    row.className = 'task-progress-item';
    row.id = `task-entry-${task.id}`;
    row.dataset.app = task.appId;
    row.setAttribute('data-testid', `${p}-item`);

    const head = document.createElement('div');
    head.className = 'task-progress-head';

    const name = document.createElement('span');
    name.className = 'task-progress-name';
    name.setAttribute('data-testid', `${p}-title`);

    const percent = document.createElement('span');
    percent.className = 'task-progress-pct';
    percent.setAttribute('data-testid', `${p}-percent`);
    head.append(name, percent);

    const track = document.createElement('div');
    track.className = 'task-progress-bar-track';
    track.setAttribute('data-testid', `${p}-progress`);
    track.setAttribute('role', 'progressbar');
    track.setAttribute('aria-valuemin', '0');
    track.setAttribute('aria-valuemax', '100');

    const fill = document.createElement('div');
    fill.className = 'task-progress-bar';
    fill.setAttribute('data-testid', `${p}-fill`);
    track.append(fill);

    const label = document.createElement('span');
    label.className = 'task-progress-label';
    label.setAttribute('data-testid', `${p}-step`);

    const log = document.createElement('span');
    log.className = 'task-progress-log';
    log.setAttribute('data-testid', `${p}-log`);

    const error = document.createElement('div');
    error.className = 'task-progress-error';
    error.setAttribute('data-testid', `${p}-error`);

    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'task-progress-cancel';
    cancel.setAttribute('data-testid', `${p}-cancel`);
    cancel.textContent = 'Cancel';

    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'task-progress-retry';
    retry.setAttribute('data-testid', `${p}-retry`);
    retry.textContent = 'Retry';

    row.append(head, track, label, log, error, cancel, retry);
    cancel.addEventListener('click', () => {
        if (typeof task.onCancel === 'function') task.onCancel();
    });
    retry.addEventListener('click', () => {
        if (typeof task.retry === 'function') task.retry();
    });
    return row;
}

function _applyRow(task) {
    const row = task.el;
    if (!row) return;
    const pct = task.percent;
    const running = task.status === 'running';

    const nameEl = row.querySelector('.task-progress-name');
    nameEl.textContent = task.title;
    nameEl.title = task.title;

    const pctEl = row.querySelector('.task-progress-pct');
    pctEl.textContent = pct == null
        ? (running ? '' : (task.status === 'done' ? '100%' : ''))
        : `${Math.round(pct)}%`;

    const track = row.querySelector('.task-progress-bar-track');
    const bar = row.querySelector('.task-progress-bar');
    const indeterminate = pct == null && running;
    track.classList.toggle('is-indeterminate', indeterminate);
    bar.style.width = indeterminate ? '' : `${pct == null ? 0 : pct}%`;
    if (pct == null) track.removeAttribute('aria-valuenow');
    else track.setAttribute('aria-valuenow', String(Math.round(pct)));
    track.setAttribute('aria-label', task.title);

    let detail = task.detail || '';
    if (task.total > 1) {
        const current = Math.min(task.index + 1, task.total);
        detail = detail ? `${detail} · ${current}/${task.total}` : `${current}/${task.total}`;
    }
    if (task.bytesTotal > 0) {
        const bytes = `${formatBytes(task.bytesDone)} / ${formatBytes(task.bytesTotal)}`;
        detail = detail ? `${bytes} · ${detail}` : bytes;
    }
    const labelEl = row.querySelector('.task-progress-label');
    labelEl.textContent = detail;
    labelEl.style.display = detail ? '' : 'none';

    const logEl = row.querySelector('.task-progress-log');
    logEl.textContent = task.log || '';
    logEl.title = task.log || '';
    logEl.style.display = task.log ? '' : 'none';

    const errorEl = row.querySelector('.task-progress-error');
    const errorText = task.status === 'failed' ? (task.detail || '') : '';
    errorEl.textContent = errorText;
    errorEl.style.display = errorText ? '' : 'none';
    if (errorText) labelEl.style.display = 'none';  // no duplicated message

    const cancelEl = row.querySelector('.task-progress-cancel');
    const canCancel = running && typeof task.onCancel === 'function';
    cancelEl.style.display = canCancel ? '' : 'none';

    const retryEl = row.querySelector('.task-progress-retry');
    const canRetry = task.status === 'failed' && typeof task.retry === 'function';
    retryEl.style.display = canRetry ? '' : 'none';

    row.classList.toggle('is-done', task.status === 'done');
    row.classList.toggle('is-failed', task.status === 'failed');
    row.classList.toggle('is-cancelled', task.status === 'cancelled');
}

function _renderInline(task) {
    const host = task.host;
    if (!host) return;
    if (!task.el || !host.contains(task.el)) {
        host.replaceChildren();
        task.el = _buildRow(task);
        task.el.classList.add('task-progress-item-inline');
        host.appendChild(task.el);
    }
    _applyRow(task);
}

// ── Floating panel ──────────────────────────────────────────────────────────

function _ensurePanel() {
    // The phone PWAs render their own progress (per-row bars) and must not get the
    // desktop task panel: they set `window.__ethosProgressNoPanel = true`.
    if (typeof window !== 'undefined' && window.__ethosProgressNoPanel) return null;
    let panel = document.getElementById('taskProgressPanel');
    if (!panel) {
        panel = document.createElement('div');
        panel.id = 'taskProgressPanel';
        panel.className = 'task-progress-panel';
        document.body.appendChild(panel);
    }

    if (!panel.querySelector('.task-progress-header')) {
        panel.replaceChildren();
        const header = document.createElement('div');
        header.className = 'task-progress-header';

        // The header is the collapse toggle. It is a <button>, and the
        // clear/close buttons stay in their own sibling <span> (never nested).
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'task-progress-toggle';
        toggle.dataset.testid = 'task-progress-toggle';
        toggle.setAttribute('aria-expanded', 'true');
        toggle.setAttribute('aria-controls', 'taskProgressBody');
        toggle.title = 'Show/hide task details';

        const chevron = document.createElement('span');
        chevron.className = 'task-progress-chevron';
        chevron.setAttribute('aria-hidden', 'true');
        chevron.textContent = '\u25be';

        const title = document.createElement('span');
        title.className = 'task-progress-title';
        title.textContent = '\u{1F5C2} Tasks';

        const summary = document.createElement('span');
        summary.className = 'task-progress-summary';
        summary.dataset.testid = 'task-progress-summary';

        toggle.append(chevron, title, summary);

        const actions = document.createElement('span');
        actions.className = 'task-progress-header-actions';

        const clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'task-progress-clear';
        clearBtn.dataset.testid = 'task-progress-clear';
        clearBtn.title = 'Clear finished tasks';
        clearBtn.textContent = '\u2713';

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'task-progress-close';
        closeBtn.dataset.testid = 'task-progress-close';
        closeBtn.title = 'Hide';
        closeBtn.textContent = '\u00d7';

        actions.append(clearBtn, closeBtn);
        header.append(toggle, actions);

        const body = document.createElement('div');
        body.className = 'task-progress-body';
        body.id = 'taskProgressBody';
        body.setAttribute('role', 'status');
        body.setAttribute('aria-live', 'polite');

        panel.append(header, body);

        toggle.addEventListener('click', _togglePanelBody);
        closeBtn.addEventListener('click', _hidePanel);
        clearBtn.addEventListener('click', () => {
            clearFinishedTasks(null, { globalOnly: true });
            _updateSummary();
        });
    }

    // The placeholder in index.html ships display:none — always unhide here,
    // unless the user explicitly closed the panel: progress ticks must not pop
    // it back while the same job is still running.
    if (!_panelDismissed) panel.style.display = '';
    panel.setAttribute('data-testid', 'task-progress-panel');

    if (!_resizeBound) {
        _resizeBound = true;
        window.addEventListener('resize', _schedulePanelMetrics, { passive: true });
    }
    _refreshPanelChrome();
    return panel;
}

function _renderPanelRow(task) {
    const panel = _ensurePanel();
    if (!panel) return;   // phone pages opt out of the floating panel
    const body = panel.querySelector('.task-progress-body');
    if (!task.el || !body.contains(task.el)) {
        task.el = _buildRow(task);
        body.appendChild(task.el);
    }
    _applyRow(task);
    _updateSummary();
    _refreshPanelChrome();
}

function _hidePanel() {
    _panelDismissed = true;
    _panelExpanded = false;
    const panel = document.getElementById(PANEL_ID);
    if (panel) panel.style.display = 'none';
    clearFinishedTasks(null, { globalOnly: true });
    _refreshPanelChrome();
}

function _maybeHidePanel() {
    const hasGlobal = [..._tasks.values()].some(t => !t.host);
    if (hasGlobal) return;
    const panel = document.getElementById(PANEL_ID);
    if (panel) panel.style.display = 'none';
}

// ── Panel footprint (collapse + published size) ──────────────────────────────

function _panelEl() {
    return document.querySelector(`#${PANEL_ID}`);
}

function _panelIsVisible(panel) {
    return !!panel && getComputedStyle(panel).display !== 'none';
}

function _hasRunningTasks() {
    for (const task of _tasks.values()) {
        if (task.status === 'running') return true;
    }
    return false;
}

/** Apply the collapsed/idle classes and the aria-expanded state (no layout reads). */
function _syncCollapsed() {
    const panel = _panelEl();
    if (!panel) return;
    const visible = _panelIsVisible(panel);
    const running = _hasRunningTasks();
    // Live progress is never hidden: a running task always resets the manual
    // expansion, so the panel drops back to its chip the next time it goes idle.
    if (running) _panelExpanded = false;
    const collapsed = visible && !running && !_panelExpanded;
    panel.classList.toggle('is-collapsed', collapsed);
    panel.classList.toggle('is-idle', visible && !running);
    const toggle = panel.querySelector('[data-testid="task-progress-toggle"]');
    if (toggle) toggle.setAttribute('aria-expanded', String(!collapsed));
}

/** Measure the panel and publish --task-panel-h/-w + data-task-panel-state. */
function _syncPanelMetrics() {
    const root = document.documentElement;
    if (!root) return;
    const panel = _panelEl();
    const visible = _panelIsVisible(panel);
    const running = _hasRunningTasks();
    let height = 0;
    let width = 0;
    if (visible) {
        const rect = panel.getBoundingClientRect();
        height = Math.round(rect.height) || 0;
        width = Math.round(rect.width) || 0;
    }
    root.style.setProperty('--task-panel-h', `${height ? height + PANEL_GAP_PX : 0}px`);
    root.style.setProperty('--task-panel-w', `${width}px`);
    let state = 'hidden';
    if (visible) state = running ? 'active' : 'idle';
    root.dataset.taskPanelState = state;
}

/** rAF-throttled _syncPanelMetrics(): class toggles now, the layout read next frame. */
function _schedulePanelMetrics() {
    if (_metricsFrame != null) return;
    const schedule = typeof requestAnimationFrame === 'function'
        ? requestAnimationFrame
        : (cb) => setTimeout(cb, 16);
    _metricsFrame = schedule(() => {
        _metricsFrame = null;
        _syncPanelMetrics();
    });
}

function _refreshPanelChrome() {
    _syncCollapsed();
    _schedulePanelMetrics();
}

/** Header click: expand an idle panel, collapse it again, never hide live work. */
function _togglePanelBody() {
    if (_hasRunningTasks()) return;
    _panelExpanded = !_panelExpanded;
    _refreshPanelChrome();
}

function _updateSummary() {
    const el = document.querySelector('#taskProgressPanel [data-testid="task-progress-summary"]');
    if (!el) return;
    const snap = _snapshot();
    const parts = [];
    if (snap.running > 0) parts.push(`\u2191 ${snap.running}`);
    if (snap.failed > 0) parts.push(`\u26a0 ${snap.failed}`);
    if (snap.cancelled > 0) parts.push(`\u23f9 ${snap.cancelled}`);
    if (snap.done > 0) parts.push(`\u2713 ${snap.done}`);
    el.textContent = parts.join(' · ');
}

// ── Events ──────────────────────────────────────────────────────────────────

function _snapshot() {
    const detail = { running: 0, done: 0, failed: 0, cancelled: 0, total: 0, percent: 0, byApp: {} };
    let sum = 0;
    let counted = 0;
    for (const task of _tasks.values()) {
        detail.total += 1;
        detail.byApp[task.appId] = (detail.byApp[task.appId] || 0) + 1;
        if (task.status === 'running') {
            detail.running += 1;
            if (task.percent != null) { sum += task.percent; counted += 1; }
        } else if (task.status === 'failed') detail.failed += 1;
        else if (task.status === 'cancelled') detail.cancelled += 1;
        else detail.done += 1;
    }
    detail.percent = counted > 0
        ? Math.round(sum / counted)
        : (detail.running > 0 ? 0 : 100);
    return detail;
}

function _taskSnapshot(task) {
    return {
        id: task.id, appId: task.appId, title: task.title, status: task.status,
        percent: task.percent, detail: task.detail, index: task.index, total: task.total,
    };
}

function _emit(immediate = false) {
    const fire = () => {
        _lastEventAt = Date.now();
        _eventTimer = null;
        _updateSummary();
        try {
            window.dispatchEvent(new CustomEvent('ethos:tasks-changed', { detail: _snapshot() }));
        } catch { /* non-fatal */ }
    };
    if (immediate) {
        if (_eventTimer) { clearTimeout(_eventTimer); _eventTimer = null; }
        fire();
        return;
    }
    if (_eventTimer) return;
    const wait = EVENT_THROTTLE_MS - (Date.now() - _lastEventAt);
    if (wait <= 0) fire();
    else _eventTimer = setTimeout(fire, wait);
}
