import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';
import { apiFetch, apiRequest } from '../core/api.js';
import { notify } from '../core/notification-center.js';

const state = {
    subscribed: [],
    episodes: {},
    loading: false,
};

async function loadState() {
    state.loading = true;
    try {
        const res = await apiFetch('/api/music/state');
        state.subscribed = res.podcasts?.subscribed || [];
    } catch (e) {
        notify({ kind: 'error', title: 'Podcasts', message: 'Failed to load subscriptions' });
        logError('podcast loadState failed', e);
    }
    state.loading = false;
}

async function refreshPodcast(pod) {
    try {
        const feed = await apiFetch(`/api/podcast-feed?url=${encodeURIComponent(pod.rss_url)}&limit=25`);
        const episodes = (feed.episodes || []).map(ep => ({
            id: ep.id,
            title: ep.title,
            artist: ep.artist,
            thumb: ep.thumb,
            dur: ep.dur,
            file_url: ep.file_url,
            date: ep.date,
        }));
        await apiRequest(`/api/music/podcasts/${pod.id}/episodes`, { method: 'POST', body: episodes });
        state.episodes[pod.id] = episodes;
        render();
    } catch (e) {
        notify({ kind: 'error', title: 'Podcasts', message: `Failed to refresh ${pod.title}` });
        logError(`podcast refresh failed for ${pod.title}`, e);
    }
}

function render() {
    const root = document.getElementById('app-root');
    if (!root) return;
    const subs = state.subscribed;
    const rows = subs.map(pod => {
        const eps = state.episodes[pod.id] || [];
        return `<div class="ui-card">
            <img src="${pod.cover || ''}" alt="" style="width:64px;height:64px;object-fit:cover;border-radius:8px"/>
            <div>
                <h3>${pod.title}</h3>
                <p class="ui-muted">${eps.length} episodes</p>
                <button data-act="refresh" data-id="${pod.id}">Refresh</button>
                <button data-act="unsub" data-id="${pod.id}">Unsubscribe</button>
            </div>
        </div>`;
    }).join('');
    root.innerHTML = `
        <div class="ui-shell">
            <h1 class="ui-h1">Podcasts</h1>
            <div class="ui-toolbar">
                <button data-act="import-opml">Import OPML</button>
                <button data-act="export-opml">Export OPML</button>
                <button data-act="add-feed">Add RSS feed</button>
            </div>
            <div id="podcast-list">${rows || '<p class="ui-muted">No subscriptions</p>'}</div>
        </div>
    `;
    root.querySelectorAll('[data-act="refresh"]').forEach(btn => {
        btn.onclick = async () => {
            const pod = subs.find(s => s.id === btn.dataset.id);
            if (pod) await refreshPodcast(pod);
        };
    });
    root.querySelectorAll('[data-act="unsub"]').forEach(btn => {
        btn.onclick = async () => {
            await apiFetch(`/api/music/podcasts/${btn.dataset.id}`, { method: 'DELETE' });
            await loadState();
        };
    });
    root.querySelector('[data-act="export-opml"]').onclick = exportOpml;
    root.querySelector('[data-act="import-opml"]').onclick = () => importOpmlPrompt();
    root.querySelector('[data-act="add-feed"]').onclick = () => addFeedPrompt();
}

function exportOpml() {
    const header = `<?xml version="1.0" encoding="UTF-8"?>\n<opml version="1.0"><head><title>EthOS NAS Podcasts</title></head><body>`;
    const body = state.subscribed.map(p => `<outline text="${escapeXml(p.title)}" type="rss" xmlUrl="${escapeXml(p.rss_url)}"/>`).join('');
    const xml = header + body + `</body></opml>`;
    downloadFile('podcasts.opml', xml, 'application/xml');
    notify({ kind: 'info', title: 'Podcasts', message: 'OPML exported' });
}

function importOpmlPrompt() {
    const url = prompt('Paste OPML URL or local file data URL?');
    if (!url) return;
    // Simple: ask user to paste XML content
    const content = prompt('Paste OPML XML content');
    if (!content) return;
    parseOpml(content);
}

function parseOpml(xmlText) {
    try {
        const parser = new DOMParser();
        const doc = parser.parseFromString(xmlText, 'application/xml');
        const outlines = doc.querySelectorAll('outline[type="rss"], outline[xmlUrl]');
        let added = 0;
        outlines.forEach(o => {
            const url = o.getAttribute('xmlUrl') || o.getAttribute('url');
            if (!url) return;
            const title = o.getAttribute('text') || 'Podcast';
            subscribePodcast({ title, rss_url: url });
            added++;
        });
        notify({ kind: 'info', title: 'Podcasts', message: `Imported ${added} feeds` });
    } catch (e) {
        notify({ kind: 'error', title: 'Podcasts', message: 'Invalid OPML' });
        logError('podcast OPML import failed', e);
    }
}

async function subscribePodcast({ title, rss_url }) {
    try {
        await apiRequest('/api/music/podcasts/subscribe', { method: 'POST', body: { podcast: { title, rss_url } } });
        await loadState();
    } catch (e) {
        notify({ kind: 'error', title: 'Podcasts', message: 'Subscribe failed' });
        logError('podcast subscribe failed', e);
    }
}

function addFeedPrompt() {
    const url = prompt('RSS feed URL');
    if (!url) return;
    subscribePodcast({ title: 'Podcast', rss_url: url });
}

function escapeXml(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function downloadFile(name, content, type) {
    const blob = new Blob([content], { type });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    a.click();
}

export async function openPodcastApp() {
    await loadState();
    mountShell({
        id: 'podcast',
        title: 'Podcasts',
        render: () => {
            render();
            return document.getElementById('app-root').innerHTML;
        },
    });
}