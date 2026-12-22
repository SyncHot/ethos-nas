#!/usr/bin/env python3
"""Regression test — deleting a download record whose file/folder is already gone.

ethos-packages#72: when the user removes the target file or its whole folder
outside the app (File Station, `rm -rf`), Delete must still succeed — the
record and its `.part`/metadata are dropped from the list instead of the row
being stuck forever. Clear completed / clear failed must likewise never block
on a missing payload.

Calls the router functions directly (no server, no ETHOS_TEST_PASSWORD), the
same pattern as `test_download_clear_failed.py`. Uses an isolated
ETHOS_DATA_DIR; every fixture lives in a temp dir that is removed at the end.

Run: .venv/bin/python tests/test_download_delete_missing.py
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-dl-del-missing-data-")
os.environ["ETHOS_DATA_DIR"] = DATA
os.environ.setdefault("ETHOS_JWT_SECRET", "download-delete-missing-test")
sys.path.insert(0, str(ROOT))

from backend.routers import downloads  # noqa: E402

FAILURES = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def make_task(task_id: str, status: str, dest: str, *, kind: str = "http", files=None) -> dict:
    task = {
        "id": task_id,
        "url": f"https://example.com/{task_id}",
        "name": os.path.basename(dest) or task_id,
        "path": dest,
        "kind": kind,
        "status": status,
        "size": 100,
        "downloaded": 100,
        "speed": 0,
        "error": "connection reset" if status == "error" else "",
        "created_at": 1,
        "started_at": 2,
        "finished_at": 3,
        "_resume_pos": 0,
        "_name_fixed": False,
        "category": "",
    }
    if kind == "debrid_link":
        task.update({"provider": "alldebrid", "_files": files or []})
    return task


def main() -> int:
    work = tempfile.mkdtemp(prefix="ethos-dl-del-missing-files-")
    try:
        # HTTP record whose file — and even its parent folder — is already gone.
        missing_dest = os.path.join(work, "gone-folder", "nested.bin")
        t_missing = make_task("dl_missing", "completed", missing_dest)

        # HTTP record with a real file + leftover .part: delete must clean both.
        real_dest = os.path.join(work, "real.bin")
        Path(real_dest).write_bytes(b"payload")
        Path(downloads._part_path(real_dest)).write_bytes(b"partial")
        t_real = make_task("dl_real", "completed", real_dest)

        # Debrid record whose whole torrent folder is gone.
        t_debrid = make_task("dl_debrid_gone", "completed", os.path.join(work, "debrid-folder-gone"), kind="debrid")

        # debrid_link record whose per-file destinations are gone.
        t_link = make_task(
            "dl_link_gone",
            "completed",
            work,
            kind="debrid_link",
            files=[{"dest": os.path.join(work, "hoster-gone.bin"), "name": "hoster.bin"}],
        )

        # Failed record with no .part on disk (clear-failed must not block).
        t_failed = make_task("dl_failed_gone", "error", os.path.join(work, "failed-gone.bin"))

        downloads._tasks[:] = [t_missing, t_real, t_debrid, t_link, t_failed]
        downloads._save_tasks()

        # AC1 — delete a record whose file/folder no longer exists: success.
        res = asyncio.run(downloads.cancel_task("dl_missing", True))
        check("delete of missing-file record returns ok", res.get("ok") is True, str(res))
        check("missing-file record removed from list", all(t["id"] != "dl_missing" for t in downloads._tasks))

        # AC2 — delete an existing file: no regression, payload actually goes.
        res = asyncio.run(downloads.cancel_task("dl_real", True))
        check("delete of existing-file record returns ok", res.get("ok") is True, str(res))
        check("existing file removed from disk", not os.path.exists(real_dest))
        check("leftover .part removed too", not os.path.exists(downloads._part_path(real_dest)))

        # Debrid folder / debrid_link dests gone — same idempotent success.
        res = asyncio.run(downloads.cancel_task("dl_debrid_gone", True))
        check("delete of debrid record with gone folder returns ok", res.get("ok") is True, str(res))
        res = asyncio.run(downloads.cancel_task("dl_link_gone", True))
        check("delete of debrid_link record with gone dests returns ok", res.get("ok") is True, str(res))

        # AC3 — bulk clears finish even when payloads are missing.
        downloads._tasks[:] = [t_failed]
        downloads._save_tasks()
        res = asyncio.run(downloads.clear_failed())
        check("clear-failed completes with a missing .part", res.get("removed") == 1, str(res))

        t_done = make_task("dl_done_gone", "completed", os.path.join(work, "done-gone.bin"))
        downloads._tasks[:] = [t_done]
        downloads._save_tasks()
        res = asyncio.run(downloads.clear_completed())
        check("clear-completed completes with a missing file", res.get("removed") == 1, str(res))

        # Persistence — the records stay gone after a reload (no resurrection).
        stored = json.loads((Path(DATA) / "downloads_tasks.json").read_text())
        ids = {t["id"] for t in stored}
        check(
            "persisted list keeps none of the deleted ids",
            not ({"dl_missing", "dl_real", "dl_debrid_gone", "dl_link_gone", "dl_failed_gone", "dl_done_gone"} & ids),
            str(ids),
        )

        # Deleting an already-deleted id is a clean 404, not a crash.
        try:
            asyncio.run(downloads.cancel_task("dl_missing", True))
            check("second delete raises 404", False, "no exception")
        except Exception as exc:  # noqa: BLE001 — expect HTTPException 404
            from fastapi import HTTPException

            check("second delete raises 404", isinstance(exc, HTTPException) and exc.status_code == 404, repr(exc))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(DATA, ignore_errors=True)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
