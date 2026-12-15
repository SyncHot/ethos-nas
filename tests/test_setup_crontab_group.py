#!/usr/bin/env python3
"""Guard — the installer must grant the service user crontab group membership (#88).

`/var/spool/cron/crontabs` is `root:crontab 1730`; without `crontab` group
membership every Cron app mutation fails with "Failed to write crontab" while
reads silently return an empty list. This test reads files only (no execution,
no root):

    .venv/bin/python tests/test_setup_crontab_group.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "setup_scripts" / "setup_service.sh"
DOC = ROOT / "docs" / "service-user.md"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    text = INSTALLER.read_text(encoding="utf-8")

    check("installer grants the crontab group", 'usermod -aG crontab "${TARGET_USER}"' in text)

    # The grant must be guarded (minimal systems may lack the cron package) and
    # idempotent, exactly like the shadow/adm grants.
    section = re.search(
        r"# ── 4c-bis\..*?(?=\n# ── )", text, re.DOTALL
    )
    check("dedicated crontab section present", section is not None)
    if section:
        body = section.group(0)
        check("grant guarded by getent group crontab", "getent group crontab" in body)
        check("grant is idempotent (membership pre-check)", 'grep -qx "crontab"' in body)
        check("restart note printed", "effective after service restart" in body)

    doc = DOC.read_text(encoding="utf-8")
    check("docs mention the crontab group", "crontab" in doc and "usermod -aG crontab" in doc)
    check(
        "docs carry the repair one-liner for existing installs",
        "sudo usermod -aG crontab ethos-nas && sudo systemctl restart ethos-nas" in doc,
    )

    print(f"\n{'ALL PASS' if not FAILURES else str(len(FAILURES)) + ' FAILURE(S)':^20}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
