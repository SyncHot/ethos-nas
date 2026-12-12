// EthOS Code Editor PWA — API surface (docs/editor-pwa.md).
//
// The editor backend already lives in core (backend/routers/editor.py), so this
// page talks to /api/editor/* and /api/files/* directly — no package proxy and
// no cross-repo runtime. This module re-exports the shared JWT helpers from
// core/api.js; the editor-specific endpoints get typed wrappers here as the
// workbench phases land (projects, tree, save, git).

export {
    getToken,
    setToken,
    notifySessionEnd,
    getCurrentClaims,
    getCurrentRole,
    isAdmin,
    apiFetch,
    apiJsonFetch,
    apiRequest,
    readErrorDetail,
    getJson,
    postJson,
    putJson,
    deleteJson,
    ApiError,
} from '../core/api.js';
