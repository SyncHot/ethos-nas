// EthOS Music — playback phase timing (#304). Measurement only: this module
// never changes playback behaviour, never throws and adds no dependencies.
// It timestamps one track from `_playCurrent()` start to the first `playing`
// event and logs the phases once (console + core logger → Logs app).
// How to read the output: docs/music-pwa.md → „Playback phase timing”.

import { logInfo } from '../core/logger.js';

const now = () => (typeof performance !== 'undefined' && performance.now ? performance.now() : Date.now());
const ms = (from, t0) => (from == null ? null : Math.round(from - t0));

/**
 * Start measuring one playback attempt. Returns a handle with `markResolved()`
 * (call right after `audio.src` is assigned / the stream URL is resolved) or
 * `null` when measurement is not possible. The handle finishes itself on the
 * `playing` or `error` event and removes all listeners.
 */
export function beginPlaybackPerf(track, audio) {
    if (!track || !audio) return null;
    const t0 = now();
    let resolvedAt = null;
    let firstByteAt = null;   // first `progress` event ≈ first bytes received
    let canplayAt = null;
    let playedAt = null;
    let done = false;

    const label = [track.title || '?', track.artist].filter(Boolean).join(' — ');

    function finish() {
        if (done) return;
        done = true;
        audio.removeEventListener('progress', onProgress);
        audio.removeEventListener('canplay', onCanplay);
        audio.removeEventListener('playing', onPlaying);
        audio.removeEventListener('error', onError);
        const values = {
            resolveMs: ms(resolvedAt, t0),
            firstByteMs: ms(firstByteAt, t0),
            canplayMs: ms(canplayAt, t0),
            playMs: ms(playedAt, t0),
        };
        try {
            console.info('[music-perf]', label, values);
        } catch { /* never break the page */ }
        const fmt = (v) => (v == null ? '–' : `${v}ms`);
        logInfo(
            'Music playback phases',
            `resolve=${fmt(values.resolveMs)} firstByte=${fmt(values.firstByteMs)} `
            + `canplay=${fmt(values.canplayMs)} play=${fmt(values.playMs)} · ${label}`,
        );
    }

    const onProgress = () => { if (firstByteAt == null) firstByteAt = now(); };
    const onCanplay = () => { if (canplayAt == null) canplayAt = now(); };
    const onPlaying = () => { if (playedAt == null) playedAt = now(); finish(); };
    const onError = () => finish();

    audio.addEventListener('progress', onProgress);
    audio.addEventListener('canplay', onCanplay);
    audio.addEventListener('playing', onPlaying);
    audio.addEventListener('error', onError);

    return {
        markResolved() { if (resolvedAt == null) resolvedAt = now(); },
        finish,
    };
}
