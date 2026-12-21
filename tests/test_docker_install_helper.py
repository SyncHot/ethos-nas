#!/usr/bin/env python3
"""Guard — the Docker provisioning helper must survive key rotation and retries (#154).

Clean-VM verification (2026-12-21) found three defects in the generated
``/usr/local/bin/ethos-docker-install``:

1. the helper dearmored Docker's key into ``docker.asc`` — apt ignores binary
   content in a ``*.asc`` keyring ("unsupported filetype"), so every repo
   signature check failed with NO_PUBKEY;
2. only the original signing fingerprint was pinned, while Docker's 2025/26
   rotation key signs newer distro repos (e.g. Ubuntu 26.04 "resolute");
3. a failed run left a stale ``docker.list`` behind and the helper's first
   ``apt-get update`` died on it before the keyring could be rewritten,
   wedging every retry.

This test reads ``setup_scripts/setup_service.sh`` only (no execution, no root):

    .venv/bin/python tests/test_docker_install_helper.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "setup_scripts" / "setup_service.sh"

FPR_OLD = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
FPR_ROTATION = "D3306A018370199E527AE7997EA0A9C3F273FCD8"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    text = INSTALLER.read_text(encoding="utf-8")
    m = re.search(r"cat >\"\$\{DOCKER_TMP\}\" <<'EOF'\n(.*?)\nEOF\n", text, re.DOTALL)
    check("helper heredoc present in setup_service.sh", m is not None)
    if not m:
        print(f"\n{'0 FAILURE(S)':^20}")
        return 1
    helper = m.group(1)

    # 1. Key filetype: the keyring must stay ASCII-armored (apt rejects binary
    #    in *.asc). No dearmor may write to KEYRING.
    check(
        "no dearmor into the keyring", "--dearmor" not in helper or "KEYRING" not in helper.split("--dearmor")[1][:80]
    )
    check(
        "keyring installed armored as served",
        'install -m 0644 "${KEY_TMP}" "${KEYRING}"' in helper,
    )

    # 2. Fingerprint pinning: both the original and the rotation key must be
    #    pinned, and every downloaded key must be checked against the pins.
    check("original fingerprint pinned", FPR_OLD in helper)
    check("rotation fingerprint pinned", FPR_ROTATION in helper)
    check(
        "all downloaded keys validated against the pins",
        re.search(r'case " \$\{KEY_FPRS\} " in \*" \$\{f\} "\*', helper) is not None,
    )
    check("mismatch aborts the install", "exit 6" in helper)

    # 3. Self-heal: the initial refresh must be tolerant so a stale docker.list
    #    from a failed run cannot wedge retries; the authoritative update after
    #    the keyring/sources rewrite stays fatal (no `||` on it).
    updates = re.findall(r"^apt-get update.*$", helper, re.MULTILINE)
    check("two apt-get update calls present", len(updates) == 2, str(len(updates)))
    if len(updates) == 2:
        check("initial update is tolerant (retry-safe)", "||" in updates[0], updates[0])
        check("authoritative update stays fatal", "||" not in updates[1], updates[1])

    print(f"\n{'ALL PASS' if not FAILURES else str(len(FAILURES)) + ' FAILURE(S)':^20}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
