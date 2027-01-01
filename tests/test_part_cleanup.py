#!/usr/bin/env python3
"""#17 — interrupted uploads must not leave orphan ``*.part`` files.

Two guarantees are covered here:

1. **Retention sweeper reaps stale orphans.** Cancelled uploads and killed
   copies can leave ``<dst>.part`` next to the destination. The retention
   sweep now walks ``settings.PART_SWEEP_ROOTS`` and removes regular files
   ending in ``.part`` older than ``settings.PART_FILE_MAX_AGE_HOURS`` —
   symlinks are never followed, directories named ``*.part`` are kept, and
   unrelated files are never touched.

2. **The upload handler cleans up after itself on cancellation.** The upload
   endpoint streams into ``<dst>.part`` and then ``os.replace()``s it. When
   the handler task is cancelled mid-stream (client vanished, server
   shutting down), ``asyncio.CancelledError`` — a ``BaseException`` — used to
   sail past ``except OSError`` and the partial file accumulated forever.
   The handler now removes the ``.part`` file and re-raises.

The cancellation half is exercised deterministically: the upload module's
(``backend/routers/files_upload.py``, split from files.py in #198)
module-level ``_append_bytes`` is patched with a slow version so the write loop stays
observable, a raw ASGI call drives the endpoint, and the request task is
cancelled exactly while a chunk append is in flight. No sockets, no races.

Run: .venv/bin/python tests/test_part_cleanup.py
"""

import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-part-cleanup-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "part-cleanup-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.config import settings  # noqa: E402
from backend.services import retention_service as rs  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        _results.append((name, False, detail))
    else:
        _results.append((name, True, ""))


def _age(path: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


# ── Part 1: retention sweeper reaps stale *.part orphans ─────────────────────


def part_sweep_unit() -> None:
    print("Retention sweeper — stale *.part orphans (#17)")
    tmp = Path(tempfile.mkdtemp(prefix="ethos-part-unit-"))
    original = {
        "DATA_DIR": settings.DATA_DIR,
        "PART_SWEEP_ROOTS": settings.PART_SWEEP_ROOTS,
        "PART_FILE_MAX_AGE_HOURS": settings.PART_FILE_MAX_AGE_HOURS,
    }
    try:
        root = tmp / "roots"
        outside = tmp / "outside"
        (root / "deep" / "nested").mkdir(parents=True)
        outside.mkdir()
        settings.DATA_DIR = tmp / "data"
        os.makedirs(settings.DATA_DIR, exist_ok=True)
        settings.PART_SWEEP_ROOTS = str(root)
        settings.PART_FILE_MAX_AGE_HOURS = 24
        old = 25 * 3600
        fresh = 3600

        (root / "old.part").write_bytes(b"x" * 10)
        _age(root / "old.part", old)
        (root / "fresh.part").write_bytes(b"x" * 10)
        _age(root / "fresh.part", fresh)
        (root / "notes.txt").write_text("keep me")
        _age(root / "notes.txt", old)
        (root / "dir.part").mkdir()  # a DIRECTORY named *.part must survive
        _age(root / "dir.part", old)
        (root / "deep" / "nested" / "inner.part").write_bytes(b"x" * 10)
        _age(root / "deep" / "nested" / "inner.part", old)
        # Symlink ghost: the link itself must be kept, its target untouched.
        (outside / "target.dat").write_bytes(b"secret")
        _age(outside / "target.dat", old)
        os.symlink(outside / "target.dat", root / "ghost.part")
        # Symlinked directory: os.walk must not follow it into `outside`.
        (outside / "linked.part").write_bytes(b"x" * 10)
        _age(outside / "linked.part", old)
        os.symlink(outside, root / "linked_dir")

        removed = rs._sweep_part_files()
        check("stale .part files reaped (old + nested)", removed == 2, f"removed={removed}")
        check("stale orphan gone", not (root / "old.part").exists())
        check("nested stale orphan gone", not (root / "deep" / "nested" / "inner.part").exists())
        check("fresh .part kept", (root / "fresh.part").exists())
        check("unrelated file never touched", (root / "notes.txt").exists())
        check("directory named *.part kept", (root / "dir.part").is_dir())
        check("symlink ghost kept", (root / "ghost.part").is_symlink())
        check("symlink target untouched", (outside / "target.dat").exists())
        check("symlinked dir not followed", (outside / "linked.part").exists())

        # sweep() integration: the reap is unconditional (not gated by `only`)
        # and never crashes the surrounding sweep.
        (root / "again.part").write_bytes(b"x" * 5)
        _age(root / "again.part", old)
        summary = rs.sweep()
        check("sweep() reaps orphans too", not (root / "again.part").exists(), str(summary))
        check("sweep() summary is a dict", isinstance(summary, dict))

        (root / "only.part").write_bytes(b"x" * 5)
        _age(root / "only.part", old)
        rs.sweep(only=["temp_chunks"])
        check("reap runs even with only=[...]", not (root / "only.part").exists())

        settings.PART_SWEEP_ROOTS = ""
        check("empty root list is tolerated", isinstance(rs.sweep(), dict))
        settings.PART_SWEEP_ROOTS = str(tmp / "does-not-exist")
        check("missing root is tolerated", isinstance(rs.sweep(), dict))
    finally:
        for key, value in original.items():
            setattr(settings, key, value)
        shutil.rmtree(tmp, ignore_errors=True)


# ── Part 2: the upload handler removes .part when its task is cancelled ──────


BOUNDARY = "ethosPartCleanupBoundary"


def _multipart_body(payload: bytes, filename: str) -> bytes:
    head = (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    return head + payload + f"\r\n--{BOUNDARY}--\r\n".encode()


async def part_upload_cancel_e2e() -> None:
    print("Upload handler — cancellation mid-stream leaves no orphan (#17)")
    from fastapi import FastAPI
    from backend.routers import files_upload as files_mod

    dest_dir = Path(tempfile.mkdtemp(prefix="ethos-part-dest-"))
    payload = b"p" * (3 * 1024 * 1024)  # three 1 MiB write-loop chunks
    body = _multipart_body(payload, "cancelled.bin")

    mini = FastAPI()

    @mini.middleware("http")
    async def fake_auth(request, call_next):
        # Mirrors what the JWT middleware in backend/main.py publishes.
        request.state.current_user = {
            "id": "1",
            "username": "partadmin",
            "role": "admin",
            "sub": "1",
        }
        return await call_next(request)

    # Same prefix main.py mounts the router under.
    mini.include_router(files_mod.router, prefix="/api/files")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/files/upload",
        "raw_path": b"/api/files/upload",
        "query_string": f"path={dest_dir}".encode(),
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode()),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 54321),
        "server": ("testserver", 80),
        "root_path": "",
    }

    chunks = [body[i : i + 65536] for i in range(0, len(body), 65536)]
    body_done = {"flag": False}

    async def receive():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
        if not body_done["flag"]:
            body_done["flag"] = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(3600)  # body complete; the handler owns the rest
        raise RuntimeError("receive called long after body completion")

    async def send(message):
        pass  # responses are irrelevant — we cancel before completion

    # Slow down the write loop so cancellation lands mid-append, deterministically.
    real_append = files_mod._append_bytes

    def slow_append(dst, data):
        time.sleep(0.15)
        return real_append(dst, data)

    files_mod._append_bytes = slow_append
    try:
        task = asyncio.create_task(mini(scope, receive, send))
        # Wait until the handler is inside the write loop (.part exists, growing).
        deadline = time.time() + 15
        while time.time() < deadline:
            parts = list(dest_dir.glob("*.part"))
            if parts and parts[0].stat().st_size > 0:
                break
            await asyncio.sleep(0.01)
        else:
            check(".part file appeared during upload", False, "timed out waiting")
            task.cancel()
            return

        check(".part file appeared during upload", True)
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=10)
            check("cancellation propagated out of the app", False, "task finished normally")
        except asyncio.CancelledError:
            check("cancellation propagated out of the app", True)
        except TimeoutError:
            check("cancellation propagated out of the app", False, "app hung after cancel")
            return

        # The cleanup runs as an independent task (the handler cannot await
        # inside its cancelled scope), so yield to the loop and poll instead of
        # blocking it with time.sleep — a sync sleep here would freeze the very
        # task that removes the orphan.
        for _ in range(100):
            if not list(dest_dir.glob("*.part")):
                break
            await asyncio.sleep(0.05)
        # Clean up reservation file left by atomic unique dest reservation (#1172)
        with contextlib.suppress(OSError):
            (dest_dir / "cancelled.bin").unlink()
        check("no .part orphan left behind", not list(dest_dir.glob("*.part")), str(list(dest_dir.iterdir())))
        check("no partial destination file", not (dest_dir / "cancelled.bin").exists())

        # The app is still healthy: a normal upload completes afterwards.
        body2 = _multipart_body(b"small payload", "small.bin")
        scope2 = dict(
            scope,
            query_string=f"path={dest_dir}".encode(),
            headers=[(k, v) for k, v in scope["headers"] if not k.startswith(b"content-length")]
            + [(b"content-length", str(len(body2)).encode())],
        )
        chunks2 = [body2[i : i + 65536] for i in range(0, len(body2), 65536)]
        body2_done = {"flag": False}

        async def receive2():
            if chunks2:
                return {"type": "http.request", "body": chunks2.pop(0), "more_body": True}
            if not body2_done["flag"]:
                body2_done["flag"] = True
                return {"type": "http.request", "body": b"", "more_body": False}
            raise RuntimeError("receive2 called after body completion")

        responses = []

        async def send2(message):
            responses.append(message)

        await asyncio.wait_for(mini(scope2, receive2, send2), timeout=15)
        status = next((m["status"] for m in responses if m["type"] == "http.response.start"), None)
        check("subsequent upload succeeds", status == 200, f"status={status}")
        check("subsequent upload landed", (dest_dir / "small.bin").exists())
        check("no orphans after healthy run", not list(dest_dir.glob("*.part")))
    finally:
        files_mod._append_bytes = real_append
        shutil.rmtree(dest_dir, ignore_errors=True)


def main() -> int:
    part_sweep_unit()
    asyncio.run(part_upload_cancel_e2e())
    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
