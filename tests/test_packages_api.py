#!/usr/bin/env python3
"""Packages API integration (no Docker required).

Boots an isolated EthOS instance and a local HTTP package repository, adds an
unverified source, installs a files-only package through the job API, verifies
the installed record, then uninstalls it.

Run: .venv/bin/python tests/test_packages_api.py
"""

import functools
import hashlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-packages-api-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "pkg-api-test-secret"
os.environ["ETHOS_PACKAGES_ALLOW_INSECURE"] = "1"
os.environ["ETHOS_PACKAGES_ALLOW_PRIVATE"] = "1"
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_repo(port: int, lan_port: int) -> Path:
    repo = TMP / "repo"
    pkg = repo / "demo-pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "hello.txt").write_text("hello package\n", encoding="utf-8")
    manifest = {
        "schema": 2,
        "id": "demo-pkg",
        "name": "Demo Package",
        "version": "1.0.0",
        "description": "Files-only test package",
        "icon": "📦",
        "category": "tools",
        "author": "Test",
        # Remote icons are proxied through the core (strict CSP blocks direct
        # raw.githubusercontent loads); only allow-listed hosts survive.
        "icon_url": "https://raw.githubusercontent.com/Test/repo/main/demo.svg",
        # A window UI needs no native module and no signed source; it is enough
        # to give the package a desktop icon contract to test.
        "ui": {"mode": "window", "port": 18099, "path": "/"},
        "files": [
            {
                "url": f"http://127.0.0.1:{port}/demo-pkg/hello.txt",
                "sha256": sha(pkg / "hello.txt"),
                "path": "hello.txt",
                "mode": 420,
            }
        ],
    }
    manifest_path = pkg / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    index = {
        "schema": 2,
        "name": "Test Repo",
        "packages": [
            {
                "id": "demo-pkg",
                "name": "Demo Package",
                "version": "1.0.0",
                "description": "Files-only test package",
                "icon": "📦",
                "category": "tools",
                "author": "Test",
                "manifest_url": f"http://127.0.0.1:{port}/demo-pkg/manifest.json",
                "manifest_sha256": sha(manifest_path),
                "channel": "stable",
            }
        ],
    }
    # Third package (#359): a window UI exposed on the LAN with no login of
    # its own — installing it must carry an explicit ack or be refused.
    lan = repo / "lan-pkg"
    lan.mkdir(parents=True, exist_ok=True)
    (lan / "hello.txt").write_text("hello lan package\n", encoding="utf-8")
    lan_manifest = {
        "schema": 2,
        "id": "lan-pkg",
        "name": "LAN Package",
        "version": "1.0.0",
        "description": "Files-only package with an unauthenticated LAN panel",
        "icon": "🌐",
        "category": "tools",
        "author": "Test",
        "ui": {"mode": "window", "port": lan_port, "path": "/", "expose": "lan", "auth": "none"},
        "files": [
            {
                "url": f"http://127.0.0.1:{port}/lan-pkg/hello.txt",
                "sha256": sha(lan / "hello.txt"),
                "path": "hello.txt",
                "mode": 420,
            }
        ],
    }
    lan_manifest_path = lan / "manifest.json"
    lan_manifest_path.write_text(json.dumps(lan_manifest), encoding="utf-8")
    index["packages"].append(
        {
            "id": "lan-pkg",
            "name": "LAN Package",
            "version": "1.0.0",
            "description": "Files-only package with an unauthenticated LAN panel",
            "icon": "🌐",
            "category": "tools",
            "author": "Test",
            "manifest_url": f"http://127.0.0.1:{port}/lan-pkg/manifest.json",
            "manifest_sha256": sha(lan_manifest_path),
            "channel": "stable",
        }
    )
    (repo / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return repo


def start_http(repo: Path, port: int) -> http.server.ThreadingHTTPServer:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(repo))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_app(port: int, env_extra: dict) -> subprocess.Popen:
    env = {**os.environ, "ETHOS_PORT": str(port), **env_extra}
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_up(proc, port: int, deadline: float = 60) -> bool:
    end = time.time() + deadline
    while time.time() < end:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/status", timeout=2)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    app_port, repo_port = free_port(), free_port()
    repo = TMP / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    httpd = start_http(repo, repo_port)
    make_repo(repo_port, free_port())
    proc = start_app(
        app_port,
        {
            "ETHOS_DATA_DIR": str(TMP / "data"),
            "ETHOS_JWT_SECRET": "pkg-api-test-secret",
            "ETHOS_PACKAGES_ALLOW_INSECURE": "1",
            "ETHOS_PACKAGES_ALLOW_PRIVATE": "1",
        },
    )
    base = f"http://127.0.0.1:{app_port}"
    token = _create_token("pkg-test", "pkg-test", "admin")

    def request(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            base + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    try:
        check("instance up", wait_up(proc, app_port))
        if proc.poll() is not None:
            if proc.stderr is not None:
                print(proc.stderr.read()[-2000:], file=sys.stderr)
            return 1

        status, body = request("GET", "/api/packages")
        check("list installed", status == 200 and body.get("items") == [], f"{status} {body}")

        status, body = request(
            "POST",
            "/api/packages/registry/sources",
            {
                "url": f"http://127.0.0.1:{repo_port}/index.json",
                "name": "Test repo",
                "trust": "unverified",
            },
        )
        check("add source", status == 200, f"{status} {body}")

        status, body = request("GET", "/api/packages/registry/browse")
        ids = [p.get("id") for p in body.get("packages", [])]
        check("browse catalog", status == 200 and "demo-pkg" in ids, f"{status} {body.get('errors')}")

        status, body = request("POST", "/api/packages/install", {"package_id": "demo-pkg"})
        check("install job created", status == 200 and body.get("job_id"), f"{status} {body}")
        job_id = body.get("job_id")
        job = {}
        for _ in range(80):
            status, job = request("GET", f"/api/packages/jobs/{job_id}")
            if job.get("status") in ("success", "failed", "cancelled"):
                break
            time.sleep(0.25)
        check("install job succeeded", job.get("status") == "success", str(job.get("error") or job))
        check("install job reports progress", job.get("progress") == 100 and job.get("step_total", 0) > 0, str(job))

        status, body = request("GET", "/api/packages")
        installed = {p.get("id"): p for p in body.get("items", [])}
        check("package recorded", "demo-pkg" in installed)
        check("declared file deployed", (TMP / "data/packages/apps/demo-pkg/hello.txt").is_file())

        # #406: an available update must carry the new version's changelog so
        # the Package Updates view can explain what changes. Republish demo-pkg
        # as 2.0.0 with a changelog, then read /api/packages/updates.
        demo_manifest_path = repo / "demo-pkg" / "manifest.json"
        demo_manifest = json.loads(demo_manifest_path.read_text(encoding="utf-8"))
        demo_manifest["version"] = "2.0.0"
        demo_manifest["changelog"] = "2.0.0: fixed the hello file\nsecond line of the note"
        demo_manifest_path.write_text(json.dumps(demo_manifest), encoding="utf-8")
        index_path = repo / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        entry = next(p for p in index["packages"] if p["id"] == "demo-pkg")
        entry["version"] = "2.0.0"
        entry["changelog"] = demo_manifest["changelog"]
        entry["manifest_sha256"] = sha(demo_manifest_path)
        index_path.write_text(json.dumps(index), encoding="utf-8")
        status, body = request("POST", "/api/packages/registry/refresh")
        check("registry refresh after republish", status == 200, f"{status} {body}")
        status, body = request("GET", "/api/packages/updates")
        demo_update = next((p for p in body.get("updates", []) if p.get("id") == "demo-pkg"), None)
        check(
            "updates expose the new version's changelog (#406)",
            status == 200
            and bool(demo_update)
            and demo_update.get("update_available") is True
            and demo_update.get("installed_version") == "1.0.0"
            and demo_update.get("changelog") == demo_manifest["changelog"],
            f"{status} {body}",
        )

        # Package state kept across a reinstall (what a service writes to
        # ETHOS_PACKAGE_DATA_DIR). The preview must report it, uninstall must only
        # delete it on request, and a leftover directory must be purgeable.
        state_dir = TMP / "data/packages/data/demo-pkg"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "state.json").write_text('{"kept": true}', encoding="utf-8")

        status, body = request("GET", "/api/packages/desktop-icons")
        icon_entry = next((p for p in body if p.get("id") == "demo-pkg"), {})
        check(
            "desktop icons expose proxied icon_url",
            icon_entry.get("icon_url", "").startswith("/api/packages/icon?url=https"),
            str(body),
        )

        status, body = request("GET", "/api/packages/demo-pkg/status")
        check(
            "files-only status is ready",
            status == 200 and body.get("status") == "ready" and body.get("runtime") == "files",
            f"{status} {body}",
        )

        status, body = request("GET", "/api/packages/demo-pkg/uninstall-preview")
        check("uninstall preview answers", status == 200 and body.get("id") == "demo-pkg", f"{status} {body}")
        check(
            "files-only preview has no compose artefacts",
            body.get("has_compose") is False and body.get("volumes") == [] and body.get("images") == [],
            str(body),
        )
        app_data = body.get("data") or {}
        check(
            "preview reports app data size",
            app_data.get("size_bytes", 0) > 0 and str(app_data.get("path", "")).endswith("demo-pkg"),
            str(app_data),
        )

        status, body = request("POST", "/api/packages/nope/repair-ports")
        check("repair-ports on an unknown package → 404", status == 404, f"{status} {body}")
        status, body = request("POST", "/api/packages/demo-pkg/repair-ports")
        check("repair-ports on a files-only package → 400", status == 400, f"{status} {body}")

        status, body = request("DELETE", "/api/packages/orphans/demo-pkg")
        check("installed package data is not an orphan", status == 409, f"{status} {body}")

        status, body = request("DELETE", "/api/packages/demo-pkg?remove_volumes=1&remove_images=1&remove_data=1")
        check("uninstall job created", status == 200 and body.get("job_id"), f"{status} {body}")
        uninstall_id = body.get("job_id")
        for _ in range(80):
            status, job = request("GET", f"/api/packages/jobs/{uninstall_id}")
            if job.get("status") in ("success", "failed"):
                break
            time.sleep(0.25)
        check("uninstall succeeded", job.get("status") == "success", str(job.get("error") or job))
        check("uninstall job reports progress", job.get("progress") == 100, str(job))
        check("app data purged on request", not state_dir.exists())
        status, body = request("GET", "/api/packages")
        check("package removed", body.get("items") == [], str(body))

        # #359: a manifest exposing its window UI on the LAN with no login of
        # its own is refused without an explicit ack; with it the job runs.
        status, body = request("POST", "/api/packages/install", {"package_id": "lan-pkg"})
        check(
            "lan+none install without ack is refused (400)",
            status == 400 and "ack_open_port" in str(body.get("detail", "")),
            f"{status} {body}",
        )
        status, body = request("POST", "/api/packages/install", {"package_id": "lan-pkg", "ack_open_port": True})
        check("lan+none install with ack creates a job", status == 200 and body.get("job_id"), f"{status} {body}")
        lan_job = body.get("job_id")
        job = {}
        for _ in range(80):
            status, job = request("GET", f"/api/packages/jobs/{lan_job}")
            if job.get("status") in ("success", "failed", "cancelled"):
                break
            time.sleep(0.25)
        check("ack'd lan install succeeds", job.get("status") == "success", str(job.get("error") or job))

        # #406 graceful degradation: an update whose index entry has no
        # changelog field must still answer — the view then simply shows no
        # "what's changing" section for it.
        lan_manifest_path = repo / "lan-pkg" / "manifest.json"
        lan_manifest = json.loads(lan_manifest_path.read_text(encoding="utf-8"))
        lan_manifest["version"] = "2.0.0"
        lan_manifest_path.write_text(json.dumps(lan_manifest), encoding="utf-8")
        index = json.loads((repo / "index.json").read_text(encoding="utf-8"))
        entry = next(p for p in index["packages"] if p["id"] == "lan-pkg")
        entry["version"] = "2.0.0"
        entry.pop("changelog", None)
        entry["manifest_sha256"] = sha(lan_manifest_path)
        (repo / "index.json").write_text(json.dumps(index), encoding="utf-8")
        status, body = request("POST", "/api/packages/registry/refresh")
        check("registry refresh after lan republish", status == 200, f"{status} {body}")
        status, body = request("GET", "/api/packages/updates")
        lan_update = next((p for p in body.get("updates", []) if p.get("id") == "lan-pkg"), None)
        check(
            "update without a changelog field stays intact (#406)",
            status == 200
            and bool(lan_update)
            and lan_update.get("update_available") is True
            and "changelog" not in lan_update,
            f"{status} {body}",
        )

        status, body = request("DELETE", "/api/packages/lan-pkg?remove_data=1")
        lan_uninstall = body.get("job_id")
        for _ in range(80):
            status, job = request("GET", f"/api/packages/jobs/{lan_uninstall}")
            if job.get("status") in ("success", "failed"):
                break
            time.sleep(0.25)
        check("lan package uninstalled again", job.get("status") == "success", str(job.get("error") or job))
        status, body = request("GET", "/api/packages")
        check("installed list empty after lan cleanup", body.get("items") == [], str(body))

        orphan = TMP / "data/packages/data/gone-pkg"
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "old.log").write_text("x" * 64, encoding="utf-8")
        status, body = request("GET", "/api/packages/orphans")
        orphan_ids = [item.get("id") for item in body.get("orphans", [])]
        check("orphan data listed", status == 200 and "gone-pkg" in orphan_ids, f"{status} {body}")
        status, body = request("DELETE", "/api/packages/orphans/gone-pkg")
        check("orphan data deleted", status == 200 and not orphan.exists(), f"{status} {body}")
        status, body = request("GET", "/api/packages/orphans")
        check("orphan list is empty afterwards", body.get("orphans") == [], str(body))

        # #358: a container-created uid-owned 0700 subdir cannot be unlinked by
        # the service user — the purge must delete what it can and report the
        # rest as a partial success instead of a bare 500. Simulated with a
        # mode-0500 dir (non-root only: root ignores permission bits).
        locked = TMP / "data/packages/data/locked-pkg"
        inner = locked / "inner"
        inner.mkdir(parents=True)
        (inner / "db.sqlite").write_text("x", encoding="utf-8")
        (locked / "keep.log").write_text("y", encoding="utf-8")
        if os.geteuid() != 0:
            inner.chmod(0o500)  # r-x: its contents cannot be unlinked
            status, body = request("DELETE", "/api/packages/orphans/locked-pkg")
            check(
                "partial orphan delete is not a 500", status == 200 and body.get("partial") is True, f"{status} {body}"
            )
            kept_paths = [item.get("path") for item in body.get("leftovers", [])]
            check("leftover reports the undeletable dir", any(str(inner) in (p or "") for p in kept_paths), str(body))
            check("deletable sibling removed", not (locked / "keep.log").exists(), str(kept_paths))
            inner.chmod(0o700)  # let the temp-dir cleanup delete it
        else:
            print("  [SKIP] locked-dir simulation needs a non-root user (root ignores mode bits)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
