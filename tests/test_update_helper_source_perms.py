#!/usr/bin/env python3
"""Behavioral regression for the core-update helper (2027-01-02 outage).

`deploy/ethos-update` checks helper file permissions with shell arithmetic.
`stat -c %a` prints octal digits (775) but `$((10#775 & 002))` parses decimal,
so a normal 755/775 helper was rejected as "world-writable" with exit code 7
after the helper had already run `git reset --hard` to the target release. The
service was never restarted, and the next click reported "up_to_date".

These checks extract the real shell functions from `deploy/ethos-update` and
run them in bash, so the permission and stale-checkout behavior is exercised
rather than grepped.
"""

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "deploy" / "ethos-update"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def extract_function(text: str, name: str) -> str:
    match = re.search(rf"(?m)^{re.escape(name)}\(\) \{{[ \t]*#.*$|^{re.escape(name)}\(\) \{{$", text)
    if not match:
        match = re.search(rf"(?m)^{re.escape(name)}\(\) \{{", text)
    if not match:
        raise AssertionError(f"function {name} not found in {HELPER}")
    lines = text[match.start():].splitlines(keepends=True)
    out: list[str] = []
    for line in lines:
        out.append(line)
        if line.rstrip() == "}":
            break
    return "".join(out)


def run_check_helper(tmp: Path, source: str, path: Path, service_uid: str, service_gids: str) -> tuple[str, int]:
    funcs = extract_function(source, "octal_mode") + "\n" + extract_function(source, "check_helper_source")
    harness = tmp / "check_helper_source.sh"
    harness.write_text(
        f"""#!/bin/bash
set -u
SERVICE_UID="{service_uid}"
SERVICE_USER="svc-test"
SERVICE_GIDS="{service_gids}"
HELPER_SOURCE_ERROR=""
log() {{ printf '%s\\n' "$*" >&2; }}
die() {{ printf 'DIE:%s\\n' "$*" >&2; exit "${{2:-1}}"; }}
{funcs}
check_helper_source "$1"
rc=$?
printf 'RC=%s\\n' "$rc"
printf 'ERR=%s\\n' "${{HELPER_SOURCE_ERROR:-}}"
printf 'AFTER\\n'
exit 0
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["bash", str(harness), str(path)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return proc.stdout + proc.stderr, proc.returncode


def parse_result(output: str) -> tuple[int, str, bool]:
    rc = None
    err = ""
    for line in output.splitlines():
        if line.startswith("RC="):
            try:
                rc = int(line[3:])
            except ValueError:
                rc = -1
        elif line.startswith("ERR="):
            err = line[4:]
    return (-1 if rc is None else rc), err, "AFTER" in output


def run_service_check(tmp: Path, source: str, install_dir: Path, ts: str) -> int:
    funcs = "\n".join(
        extract_function(source, name)
        for name in ("service_start_epoch", "checkout_mtime_epoch", "service_is_current_checkout")
    )
    bin_dir = tmp / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_systemctl = bin_dir / "systemctl"
    fake_systemctl.write_text(
        '#!/bin/sh\nprintf "%s\\n" "${ETHOS_TEST_SYSTEMCTL_TS:-}"\n',
        encoding="utf-8",
    )
    fake_systemctl.chmod(0o755)
    harness = tmp / "service_check.sh"
    harness.write_text(
        f"""#!/bin/bash
set -u
INSTALL_DIR="$1"
SERVICE_UNIT="ethos-nas.service"
{funcs}
service_is_current_checkout
printf 'RC=%s\\n' "$?"
""",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["ETHOS_TEST_SYSTEMCTL_TS"] = ts
    proc = subprocess.run(
        ["bash", str(harness), str(install_dir)],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return -1
    for line in proc.stdout.splitlines():
        if line.startswith("RC="):
            return int(line[3:])
    return -1


def main() -> int:
    source = HELPER.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="ethos-helper-perms-") as raw_tmp:
        tmp = Path(raw_tmp)
        target = tmp / "helper.sh"
        target.write_text("#!/bin/bash\necho helper\n", encoding="utf-8")
        st = target.stat()
        owner_uid = str(st.st_uid)
        other_uid = str(st.st_uid + 1)
        other_gid = str(st.st_gid + 1)
        owning_gid = str(st.st_gid)

        cases = [
            ("0755 owned by non-service user is accepted", 0o755, other_uid, other_gid, True, ""),
            ("0775 owned by non-service/other-group is accepted", 0o775, other_uid, other_gid, True, ""),
            ("0644 is accepted", 0o644, other_uid, other_gid, True, ""),
            ("0777 is rejected as world-writable", 0o777, other_uid, other_gid, False, "world-writable"),
            ("0775 group-writable for service group is rejected", 0o775, other_uid, owning_gid, False, "group-writable"),
            ("file owned by the service user is rejected", 0o755, owner_uid, other_gid, False, "owned by"),
        ]
        for label, mode, uid, gids, accepted, needle in cases:
            target.chmod(mode)
            out, _ = run_check_helper(tmp, source, target, uid, f" {gids} ")
            rc, err, returned = parse_result(out)
            ok = rc == 0 if accepted else rc != 0
            if not accepted and needle:
                ok = ok and needle in (err + out)
            check(f"perms: {label}", ok and returned, f"rc={rc} err={err!r} out={out!r}")

        print("\n[stale checkout detection]")
        install = tmp / "install"
        (install / "backend").mkdir(parents=True)
        (install / ".git").mkdir(exist_ok=True)
        config = install / "backend" / "config.py"
        index = install / ".git" / "index"
        config.write_text('APP_VERSION = "2.0.0"\n', encoding="utf-8")
        index.write_bytes(b"index")
        checkout_epoch = 1_800_000_000
        os.utime(config, (checkout_epoch, checkout_epoch))
        os.utime(index, (checkout_epoch, checkout_epoch))

        def stamp(epoch: int) -> str:
            return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(epoch))

        check("service started after checkout is current",
              run_service_check(tmp, source, install, stamp(checkout_epoch + 60)) == 0)
        check("service started before checkout is stale",
              run_service_check(tmp, source, install, stamp(checkout_epoch - 60)) == 1)
        check("inactive service (empty start time) is stale",
              run_service_check(tmp, source, install, "") == 1)
        # The git index is rewritten by `git reset --hard`; even if config.py
        # kept an older mtime, a reset after the service start means stale.
        os.utime(index, (checkout_epoch + 120, checkout_epoch + 120))
        check("newer git index mtime marks service stale",
              run_service_check(tmp, source, install, stamp(checkout_epoch + 60)) == 1)

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
