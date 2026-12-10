# ARCHITECTURE_RECOMMENDATIONS — EthOS-NAS audit

Scope: is the current architecture appropriate for a long-lived NAS? Short answer:
yes, with small additions. This document deliberately proposes **no structural
refactors** — the existing TODO.md already tracks the module splits (P2-01…P2-06,
P3-04…P3-06, P3-10) and this audit found no evidence they are the wrong call.

---

## A1 — Core vs package separation: STRONG, keep as-is

Verified mechanisms:

- Packages install into `<DATA_DIR>/packages/apps/<name>` with **private venvs**;
  the core never imports them (guard: `scripts/check_core_deps.py`,
  `tests/test_core_deps_guard.py`).
- Package services run on loopback ports supervised by
  `services/package_runtime.py`; the UI reaches them through the core.
- Manifest schema validation (`package_schema.py`), Ed25519-signed repo index
  (`package_repo.py`, pubkey pinned in `config.py`), size caps
  (`PACKAGES_MAX_*`), min-free-space check, health monitoring
  (`package_health_service.py`), autostart with failure isolation.
- The ribbon/ctx contract keeps packages out of core notification/progress UI.

Gaps worth closing (small):

1. **Resource limits per package service**: `child_limits.py` exists for render
   children; supervised package services have no documented cgroup/memory cap in
   the unit. A runaway package can eat the box's RAM up to `MemoryHigh`. When
   TODO P5-01 (unit hardening) is done, add per-service `systemd-run --scope -p
   MemoryMax=…` or accept and document. *Recommendation: document first, cap
   later — measured need is unknown.*
2. **Failure isolation verified**: package autostart failures are logged and do
   not block boot (lifespan wraps each step). Good.

## A2 — DATA_DIR lives inside the code checkout — MEDIUM (ops risk)

Production currently runs from `/home/marcin/apps/compose/ethos-nas` with
`ETHOS_DATA_DIR=backend/data` (2.2 GB, incl. package venvs, git-ignored). Risks:

- `git clean`/reset/checkout mistakes can touch state that lives beside code;
- backups of the repo and backups of state get conflated;
- the world-readable legacy `backend/users.json` (S10) is a symptom of state
  drifting inside the tree.

**Recommendation**: point `ETHOS_DATA_DIR` at `/var/lib/ethos-nas/data` (the unit
already creates `StateDirectory=ethos-nas`) in production installs and keep the
in-repo default for dev only. This is a deployment change, not a code change —
schedule it with the next release; no schema work required (`users_store.py`
already resolves per call).

## A3 — Hand-rolled JWT — LOW-MEDIUM (maintainability)

`routers/auth.py:76-108` implements HS256 signing/verification directly. It is
currently correct (constant-time compare, no alg confusion, expiry checked), but
it is bespoke crypto-adjacent code that every future contributor must re-audit.
Options, in order of preference:

1. Keep it, and add the token-epoch claim (S8) + a dedicated
   `tests/test_jwt.py` covering tamper/expiry/alg probes — cheapest, no dep.
2. Swap to `PyJWT` (pure Python, tiny) behind the same two functions — removes
   the "we rolled our own JWT" review burden.

Do **not** add a session database; the epoch counter is enough for this scale.

## A4 — Oversized routers — tracked, no new action

downloads 2 873 / gallery 2 211 / music 2 215 / video_station 1 717 / editor
1 679 / files 1 415 lines. TODO P2-01…P2-06 already own these splits with file
maps. The audit found the layering inside them is consistent (router → service),
so the splits are mechanical, not architectural emergencies.

## A5 — Frontend architecture — sound, one growth risk

`core/` (33 modules) vs `apps/` (19) separation is clean; new-app rule
("never in app.js") is enforced by tests. Growth risks:

- `index.html` at 200 KB (P3-10 owns extraction; P1-F1 in the perf doc adds the
  CDN angle);
- `apps/editor.js` ~4.5k and `gallery.js` ~3.2k lines (P3-04/P3-05 own them);
- no component/module size budget — consider a CI check that fails when any
  single app module exceeds ~1 500 lines, so the splits don't silently regress.

## A6 — Configuration — centralized and clean; two nits

`backend/config.py` is the only env reader (convention holds — spot-checked
routers/services: no stray `os.getenv` outside config except test/bootstrap
code). Nits:

1. ~90 settings with no validation layer: a typo'd `ETHOS_*_INTERVAL=abc`
   crashes at import with a bare `ValueError`. A tiny post-init validator that
   logs-and-clamps ranges would turn misconfiguration into a warning. (LOW.)
2. Several booleans accept five spellings (`1/true/yes/on`) — fine, but the
   helper should be one function; it is currently inlined ~30 times. (INFO.)

## A7 — Recommended long-term shape (delta only)

```text
core (unchanged layering)
  + security_headers middleware            (S6)
  + login throttle + to_thread PAM         (S1/S2)
  + token epoch in JWT                     (S8)
  + upload free-space/size guard           (S7)
  + authz fixes: health, docker reads,
    file-event scoping                     (S3/S4/S5)
frontend
  - CDN scripts → static/vendor            (S6/P1-F1)
  - index.html extraction                  (existing P3-10)
deployment
  - ETHOS_DATA_DIR out of the repo         (A2)
  - systemd hardening w/ sudo-awareness    (existing P5-01)
```

Everything else in the current design — exact public paths, path_scope trio,
json_store, package boundary, signed updates, notification/progress contracts —
should be preserved unchanged.