#!/usr/bin/env python3
"""Folder upload (#510) — relative paths through the chunked upload pipeline.

A folder picker sends ``webkitRelativePath`` values ("Photos/2024/a.jpg"); the
chunked session must recreate that tree under the destination, reject traversal
and keep every plain (single-file) upload working exactly as before.

Runs the real app in-process with a temp data dir — no PAM needed (the admin
token is minted with the test JWT secret).

Run:  .venv/bin/python tests/test_folder_upload.py
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-folder-upload-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "***",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import files_service  # noqa: E402


def _hdr(token):
    return {"Authorization": "Bea" + "rer " + token}


ADMIN_HDRS = _hdr(_create_token("1", "folderadmin", "admin"))

DEST = Path(tempfile.mkdtemp(prefix="ethos-folder-upload-dest-"))
client = TestClient(app)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def _upload(rel_name: str, payload: bytes) -> "tuple[int, dict]":
    """Run one full chunked session (init → chunks → complete) for rel_name."""
    size = len(payload)
    # file_id mirrors the frontend's opaque token (name_timestamp_random) — no
    # path separators in it.
    fid = f"f-{abs(hash(rel_name))}-{size}"
    r = client.post(
        "/api/files/chunked/init",
        headers=ADMIN_HDRS,
        json={"file_id": fid, "filename": rel_name, "dest_dir": str(DEST), "total_size": size},
    )
    if r.status_code != 200:
        return r.status_code, {}
    upload_id = r.json()["upload_id"]
    chunk_size = 5 * 1024 * 1024
    index = 0
    for start in range(0, size, chunk_size):
        blob = payload[start : start + chunk_size]
        rc = client.post(
            f"/api/files/chunked/upload?upload_id={upload_id}&chunk_index={index}",
            headers=ADMIN_HDRS,
            files={"data": ("chunk", blob)},
            data={"upload_id": upload_id, "chunk_index": str(index)},
        )
        if rc.status_code != 200:
            return rc.status_code, {}
        index += 1
    rc = client.post("/api/files/chunked/complete", headers=ADMIN_HDRS, data={"upload_id": upload_id})
    return rc.status_code, (rc.json() if rc.status_code == 200 else {})


print("_safe_relpath unit")
check("bare name passes through", files_service._safe_relpath("a.txt") == "a.txt")
check("nested path kept", files_service._safe_relpath("photos/2024/a.jpg") == os.path.join("photos", "2024", "a.jpg"))
check("leading slash stripped", files_service._safe_relpath("/etc/passwd") == os.path.join("etc", "passwd"))
check("backslashes normalised", files_service._safe_relpath("sub\\a.txt") == os.path.join("sub", "a.txt"))
check("dot segments dropped", files_service._safe_relpath("./a/./b.txt") == os.path.join("a", "b.txt"))
check("empty name falls back", files_service._safe_relpath("") == "uploaded")
try:
    files_service._safe_relpath("../escape.txt")
    check("traversal rejected", False, "no exception raised")
except ValueError:
    check("traversal rejected", True)

print("nested folder upload lands in the destination tree")
status, body = _upload("Photos/2024/vacation.jpg", b"jpeg-bytes")
check("session completes", status == 200 and body.get("ok"), f"{status} {body}")
check("nested file on disk", (DEST / "Photos" / "2024" / "vacation.jpg").read_bytes() == b"jpeg-bytes")
check("result reports basename only", body.get("filename") == "vacation.jpg", str(body.get("filename")))

print("zero-byte file in a nested folder (no chunks sent)")
status, body = _upload("empty/dir/nil.txt", b"")
check("empty nested upload completes", status == 200 and body.get("ok"), f"{status} {body}")
check("empty nested file on disk", (DEST / "empty" / "dir" / "nil.txt").exists())

print("traversal via filename is refused")
status, _ = _upload("../escape.txt", b"x")
check("init answers 400 for ..", status == 400, str(status))
check("nothing escaped the destination", not (DEST.parent / "escape.txt").exists())

print("absolute-looking filename stays inside the destination")
status, body = _upload("/etc/evil.conf", b"x")
check("session completes", status == 200 and body.get("ok"), f"{status} {body}")
check("file landed under dest/etc/", (DEST / "etc" / "evil.conf").exists())

print("plain single-file upload still works (regression)")
status, body = _upload("plain.txt", b"hello")
check("plain upload completes", status == 200 and body.get("ok"), f"{status} {body}")
check("plain file on disk", (DEST / "plain.txt").read_bytes() == b"hello")

print("same relative path twice auto-suffixes instead of overwriting")
_upload("dup.txt", b"first")
status, body = _upload("dup.txt", b"second")
check("second upload completes", status == 200 and body.get("ok"), f"{status} {body}")
check("auto-suffixed name", body.get("filename") == "dup_1.txt", str(body.get("filename")))
check(
    "both copies on disk",
    (DEST / "dup.txt").read_bytes() == b"first" and (DEST / "dup_1.txt").read_bytes() == b"second",
)

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
