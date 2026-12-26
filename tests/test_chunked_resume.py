#!/usr/bin/env python3
"""Chunked upload resume (#509) — retry continues from the last acknowledged chunk.

A dropped transfer used to force a full restart: retryUpload abandoned the
server session and re-sent every chunk. The session now survives the retry:

  * ``GET /api/files/chunked/status`` reports what the server already has
    (chunks_received / next_index / received_bytes) so the client can resume;
  * re-sending an already-received chunk is idempotent — no duplicated bytes;
  * an unknown upload_id answers 404, which is the client's fallback signal
    for a fresh session.

Runs the real app in-process with a temp data dir — no PAM needed (the admin
token is minted with the test JWT secret).

Run:  .venv/bin/python tests/test_chunked_resume.py
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-chunk-resume-"))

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


ADMIN_HDRS = _hdr(_create_token("1", "resumeadmin", "admin"))

DEST = Path(tempfile.mkdtemp(prefix="ethos-chunk-resume-dest-"))
client = TestClient(app)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


CHUNK = 5 * 1024 * 1024  # mirrors the frontend CHUNK_SIZE


def _init(filename: str, payload_size: int) -> str:
    resp = client.post(
        "/api/files/chunked/init",
        json={
            "file_id": f"resume-{abs(hash(filename))}-{payload_size}",
            "filename": filename,
            "dest_dir": str(DEST),
            "total_size": payload_size,
        },
        headers=ADMIN_HDRS,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["upload_id"]


def _post_chunk(upload_id: str, index: int, data: bytes):
    return client.post(
        "/api/files/chunked/upload",
        data={"upload_id": upload_id, "chunk_index": str(index)},
        files={"data": ("chunk.bin", data, "application/octet-stream")},
        headers=ADMIN_HDRS,
    )


def _status(upload_id: str):
    return client.get(f"/api/files/chunked/status?upload_id={upload_id}", headers=ADMIN_HDRS)


def _complete(upload_id: str):
    return client.post("/api/files/chunked/complete", data={"upload_id": upload_id}, headers=ADMIN_HDRS)


# ── Unit level: _ChunkStore idempotent append + session_status ───────────────

print("_ChunkStore: replayed chunk is a no-op, resume appends the rest")
store = files_service._ChunkStore()
sess = store.create("unit-file", str(DEST), "unit.bin", total_size=2 * CHUNK + len(b"last-partial-chunk"))
uid = sess["upload_id"]
payload = bytes(range(256)) * (CHUNK // 256)
tail = b"last-partial-chunk"
store.append_chunk(uid, 0, payload)
store.append_chunk(uid, 1, payload)
# Simulate a lost response: the client replays chunk 1 before resuming.
st = store.session_status(uid)
check("status reports 2 chunks received", st["chunks_received"] == 2, str(st))
check("status next_index is 2", st["next_index"] == 2, str(st))
check("status received_bytes matches", st["received_bytes"] == 2 * CHUNK, str(st))
store.append_chunk(uid, 1, payload)  # idempotent replay — must not duplicate
st = store.session_status(uid)
check("replay did not add a chunk", st["chunks_received"] == 2, str(st))
check("replay did not add bytes", st["received_bytes"] == 2 * CHUNK, str(st))
store.append_chunk(uid, 2, tail)
res = store.complete(uid)
expected = payload + payload + tail
check("completed size is exact", res["size"] == len(expected), f"{res['size']} != {len(expected)}")
check("completed content is exact", Path(res["path"]).read_bytes() == expected)
# Gap still refused (sequential enforcement preserved for genuine races).
sess2 = store.create("unit-file-2", str(DEST), "gap.bin", total_size=CHUNK)
try:
    store.append_chunk(sess2["upload_id"], 3, b"x")
    check("out-of-order gap still rejected", False, "no error raised")
except ValueError as exc:
    check("out-of-order gap still rejected", "out of order" in str(exc), str(exc))
try:
    store.session_status("does-not-exist")
    check("unknown session raises for status", False, "no error raised")
except ValueError:
    check("unknown session raises for status", True)

# ── API level: interrupt → status probe → resume → complete ──────────────────

print("API: interrupted upload resumes from the last acknowledged chunk")
size = 2 * CHUNK + 12345  # three chunks, last one partial
full = os.urandom(size)
upload_id = _init("resume-me.bin", size)
# Send chunks 0 and 1, then "drop" (client never sends chunk 2).
check("chunk 0 accepted", _post_chunk(upload_id, 0, full[:CHUNK]).status_code == 200)
check("chunk 1 accepted", _post_chunk(upload_id, 1, full[CHUNK : 2 * CHUNK]).status_code == 200)

st = _status(upload_id)
check("status answers 200", st.status_code == 200, st.text)
body = st.json()
check("status: 2 chunks received", body.get("chunks_received") == 2, str(body))
check("status: next_index 2", body.get("next_index") == 2, str(body))
check("status: received_bytes exact", body.get("received_bytes") == 2 * CHUNK, str(body))
check("status: resumable", body.get("resumable") is True, str(body))

# Client resumes: replays chunk 1 (lost response), then sends the rest.
check("replayed chunk 1 idempotent", _post_chunk(upload_id, 1, full[CHUNK : 2 * CHUNK]).status_code == 200)
check("chunk 2 accepted on resume", _post_chunk(upload_id, 2, full[2 * CHUNK :]).status_code == 200)

done = _complete(upload_id)
check("complete answers 200", done.status_code == 200, done.text)
landed = Path(done.json()["path"]).read_bytes()
check("final file has exact byte count", len(landed) == size, f"{len(landed)} != {size}")
check("final file content identical (no corruption/duplication)", landed == full)

print("API: unknown upload_id answers 404 (client fallback signal)")
st = _status("no-such-session")
check("status 404 for unknown session", st.status_code == 404, str(st.status_code))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
