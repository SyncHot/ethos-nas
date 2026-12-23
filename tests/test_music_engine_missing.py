#!/usr/bin/env python3
"""Music engine-missing message — one language, no duplication (#379).

Regression guard for the /music PWA download path: the backend ``ENGINE_MISSING``
detail must be ONE English sentence carrying the install instruction (the PWA is
English-first), and the frontend must show it as-is without appending a second
instruction on top.

    .venv/bin/python tests/test_music_engine_missing.py
"""

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Importing the services registers JSON stores — keep them out of backend/data/.
os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-engine-missing-"))

from backend.services import package_client, ytdlp_service  # noqa: E402

_results: list[tuple[str, bool, str]] = []

_POLISH_DIACRITICS = set("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def test_backend_message() -> None:
    print("\n[backend ENGINE_MISSING]")
    msg = ytdlp_service.ENGINE_MISSING
    check("names the package and where to install it", "Music Engine" in msg and "Packages" in msg, msg)
    check(
        "single-language (English — no Polish diacritics)",
        not (_POLISH_DIACRITICS & set(msg)),
        msg,
    )
    check(
        "one instruction, not duplicated",
        len(re.findall(r"\binstall\b", msg, flags=re.IGNORECASE)) == 1,
        msg,
    )


def test_engine_failure_mapping() -> None:
    print("\n[engine_failure mapping]")
    missing = ytdlp_service.engine_failure(package_client.PackageUnavailable("not installed"))
    check(
        "PackageUnavailable → 503 with the ENGINE_MISSING detail",
        missing.status_code == 503 and missing.detail == ytdlp_service.ENGINE_MISSING,
        f"{missing.status_code} {missing.detail!r}",
    )
    broken = ytdlp_service.engine_failure(package_client.PackageCallError("boom"))
    check("PackageCallError → 502 (different message)", broken.status_code == 502, str(broken.status_code))


def test_frontend_does_not_append() -> None:
    print("\n[frontend actions.js]")
    src = (ROOT / "frontend" / "static" / "music" / "actions.js").read_text(encoding="utf-8")
    check(
        "no appended 'Install the music engine…' instruction",
        "Install the music engine from Packages" not in src,
    )
    check("batch failure shows the backend detail as-is", "message: errorText(error)" in src)


def main() -> int:
    test_backend_message()
    test_engine_failure_mapping()
    test_frontend_does_not_append()

    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
