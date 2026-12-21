#!/usr/bin/env python3
"""Parity matrix drift guard (issue #150, F-13).

`docs/parity-matrix.md` is the single map of which feature lives on which
EthOS surface (Android APKs `ethos-moments` / `ethos-video`, the core PWAs
`/notes` / `/videos` / `/music`, and their web counterparts). AGENTS.md
requires feature parity between phone clients and the web — this script makes
the matrix enforceable so drift fails CI instead of rotting silently.

What it checks:

1. **Coverage** — every endpoint of a parity-relevant API domain must be
   registered in the matrix as an exact backtick path (`` `/api/music/state` ``).
   A new endpoint without a matrix row fails the build.
2. **Staleness** — a backtick `/api/...` path inside a parity domain that no
   longer exists in the running app fails the build (renamed/removed endpoint).
3. **Surfaces** — the matrix must document all four phone/PWA surfaces
   (`ethos-moments`, `ethos-video`, `/notes`, `/videos`, `/music`).

The inventory comes from `app.openapi()` (the real mounted route table), so it
cannot drift from `backend/main.py` mounting. Endpoints outside the parity
domains (admin/system/file-management routers) are intentionally not enforced —
the matrix documents them only where a phone client or PWA consumes them.

Usage::

    .venv/bin/python scripts/check_parity_matrix.py

Exit code 0 = no drift, 1 = unregistered/stale endpoints or missing surfaces.
"""

from __future__ import annotations

import os
import re
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MATRIX = ROOT / "docs" / "parity-matrix.md"

# API domains whose endpoints must all appear in the matrix. Keep in sync with
# the "Surfaces" table of docs/parity-matrix.md.
PARITY_DOMAINS: tuple[str, ...] = (
    "/api/app",  # Android APK version/download channel (/api/app/version)
    "/api/gallery",  # Photos web app — ethos-moments counterpart
    "/api/moments",  # Highlights (photos memories)
    "/api/music",  # /music PWA + desktop Music app
    "/api/sync",  # phone photo-sync protocol used by ethos-moments
    "/api/videos",  # /videos PWA + Video Station — ethos-video counterpart
)

# Surface tokens the matrix must mention (AC: moments/video/notes/music).
REQUIRED_SURFACES: tuple[str, ...] = (
    "ethos-moments",
    "ethos-video",
    "/notes",
    "/videos",
    "/music",
)

# Backtick-quoted API paths, e.g. `/api/music/state`.
_TOKEN_RE = re.compile(r"`(/api/[^`\s]+)`")


def _in_parity_domain(path: str) -> bool:
    return any(path == domain or path.startswith(domain + "/") for domain in PARITY_DOMAINS)


def build_inventory() -> set[str]:
    """Return the set of HTTP endpoint paths from the real FastAPI app."""
    # Isolated data dir: importing backend.main must not touch repo state.
    os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-parity-matrix-check")
    sys.path.insert(0, str(ROOT))
    warnings.filterwarnings("ignore")  # duplicate operation IDs are pre-existing
    from backend.main import app  # noqa: PLC0415 — needs ROOT on sys.path

    spec = app.openapi()
    return {path for path in spec["paths"] if _in_parity_domain(path)}


def registered_paths(matrix_text: str) -> set[str]:
    """All backtick-quoted /api paths registered in the matrix document.

    Query strings are stripped (`/api/app/version?app=music` →
    `/api/app/version`); bare domain roots (`` `/api/music` `` used as a family
    mention in prose) are ignored — only real endpoint paths are compared.
    """
    paths: set[str] = set()
    for token in _TOKEN_RE.findall(matrix_text):
        path = token.split("?", 1)[0].rstrip("/")
        if path in PARITY_DOMAINS:
            continue
        paths.add(path)
    return paths


def main() -> int:
    if not MATRIX.is_file():
        print(f"FAIL: {MATRIX.relative_to(ROOT)} is missing — create the parity matrix.")
        return 1

    text = MATRIX.read_text(encoding="utf-8")
    inventory = build_inventory()
    registered = {p for p in registered_paths(text) if _in_parity_domain(p)}

    failures: list[str] = []

    unregistered = sorted(inventory - registered)
    if unregistered:
        failures.append(
            "unregistered parity endpoints (add them to docs/parity-matrix.md):\n"
            + "\n".join(f"  - {p}" for p in unregistered)
        )

    stale = sorted(registered - inventory)
    if stale:
        failures.append(
            "stale matrix entries (endpoint no longer exists — remove or update):\n"
            + "\n".join(f"  - {p}" for p in stale)
        )

    missing_surfaces = [s for s in REQUIRED_SURFACES if s not in text]
    if missing_surfaces:
        failures.append(
            "matrix does not document required surface(s): " + ", ".join(missing_surfaces)
        )

    if failures:
        print("Parity matrix drift check: FAIL\n")
        for block in failures:
            print(block)
        return 1

    print(
        f"Parity matrix OK — {len(inventory)} parity endpoints registered, "
        f"no stale entries, surfaces documented."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
