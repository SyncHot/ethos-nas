#!/usr/bin/env python3
"""Missing APK must not spam warnings on every poll (ticket #393).

Settings and stale APK clients poll ``GET /api/app/version`` on every open.
When the APK is not deployed (the normal state on servers without an
ethos-moments/ethos-video build), the router must:

  * answer 404 with the stable "APK not available" detail (shape unchanged),
  * log the miss at WARNING **once per app**, then drop to DEBUG, so
    events.jsonl is not flooded with one line per page view.

Run:  .venv/bin/python tests/test_app_version_missing_apk.py
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

DATA = tempfile.mkdtemp(prefix="ethos-missing-apk-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "missing-apk-test",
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


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def main() -> int:
    logger = logging.getLogger("ethos-nas.routers.updates")
    capture = _Capture()
    logger.addHandler(capture)
    # Reset the once-per-app guard in case another test imported this module.
    updates._MISSING_APK_LOGGED.clear()

    missing = Path(DATA) / "nope" / "app-debug.apk"
    settings.APK_PATHS["moments"] = str(missing)

    print("[missing APK → 404, warning once per app]")
    for attempt in (1, 2, 3):
        try:
            asyncio.run(updates.get_app_version(app="moments"))
            check(f"attempt {attempt} raises 404", False, "no exception")
        except HTTPException as exc:
            check(
                f"attempt {attempt}: 404 'APK not available'",
                exc.status_code == 404 and exc.detail == "APK not available",
                f"{exc.status_code} {exc.detail}",
            )

    warnings = [r for r in capture.records if r.levelno >= logging.WARNING]
    check("exactly one WARNING across repeated polls", len(warnings) == 1, f"got {len(warnings)}")
    check(
        "the warning names the app and path",
        bool(warnings) and "moments" in warnings[0].getMessage(),
        warnings[0].getMessage() if warnings else "",
    )

    print("[download endpoint: same once-per-app behaviour]")
    capture.records.clear()
    try:
        asyncio.run(updates.download_apk(app="moments"))
        check("download raises 404", False, "no exception")
    except HTTPException as exc:
        check("download → 404 'APK not available'", exc.status_code == 404, str(exc.detail))
    warnings = [r for r in capture.records if r.levelno >= logging.WARNING]
    check("no second WARNING (already logged for this app)", len(warnings) == 0, f"got {len(warnings)}")

    print("[APK present → version info, no warning]")
    folder = Path(DATA) / "apks" / "moments"
    folder.mkdir(parents=True, exist_ok=True)
    apk = folder / "app-debug.apk"
    apk.write_bytes(b"fake-apk-bytes")
    (folder / "app-debug.apk.update.json").write_text(json.dumps({"version_code": 9, "version_name": "2.3.4"}))
    settings.APK_PATHS["moments"] = str(apk)
    capture.records.clear()
    info = asyncio.run(updates.get_app_version(app="moments"))
    check("version_code served", info.get("version_code") == 9, str(info))
    check("app-scoped download URL", info.get("url") == "/api/app/download?app=moments", str(info.get("url")))
    check(
        "no warning logged for a healthy APK",
        not [r for r in capture.records if r.levelno >= logging.WARNING],
    )

    logger.removeHandler(capture)
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("OK — missing-APK handling is quiet and consistent (#393)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
