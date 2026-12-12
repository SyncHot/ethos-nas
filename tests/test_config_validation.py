#!/usr/bin/env python3
"""#19 — config validation: bad env values fall back to defaults with a WARNING.

Every case imports ``backend.config`` in a FRESH interpreter (the settings
singleton is built at import time), so each check starts from a clean slate
and the real environment can never leak in: inherited ``ETHOS_*`` variables
are stripped and the subprocess runs against an isolated data dir.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

_passed = 0
_failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [PASS] {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


# Attributes read back from the subprocess (all numeric, all validated).
_ATTRS = [
    "PORT",
    "RETENTION_INTERVAL",
    "HEALTH_CHECK_INTERVAL",
    "DISK_WARN_PERCENT",
    "MEMORY_WARN_PERCENT",
    "UPDATE_TTL_SECONDS",
    "LOG_RING_SIZE",
    "PRESSURE_CHECK_INTERVAL",
    "TEMP_CHUNK_TTL_HOURS",
    "CONFIG_SNAPSHOT_INTERVAL",
    "SWAP_WARN_PERCENT",
]

_CODE = (
    "import json, logging, sys\n"
    "logging.basicConfig(level=logging.WARNING, stream=sys.stderr,\n"
    "                    format='%(levelname)s %(message)s')\n"
    "from backend.config import settings\n"
    f"attrs = {_ATTRS!r}\n"
    "print(json.dumps({a: getattr(settings, a) for a in attrs}))\n"
)


def run_config(overrides: dict[str, str]) -> tuple[dict, str, int]:
    """Import backend.config with *overrides*; return (attrs, stderr, returncode)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ETHOS_")}
    env["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-cfg-test-")
    env["ETHOS_ALLOW_INSECURE"] = "1"  # hermetic: skip jwt_secret bootstrap side effects
    env.update(overrides)
    proc = subprocess.run(
        [PY, "-c", _CODE],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(ROOT),
    )
    try:
        attrs = json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError):
        attrs = {}
    return attrs, proc.stderr, proc.returncode


def main() -> int:
    print("Config validation (#19)")

    print("Bad values fall back to the documented default + WARNING")
    attrs, err, rc = run_config({"ETHOS_RETENTION_INTERVAL": "-5"})
    check(
        "negative interval → default 21600",
        rc == 0 and attrs.get("RETENTION_INTERVAL") == 21600,
        f"rc={rc} attrs={attrs}",
    )
    check(
        "negative interval logs a WARNING naming the var", "ETHOS_RETENTION_INTERVAL" in err and "WARNING" in err, err
    )

    attrs, err, rc = run_config({"ETHOS_HEALTH_CHECK_INTERVAL": "0"})
    check(
        "zero interval → default 300",
        rc == 0 and attrs.get("HEALTH_CHECK_INTERVAL") == 300,
        f"rc={rc} attrs={attrs}",
    )
    check("zero interval logs a WARNING", "ETHOS_HEALTH_CHECK_INTERVAL" in err, err)

    attrs, err, rc = run_config({"ETHOS_DISK_WARN_PERCENT": "-10"})
    check(
        "percentage < 0 → default 90.0",
        rc == 0 and attrs.get("DISK_WARN_PERCENT") == 90.0,
        f"rc={rc} attrs={attrs}",
    )
    check("percentage < 0 logs a WARNING", "ETHOS_DISK_WARN_PERCENT" in err, err)

    attrs, err, rc = run_config({"ETHOS_MEMORY_WARN_PERCENT": "150"})
    check(
        "percentage > 100 → default 90.0",
        rc == 0 and attrs.get("MEMORY_WARN_PERCENT") == 90.0,
        f"rc={rc} attrs={attrs}",
    )
    check("percentage > 100 logs a WARNING", "ETHOS_MEMORY_WARN_PERCENT" in err, err)

    attrs, err, rc = run_config({"ETHOS_PORT": "", "ETHOS_LOG_RING_SIZE": ""})
    check(
        "empty strings → defaults (PORT 9000, LOG_RING_SIZE 5000)",
        rc == 0 and attrs.get("PORT") == 9000 and attrs.get("LOG_RING_SIZE") == 5000,
        f"rc={rc} attrs={attrs}",
    )
    check(
        "empty strings log WARNINGs for both vars",
        "ETHOS_PORT" in err and "ETHOS_LOG_RING_SIZE" in err,
        err,
    )

    attrs, err, rc = run_config({"ETHOS_UPDATE_TTL_SECONDS": "abc"})
    check(
        "garbage value → default 3600",
        rc == 0 and attrs.get("UPDATE_TTL_SECONDS") == 3600,
        f"rc={rc} attrs={attrs}",
    )
    check("garbage logs a WARNING", "ETHOS_UPDATE_TTL_SECONDS" in err, err)

    attrs, err, rc = run_config({"ETHOS_PORT": "99999"})
    check(
        "port out of range → default 9000",
        rc == 0 and attrs.get("PORT") == 9000,
        f"rc={rc} attrs={attrs}",
    )

    print("Module imports cleanly even with everything broken at once")
    attrs, err, rc = run_config(
        {
            "ETHOS_RETENTION_INTERVAL": "-5",
            "ETHOS_DISK_WARN_PERCENT": "150",
            "ETHOS_PORT": "",
            "ETHOS_UPDATE_TTL_SECONDS": "abc",
            "ETHOS_HEALTH_CHECK_INTERVAL": "0",
        }
    )
    check(
        "import survives a wall of bad values (rc=0)",
        rc == 0,
        f"rc={rc} stderr={err}",
    )
    check(
        "every broken value fell back to its default",
        attrs.get("RETENTION_INTERVAL") == 21600
        and attrs.get("DISK_WARN_PERCENT") == 90.0
        and attrs.get("PORT") == 9000
        and attrs.get("UPDATE_TTL_SECONDS") == 3600
        and attrs.get("HEALTH_CHECK_INTERVAL") == 300,
        f"attrs={attrs}",
    )

    print("Good values pass through unchanged, silently")
    attrs, err, rc = run_config(
        {
            "ETHOS_RETENTION_INTERVAL": "123",
            "ETHOS_DISK_WARN_PERCENT": "77.5",
            "ETHOS_PORT": "9100",
            "ETHOS_PRESSURE_CHECK_INTERVAL": "2.5",
            "ETHOS_TEMP_CHUNK_TTL_HOURS": "48",
            "ETHOS_SWAP_WARN_PERCENT": "33",
        }
    )
    check(
        "valid values kept verbatim (int and float)",
        attrs.get("RETENTION_INTERVAL") == 123
        and attrs.get("DISK_WARN_PERCENT") == 77.5
        and attrs.get("PORT") == 9100
        and attrs.get("PRESSURE_CHECK_INTERVAL") == 2.5
        and attrs.get("TEMP_CHUNK_TTL_HOURS") == 48
        and attrs.get("SWAP_WARN_PERCENT") == 33.0,
        f"attrs={attrs}",
    )
    check("no WARNING for valid values", "WARNING" not in err, err)

    print("Inclusive bounds are accepted")
    attrs, err, rc = run_config(
        {
            "ETHOS_DISK_WARN_PERCENT": "0",
            "ETHOS_MEMORY_WARN_PERCENT": "100",
            "ETHOS_HEALTH_CHECK_INTERVAL": "1",
        }
    )
    check(
        "0 / 100 percent and interval 1 accepted",
        attrs.get("DISK_WARN_PERCENT") == 0.0
        and attrs.get("MEMORY_WARN_PERCENT") == 100.0
        and attrs.get("HEALTH_CHECK_INTERVAL") == 1,
        f"attrs={attrs}",
    )
    check("bounds acceptance is silent", "WARNING" not in err, err)

    print()
    total = _passed + _failed
    print(f"{_passed}/{total} checks passed")
    if _failed:
        print("FAILED:", ", ".join([]) or "")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
