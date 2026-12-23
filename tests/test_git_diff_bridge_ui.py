#!/usr/bin/env python3
"""Git Diff bridge regression (#383, audit ethos-packages#17 F-02).

`window.openGitDiffFor(repo, path, side)` is called by the Code Editor package
UI, which cannot import the core module graph. On a fresh session the Git Diff
package window is not loaded yet (`window.__ethosGitDiffOpen` unset), so the
core fallback must launch the app through `window.openApp('git-diff')` — which
applies APP_ID_ALIASES (git-diff → pkg-ethos-git-diff) and the generic package
renderer. The old fallback called `_openAppWrapper('git-diff')`, a silent no-op
(RENDERERS has no 'git-diff' key since the app moved to Packages), so the first
"open diff" click did nothing.

This test seeds the real ethos-git-diff frontend into an isolated instance,
creates a dirty git repo, then drives a fresh page through the bridge:

  1. fresh page → openGitDiffFor(repo, path) → [data-testid=git-diff-app]
     window opens and loads the requested repo/file (the pending
     `window.__gitDiffRequest` hand-off is consumed on boot);
  2. second call with the window already loaded goes through
     `window.__ethosGitDiffOpen` without opening a duplicate window.

Requires Playwright and a sibling ethos-packages checkout; skips otherwise.

Run:  .venv/bin/python tests/test_git_diff_bridge_ui.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from ui_wait import wait_for_js

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT.parent / "ethos-packages" / "ethos-git-diff"
DATA = Path(tempfile.mkdtemp(prefix="ethos-gdiff-ui-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "gdiff-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402
from backend.services import packages_store  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_dirty_repo() -> str:
    """A git repo with one committed file plus a second modified file."""
    repo = DATA / "repo"
    repo.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
            },
        )

    (repo / "app.py").write_text("print('v1')\n")
    (repo / "other.py").write_text("x = 1\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "init")
    (repo / "app.py").write_text("print('v2')\n")  # dirty → diff-view has content
    return str(repo)


def main() -> int:
    if not (PACKAGE / "frontend" / "app.js").is_file():
        print(f"ethos-packages checkout not found at {PACKAGE} — skipping")
        shutil.rmtree(DATA, ignore_errors=True)
        return 0
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed — skipping")
        shutil.rmtree(DATA, ignore_errors=True)
        return 0

    repo = make_dirty_repo()

    # Seed the real package frontend + registry record (pattern:
    # test_sticky_notes_package_ui.py). The git-diff UI talks to the core
    # /api/editor/git/* endpoints, so no mock service is needed.
    installed = DATA / "packages" / "apps" / "ethos-git-diff"
    (installed / "frontend").mkdir(parents=True)
    shutil.copy2(PACKAGE / "frontend" / "app.js", installed / "frontend" / "app.js")
    if (PACKAGE / "icon.svg").is_file():
        shutil.copy2(PACKAGE / "icon.svg", installed / "icon.svg")
    packages_store.add_package(
        {
            "id": "ethos-git-diff",
            "name": "Git Diff",
            "version": "1.0.4",
            "icon": "⎇",
            "description": "Bridge UI test",
            "trust": "pinned",
            "user_access": True,
            "ui": {"mode": "native", "entry": "frontend/app.js"},
            "files": [
                {"path": "frontend/app.js", "url": "local", "sha256": "0" * 64, "mode": 420},
                {"path": "icon.svg", "url": "local", "sha256": "0" * 64, "mode": 420},
            ],
        }
    )

    app_port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(app_port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{app_port}"
    token = _create_token("gdiff-ui", "gdiff-ui", "admin")

    try:
        end = time.time() + 60
        while time.time() < end:
            try:
                urllib.request.urlopen(base + "/api/system/status", timeout=2)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    break
            except OSError:
                time.sleep(0.3)
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            print(err[-2000:], file=sys.stderr)
            check("isolated instance started", False)
            return 1

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            page.wait_for_load_state("networkidle")

            # Sanity: fresh session — the package bridge is NOT set up yet.
            check(
                "fresh session has no __ethosGitDiffOpen",
                page.evaluate("typeof window.__ethosGitDiffOpen === 'undefined'"),
            )

            # ── AC1: first-use hand-off opens the window and loads the file.
            page.evaluate(f"window.openGitDiffFor({json.dumps(repo)}, 'app.py', 'changes')")
            page.locator('[data-testid="git-diff-app"]').wait_for(state="visible", timeout=20000)
            check("bridge opened the Git Diff window on first use", True)
            wait_for_js(
                page,
                "document.querySelector('#gdRepo')?.value === " + json.dumps(repo),
                timeout=10000,
            )
            check("window loaded the requested repo", True)
            wait_for_js(
                page,
                "Array.from(document.querySelectorAll('[data-testid=\"gd-files\"] *'))"
                ".some(el => el.textContent.includes('app.py'))",
                timeout=10000,
            )
            check("window loaded the requested file (diff status)", True)

            # ── AC2: with the window mounted, __ethosGitDiffOpen path works
            # and does not open a duplicate window.
            check(
                "package set __ethosGitDiffOpen on boot",
                page.evaluate("typeof window.__ethosGitDiffOpen === 'function'"),
            )
            page.evaluate(f"window.openGitDiffFor({json.dumps(repo)}, 'other.py', 'changes')")
            page.wait_for_timeout(1500)
            check(
                "second call reuses the mounted window (no duplicate)",
                page.locator('[data-testid="git-diff-app"]').count() == 1,
                str(page.locator('[data-testid="git-diff-app"]').count()),
            )
            wait_for_js(
                page,
                "document.querySelector('[data-testid=\"gd-path-info\"]')?.textContent.includes('other.py')",
                timeout=10000,
            )
            check("second call switched the focused file", True)

            check("no page errors", not errors, "; ".join(errors[:2]))
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)

    failed = [item for item in results if not item[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
