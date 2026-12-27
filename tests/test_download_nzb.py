#!/usr/bin/env python3
"""Unit tests — .nzb parsing + queue integration (#506).

Covers the stdlib NZB parser (`backend/services/download_nzb.py`) and the
`POST /api/downloads/tasks/nzb` endpoint: valid uploads queue a kind="nzb"
task with file/segment metadata, broken files land in `errors[]` without
aborting the batch, and the pump refuses to feed a metadata-only task to the
HTTP engine (readable NNTP_NOT_IMPLEMENTED message instead).

In-process, isolated ETHOS_DATA_DIR, temp download folder. Run:
    .venv/bin/python tests/test_download_nzb.py
"""

import asyncio
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-dl-nzb-data-")
WORK = tempfile.mkdtemp(prefix="ethos-dl-nzb-files-")
os.environ["ETHOS_DATA_DIR"] = DATA
os.environ.setdefault("ETHOS_JWT_SECRET", "download-nzb-test")
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException, UploadFile  # noqa: E402

from backend.routers import downloads  # noqa: E402
from backend.services import download_nzb, notifications_service, path_scope  # noqa: E402

FAILURES = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok and detail else ""))
    if not ok:
        FAILURES.append(name)


NZB_NS = 'xmlns="http://www.newzbin.com/DTD/2003/nzb"'

VALID_NZB_STR = f"""\
<?xml version="1.0" encoding="UTF-8"?>
<nzb {NZB_NS}>
  <head><meta type="category">movies.x264</meta></head>
  <file subject="sample.movie.1080p.part01 [0/2]" groups="alt.binaries.movies">
    <segments>
      <segment bytes="1024" number="1">aaa@msg.id.1</segment>
      <segment bytes="2048" number="2">aaa@msg.id.2</segment>
    </segments>
  </file>
  <file subject="sample.movie.1080p.part02 [1/2]" groups="alt.binaries.movies">
    <segments>
      <segment bytes="512" number="1">bbb@msg.id.1</segment>
    </segments>
  </file>
</nzb>
"""

VALID_NZB = VALID_NZB_STR.encode()
VALID_NZB_NO_NS = VALID_NZB_STR.replace(f" {NZB_NS}", "").encode()

BROKEN_NZB = b"<nzb><file subject='x'><segments><segment bytes='not-a-number'/></segments></file></nzb>"


def upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(filename=name, file=io.BytesIO(data))


# ── Parser unit tests ────────────────────────────────────────────────────────


def test_parser() -> None:
    print("[parser]")
    info = download_nzb.parse_nzb(VALID_NZB)
    check("namespaced nzb parses", info["file_count"] == 2 and info["segment_count"] == 3, str(info)[:120])
    check("total bytes summed", info["total_bytes"] == 1024 + 2048 + 512, str(info["total_bytes"]))
    first = info["files"][0]
    check("file name comes from subject", first["name"] == "sample.movie.1080p.part01 [0/2]", first["name"])
    check("groups parsed", first["groups"] == ["alt.binaries.movies"], str(first["groups"]))
    seg = first["segments"][0]
    check(
        "segment carries bytes/number/message-id",
        seg == {"bytes": 1024, "number": 1, "message_id": "aaa@msg.id.1"},
        str(seg),
    )

    info_ns = download_nzb.parse_nzb(VALID_NZB_NO_NS)
    check(
        "non-namespaced nzb parses identically",
        info_ns["segment_count"] == 3 and info_ns["total_bytes"] == info["total_bytes"],
    )

    for name, payload in [
        ("malformed XML", b"<nzb><file>"),
        ("wrong root element", b"<rss><channel/></rss>"),
        ("no <file> entries", b"<nzb></nzb>"),
        ("file without <segments>", b"<nzb><file subject='x'/></nzb>"),
        ("segment without bytes", b"<nzb><file><segments><segment>id@x</segment></segments></file></nzb>"),
        (
            "DOCTYPE rejected",
            b'<!DOCTYPE nzb [<!ENTITY x "y">]><nzb><file><segments><segment bytes="1">i</segment></segments></file></nzb>',
        ),
    ]:
        try:
            download_nzb.parse_nzb(payload)
            check(f"{name} → NzbParseError", False, "no exception raised")
        except download_nzb.NzbParseError as exc:
            check(f"{name} → NzbParseError", bool(str(exc)), str(exc))

    # Limits — shrink the module constants so the test stays fast.
    orig = (
        download_nzb.MAX_PAYLOAD_BYTES,
        download_nzb.MAX_FILES,
        download_nzb.MAX_SEGMENTS_PER_FILE,
        download_nzb.MAX_TOTAL_SEGMENTS,
    )
    try:
        download_nzb.MAX_PAYLOAD_BYTES = 64
        try:
            download_nzb.parse_nzb(VALID_NZB)
            check("oversized payload rejected", False, "no exception raised")
        except download_nzb.NzbParseError as exc:
            check("oversized payload rejected", "larger than" in str(exc), str(exc))

        download_nzb.MAX_PAYLOAD_BYTES = orig[0]
        download_nzb.MAX_FILES = 1
        try:
            download_nzb.parse_nzb(VALID_NZB)
            check("file-count limit rejected", False, "no exception raised")
        except download_nzb.NzbParseError as exc:
            check("file-count limit rejected", "<file>" in str(exc), str(exc))

        download_nzb.MAX_FILES = orig[1]
        download_nzb.MAX_SEGMENTS_PER_FILE = 1
        try:
            download_nzb.parse_nzb(VALID_NZB)
            check("per-file segment limit rejected", False, "no exception raised")
        except download_nzb.NzbParseError as exc:
            check("per-file segment limit rejected", "<segment>" in str(exc), str(exc))

        download_nzb.MAX_SEGMENTS_PER_FILE = orig[2]
        download_nzb.MAX_TOTAL_SEGMENTS = 2  # first file alone has 2 segments
        try:
            download_nzb.parse_nzb(VALID_NZB)
            check("total segment limit rejected", False, "no exception raised")
        except download_nzb.NzbParseError as exc:
            check("total segment limit rejected", "in total" in str(exc), str(exc))
    finally:
        (
            download_nzb.MAX_PAYLOAD_BYTES,
            download_nzb.MAX_FILES,
            download_nzb.MAX_SEGMENTS_PER_FILE,
            download_nzb.MAX_TOTAL_SEGMENTS,
        ) = orig


# ── Endpoint tests (in-process) ──────────────────────────────────────────────


def test_endpoint() -> None:
    print("[endpoint]")
    cfg = {
        "download_dir": WORK,
        "max_concurrent": 3,
        "categories": [],
        "duplicate_policy": "rename",
    }
    orig_load = downloads._load_config
    orig_save = downloads._save_tasks
    orig_emit = notifications_service.emit_event
    downloads._load_config = lambda: cfg
    downloads._save_tasks = lambda: None
    notifications_service.emit_event = lambda *a, **k: None
    try:
        with path_scope.system_scope("alice"):
            # AC1: a valid upload queues a kind="nzb" task with metadata.
            result = asyncio.run(
                downloads.add_nzb(files=[upload("movie.nzb", VALID_NZB)], path="", folder="", category="")
            )
            queued = result.get("queued") or []
            check("valid upload → one queued task", len(queued) == 1 and not result.get("errors"), str(result)[:200])
            if queued:
                task = queued[0]
                check("task kind is nzb", task.get("kind") == "nzb", str(task.get("kind")))
                check("task name from filename", task.get("name") == "movie", str(task.get("name")))
                check("task path under download_dir", str(task.get("path", "")).startswith(WORK), str(task.get("path")))
                nzb = task.get("nzb") or {}
                check(
                    "nzb metadata exposed (files/segments/bytes)",
                    nzb.get("file_count") == 2
                    and nzb.get("segment_count") == 3
                    and nzb.get("total_bytes") == 3584
                    and len(nzb.get("files") or []) == 2,
                    str(nzb)[:200],
                )
                check(
                    "per-file summary carries segment counts",
                    all(f.get("segment_count") in (1, 2) for f in nzb.get("files") or []),
                    str(nzb.get("files"))[:160],
                )
                check(
                    "per-file fields name/error/segment_count present",
                    all(
                        "name" in f and "error" in f and "segment_count" in f
                        and f.get("error") == ""
                        for f in nzb.get("files") or []
                    ),
                    str(nzb.get("files"))[:160],
                )
                check(
                    "pump refuses HTTP engine → readable NZB engine missing message",
                    task.get("status") == "error" and "Silnik NZB" in str(task.get("error", "")),
                    f"{task.get('status')}: {task.get('error')}",
                )
                check("size is the summed segment bytes", task.get("size") == 3584, str(task.get("size")))

            # AC2: a broken file lands in errors[] and does not abort the batch.
            result2 = asyncio.run(
                downloads.add_nzb(
                    files=[upload("good.nzb", VALID_NZB), upload("broken.nzb", BROKEN_NZB)],
                    path="",
                    folder="",
                    category="",
                )
            )
            queued2 = result2.get("queued") or []
            errors2 = result2.get("errors") or []
            check(
                "batch: good file queued, broken file in errors[]",
                len(queued2) == 1 and len(errors2) == 1 and errors2[0].get("file") == "broken.nzb",
                str(result2)[:240],
            )
            check("error describes the problem per file", bool(str(errors2[0].get("error", ""))), str(errors2))

            # Only-broken batch → 400 with a readable detail.
            try:
                asyncio.run(
                    downloads.add_nzb(files=[upload("broken.nzb", BROKEN_NZB)], path="", folder="", category="")
                )
                check("all-broken batch → HTTPException 400", False, "no exception raised")
            except HTTPException as exc:
                check(
                    "all-broken batch → HTTPException 400",
                    exc.status_code == 400 and "broken.nzb" in str(exc.detail),
                    f"{exc.status_code}: {exc.detail}",
                )

            # Path-based add: an .nzb already inside the download directory.
            (Path(WORK) / "from-path.nzb").write_bytes(VALID_NZB)
            result3 = asyncio.run(downloads.add_nzb(files=None, path="from-path.nzb", folder="", category=""))
            queued3 = result3.get("queued") or []
            check(
                "path add queues the task",
                len(queued3) == 1 and queued3[0].get("name") == "from-path",
                str(result3)[:200],
            )

            # Missing path → readable error entry, not a crash.
            try:
                asyncio.run(downloads.add_nzb(files=None, path="missing.nzb", folder="", category=""))
                check("missing path file → HTTPException 400", False, "no exception raised")
            except HTTPException as exc:
                check("missing path file → HTTPException 400", exc.status_code == 400, str(exc.detail))

            # Scope enforcement: a non-admin identity cannot queue from a
            # download_dir outside its allowed roots (fail closed via sanitize).
            with path_scope.system_scope("bob", role="user"):
                try:
                    asyncio.run(downloads.add_nzb(files=None, path="from-path.nzb", folder="", category=""))
                    check("non-admin out-of-scope path → 403", False, "no exception raised")
                except HTTPException as exc:
                    check("non-admin out-of-scope path → 403", exc.status_code == 403, str(exc.detail))

        # Queue state stayed consistent: every created task is in _tasks and
        # serializable through the public shape.
        nzb_tasks = [t for t in downloads._tasks if t.get("kind") == "nzb"]
        check("queue holds exactly the queued nzb tasks", len(nzb_tasks) == 3, str(len(nzb_tasks)))
        check(
            "no task was fed to the HTTP engine",
            all(t.get("status") == "error" and "Silnik NZB" in str(t.get("error", "")) for t in nzb_tasks),
            str([(t.get("name"), t.get("status")) for t in nzb_tasks]),
        )
    finally:
        downloads._load_config = orig_load
        downloads._save_tasks = orig_save
        notifications_service.emit_event = orig_emit


def main() -> int:
    try:
        test_parser()
        test_endpoint()
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
        shutil.rmtree(WORK, ignore_errors=True)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURE(S): {FAILURES}")
        return 1
    print("\nAll download_nzb tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
