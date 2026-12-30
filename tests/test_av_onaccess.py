#!/usr/bin/env python3
"""Guard test for antivirus on-access hook."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT

def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    if not ok:
        print(f"  -> {detail}")
        sys.exit(1)

def main():
    files_upload = (ROOT / "backend/routers/files_upload.py").read_text()
    check("files_upload imports antivirus_service",
          "antivirus_service" in files_upload,
          "missing import")
    check("files_upload defines _trigger_av_scan",
          "_trigger_av_scan" in files_upload,
          "missing trigger function")
    check("files_upload creates scan task after upload",
          "asyncio.create_task(_trigger_av_scan" in files_upload,
          "missing task creation")
    check("antivirus_service exists",
          (ROOT / "backend/services/antivirus_service.py").exists(),
          "service file missing")
    svc = (ROOT / "backend/services/antivirus_service.py").read_text()
    check("service defines trigger_scan",
          "async def trigger_scan" in svc,
          "missing trigger_scan")
    check("service degrades gracefully",
          "degraded" in svc.lower(),
          "missing degrade logic")
    print("All checks passed")

if __name__ == "__main__":
    main()