// EthOS Music — durable audio files for the /music PWA.
//
// IndexedDB keeps only the manifest (rows) and thumbnails; the audio itself
// lives in the Origin Private File System so playback reads a real `File`
// instead of a Blob copy in memory. OPFS is not visible in a phone's file
// manager (Chrome for Android has no File System Access pickers), but with
// `navigator.storage.persist()` it survives eviction and "clear cache" — and it
// streams, which is what a music player needs.
//
// Keys are track keys (`i:<id>`, `u:<hash>`, `t:<hash>`), percent-encoded so
// they are safe and reversible as file names.
//
// Every function degrades to `null`/`false` when OPFS is unavailable; callers
// then keep using the IndexedDB `blobs` store.

const ROOT_DIR = 'ethos-music';

let _root = null;

/** True when this browser can keep audio in OPFS. */
export function available() {
    try {
        return typeof navigator !== 'undefined' && !!navigator.storage?.getDirectory;
    } catch {
        return false;
    }
}

function fileName(key) {
    return `${encodeURIComponent(String(key))}.audio`;
}

function keyFromName(name) {
    if (!name.endsWith('.audio')) return '';
    try { return decodeURIComponent(name.slice(0, -'.audio'.length)); } catch { return ''; }
}

async function root() {
    if (_root) return _root;
    if (!available()) return null;
    try {
        const storage = await navigator.storage.getDirectory();
        _root = await storage.getDirectoryHandle(ROOT_DIR, { create: true });
        return _root;
    } catch {
        _root = null;
        return null;
    }
}

/** Write `blob` as the audio for `key` (overwrites). Returns the size or null. */
export async function save(key, blob) {
    const dir = await root();
    if (!dir || !blob) return null;
    try {
        const handle = await dir.getFileHandle(fileName(key), { create: true });
        const writable = await handle.createWritable();
        try {
            await writable.write(blob);
        } finally {
            await writable.close();
        }
        return blob.size;
    } catch {
        return null;
    }
}

/** The stored `File` for `key`, or null. A `File` is usable as a Blob URL. */
export async function get(key) {
    const dir = await root();
    if (!dir) return null;
    try {
        const handle = await dir.getFileHandle(fileName(key));
        const file = await handle.getFile();
        return file.size > 0 ? file : null;
    } catch {
        return null;
    }
}

/** `{ size }` for `key`, or null when the file is missing. */
export async function stat(key) {
    const file = await get(key);
    return file ? { size: file.size } : null;
}

export async function del(key) {
    const dir = await root();
    if (!dir) return false;
    try {
        await dir.removeEntry(fileName(key));
        return true;
    } catch {
        return false;
    }
}

/** All track keys that currently have audio in OPFS. */
export async function list() {
    const dir = await root();
    if (!dir) return [];
    const keys = [];
    try {
        for await (const [name] of dir.entries()) {
            const key = keyFromName(name);
            if (key) keys.push(key);
        }
    } catch {
        return keys;
    }
    return keys;
}

/** Approximate bytes used by the audio directory (sums `size` of every file). */
export async function totalBytes() {
    const dir = await root();
    if (!dir) return 0;
    let bytes = 0;
    try {
        for await (const [, handle] of dir.entries()) {
            if (handle.kind !== 'file') continue;
            try {
                const file = await handle.getFile();
                bytes += file.size;
            } catch { /* unreadable entry — skip */ }
        }
    } catch {
        return bytes;
    }
    return bytes;
}
