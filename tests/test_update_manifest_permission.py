#!/usr/bin/env python3
"""Unreadable/corrupt APK update manifest must not masquerade as "Corrupt".

Audit #362 finding F2: `GET /api/app/version?app=moments` answered 500
"Corrupt update manifest" when the sidecar `<apk>.update.json` existed but the
service user had no read permission (`PermissionError`, logged as a parse
failure). The router must now distinguish:

  * PermissionError  → 503 "Update manifest unreadable" + actionable ERROR log
  * invalid JSON     → 500 "Corrupt update manifest" (unchanged)
  * other OSError    → 503 "Update manifest unreadable"

Run:  .venv/bin/python tests/test_update_manifest_permission.py
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

DATA = tempfile.mkdtemp(prefix="ethos-update-manifest-perm-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "update-manifest-permission-test",
    }
)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from backend.config import settings  # noqa: E402
from backend.routers import updates  # noqa: E402

FAILURES = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def make_apk(folder: Path, manifest_text: str | None) -> Path:
    apk = folder / "app-debug.apk"
    apk.write_bytes(b"fake-apk-bytes")
    if manifest_text is not None:
        (folder / "app-debug.apk.update.json").write_text(manifest_text)
    return apk


def call_version(app: str = "moments"):
    return asyncio.run(updates.get_app_version(app=app))


def main() -> int:
    settings.APK_PATHS["moments"] = ""  # use defaults/override below

    print("[unreadable manifest → 503, not 500 Corrupt]")
    folder = Path(DATA) / "apks" / "moments"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "app-debug.apk.update.json"
    apk = make_apk(folder, json.dumps({"version_code": 7, "version_name": "1.1.4"}))
    settings.APK_PATHS["moments"] = str(apk)

    manifest.chmod(0o000)
    try:
        call_version()
        check("unreadable manifest raises", False, "no exception")
    except HTTPException as exc:
        check("unreadable manifest → 503", exc.status_code == 503, str(exc.status_code))
        check(
            "detail is 'Update manifest unreadable', not 'Corrupt update manifest'",
            exc.detail == "Update manifest unreadable",
            str(exc.detail),
        )
    finally:
        manifest.chmod(0o644)

    print("\n[readable manifest → payload unchanged]")
    info = call_version()
    check("version_code passthrough", info["version_code"] == 7, str(info))
    check("app-scoped download url", info["url"] == "/api/app/download?app=moments", str(info.get("url")))

    print("\n[corrupt JSON → still 500 Corrupt]")
    manifest.write_text("{not json")
    try:
        call_version()
        check("corrupt manifest raises", False, "no exception")
    except HTTPException as exc:
        check("corrupt JSON → 500", exc.status_code == 500, str(exc.status_code))
        check("detail stays 'Corrupt update manifest'", exc.detail == "Corrupt update manifest", str(exc.detail))

    print()
    if FAILURES:
        print(f"FAIL: {len(FAILURES)} check(s): {FAILURES}")
        return 1
    print("OK: all checks passed")
    return 0


if __name__ == "__main__":
    if os.geteuid() == 0:
        # root bypasses file permissions — the PermissionError path cannot be
        # exercised; report SKIP (77) so run_tests.py does not count it as a pass.
        print("[SKIP] running as root — chmod-based PermissionError not observable")
        sys.exit(77)
    sys.exit(main())
