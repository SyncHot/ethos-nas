#!/usr/bin/env python3
"""Doctor check for root-helper freshness (audit #65 F3, issue #258).

A stale ``ethos-user-accounts`` that does not know ``list_groups`` makes
Users/Groups fail with silent 500s while the doctor reports everything green.
These tests mock the helper with throwaway scripts — no root, no system paths:
    .venv/bin/python tests/test_doctor_user_accounts_helper.py
"""

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_DATA_DIR = tempfile.mkdtemp(prefix="ethos-doctor-helper-")
os.environ["ETHOS_DATA_DIR"] = _DATA_DIR

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _mock_helper(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def main() -> int:
    from backend.config import settings
    from backend.services import user_accounts

    with tempfile.TemporaryDirectory(prefix="ethos-mock-helpers-") as tmp:
        tmp_path = Path(tmp)
        stale = _mock_helper(
            tmp_path,
            "stale-helper",
            'cat > /dev/null\necho "Unknown account operation" >&2\nexit 1',
        )
        healthy = _mock_helper(
            tmp_path,
            "healthy-helper",
            'cat > /dev/null\nprintf \'{"ok": true, "groups": []}\'\n',
        )
        missing = tmp_path / "no-such-helper"

        original_helper = settings.USER_ACCOUNTS_HELPER
        original_sudo = settings.USER_ACCOUNTS_VIA_SUDO
        try:
            settings.USER_ACCOUNTS_VIA_SUDO = False

            # ── helper_readiness() unit behaviour ──────────────────────────
            settings.USER_ACCOUNTS_HELPER = str(stale)
            probe = user_accounts.helper_readiness()
            check("stale helper: not ok", probe["ok"] is False, json.dumps(probe))
            check("stale helper: flagged stale", probe["stale"] is True, json.dumps(probe))
            check(
                "stale helper: detail carries the error",
                "Unknown account operation" in probe["detail"],
                probe["detail"],
            )

            settings.USER_ACCOUNTS_HELPER = str(healthy)
            probe = user_accounts.helper_readiness()
            check("healthy helper: ok", probe["ok"] is True, json.dumps(probe))
            check("healthy helper: not stale", probe["stale"] is False, json.dumps(probe))

            settings.USER_ACCOUNTS_HELPER = str(missing)
            probe = user_accounts.helper_readiness()
            check("missing helper: not ok", probe["ok"] is False, json.dumps(probe))
            check("missing helper: not flagged stale", probe["stale"] is False, json.dumps(probe))

            # ── doctor integration ─────────────────────────────────────────
            from backend.routers.system import _doctor_checks

            settings.USER_ACCOUNTS_HELPER = str(stale)
            checks = {c["name"]: c for c in _doctor_checks()["checks"]}
            entry = checks.get("user-accounts-helper")
            check("doctor reports user-accounts-helper", entry is not None, str(sorted(checks)))
            if entry:
                check("doctor: stale helper is red", entry["ok"] is False, json.dumps(entry))
                check(
                    "doctor: stale hint points at setup_service.sh",
                    "setup_service.sh" in entry["hint"],
                    entry["hint"],
                )
                check(
                    "doctor: helper check is optional",
                    entry["required"] is False,
                    json.dumps(entry),
                )

            settings.USER_ACCOUNTS_HELPER = str(healthy)
            checks = {c["name"]: c for c in _doctor_checks()["checks"]}
            entry = checks.get("user-accounts-helper")
            check("doctor: healthy helper stays green", bool(entry and entry["ok"]), json.dumps(entry or {}))
        finally:
            settings.USER_ACCOUNTS_HELPER = original_helper
            settings.USER_ACCOUNTS_VIA_SUDO = original_sudo

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
