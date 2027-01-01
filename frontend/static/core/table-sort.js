// EthOS NAS — shared sortable table headers (#481)
// One pattern for clickable column sorting across core apps: the markup
// (data-sort key + aria-sort + arrow), the click-toggle logic and a generic
// client-side comparator. Processes had this inline; every app should share it.
import { escapeAttr, escapeHtml } from './utils.js';

/**
 * Sortable `<th>` markup with a `data-sort` key, the current `aria-sort`
 * state and an arrow indicator for the active column.
 * @param {string} key column key (what `data-sort` carries)
 * @param {string} label visible header text
 * @param {string|null} activeKey currently sorted column (or null)
 * @param {boolean} asc current sort direction
 * @returns {string} `<th>` HTML
 */
export function sortableTh(key, label, activeKey, asc) {
    const active = activeKey === key;
    const ariaSort = active ? (asc ? 'ascending' : 'descending') : 'none';
    const arrow = active ? (asc ? ' ↑' : ' ↓') : '';
    return `<th data-sort="${escapeAttr(key)}" aria-sort="${ariaSort}"><button type="button" class="ui-sort-btn">${escapeHtml(label)}${arrow}</button></th>`;
}

/**
 * Header-click toggle: re-clicking the active column flips direction, a new
 * column starts in its per-column default direction (ascending unless the
 * `defaults` map says otherwise).
 * @param {string|null} currentKey
 * @param {boolean} currentAsc
 * @param {string} clickedKey
 * @param {Object<string, boolean>} [defaults] per-column initial direction
 * @returns {{key: string, asc: boolean}}
 */
export function nextSort(currentKey, currentAsc, clickedKey, defaults = {}) {
    if (currentKey === clickedKey) return { key: clickedKey, asc: !currentAsc };
    const asc = Object.hasOwn(defaults, clickedKey) ? Boolean(defaults[clickedKey]) : true;
    return { key: clickedKey, asc };
}

/**
 * Generic client-side sort: numeric values compare numerically, anything else
 * compares as locale-aware strings. Never mutates the input array.
 * @param {Array} items
 * @param {string} key column key passed to `get`
 * @param {boolean} asc
 * @param {(item: Object, key: string) => unknown} get value extractor
 * @returns {Array} sorted copy
 */
export function sortItems(items, key, asc, get) {
    const dir = asc ? 1 : -1;
    return [...items].sort((a, b) => {
        const va = get(a, key);
        const vb = get(b, key);
        if (typeof va === 'number' && typeof vb === 'number') return dir * (va - vb);
        return dir * String(va ?? '').localeCompare(String(vb ?? ''));
    });
}