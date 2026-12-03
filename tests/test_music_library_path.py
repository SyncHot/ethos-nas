#!/usr/bin/env python3
"""The music library must never live inside the EthOS state directory.

Uninstalling a package with data removal wipes `<DATA_DIR>/packages/data/<id>`;
if the music `download_dir` pointed there, an update would delete the user's
whole library. The config endpoint refuses such a path and the library falls back
to the default when a legacy/hand-edited config still names one.

    .venv/bin/python tests/test_music_library_path.py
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

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-music-path-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "music-path-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1):
                return True
        except urllib.error.HTTPError:
            return True
        except Exception:  # noqa: BLE001 — still starting
            time.sleep(0.2)
    return False


def main() -> int:
    from backend.routers.auth import _create_token

    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env={**os.environ, "ETHOS_PORT": str(port)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    token = _create_token("music-path", "music-path", "admin")

    def api(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            base + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                **({"Content-Type": "application/json"} if body else {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}

    try:
        if not wait_for(base + "/api/system/status"):
            print("server did not start")
            return 1

        # 1. the default library is outside DATA_DIR
        status, cfg = api("GET", "/api/music/config")
        default_dir = str(cfg.get("download_dir") or "")
        check("the default music library is configured", status == 200 and bool(default_dir), f"{status} {cfg}")
        check("the default library is outside the state directory", not default_dir.startswith(str(DATA)), default_dir)

        # 2. a package-data path is refused with a readable reason
        poisoned = str(DATA / "packages" / "data" / "ethos-music")
        status, payload = api("POST", "/api/music/config", {"download_dir": poisoned})
        detail = str(payload.get("detail") or "")
        check(
            "a library inside the package data directory is refused",
            status == 422 and "katalogu danych" in detail,
            f"{status} {detail[:120]}",
        )

        # 3. the state directory itself is refused too
        status, payload = api("POST", "/api/music/config", {"download_dir": str(DATA)})
        check("the state directory itself is refused", status == 422, f"{status} {payload}")

        # 4. a normal folder is accepted and stored
        allowed = Path(tempfile.mkdtemp(prefix="ethos-music-lib-"))
        status, payload = api("POST", "/api/music/config", {"download_dir": str(allowed)})
        check(
            "a normal folder is accepted", status == 200 and str(allowed) in json.dumps(payload), f"{status} {payload}"
        )

        # 5. a hand-edited config still cannot hand back a DATA_DIR path
        poisoned_cfg = Path(DATA) / "users" / "music-path" / "music_config.json"
        poisoned_cfg.parent.mkdir(parents=True, exist_ok=True)
        poisoned_cfg.write_text(json.dumps({"download_dir": poisoned}))
        from backend.services import music_library

        resolved = music_library.music_dir()
        check(
            "a poisoned config falls back to the default library",
            not str(resolved).startswith(str(DATA)),
            str(resolved),
        )
        shutil.rmtree(allowed, ignore_errors=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)

    failed = [row for row in results if not row[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
