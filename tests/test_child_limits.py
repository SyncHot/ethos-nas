#!/usr/bin/env python3
"""Child-process limit tests — services/child_limits.py.

Pytest-shaped (issue #36) and still runnable standalone:

    .venv/bin/python -m pytest tests/test_child_limits.py
    .venv/bin/python tests/test_child_limits.py
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import child_limits  # noqa: E402

_CMD = [sys.executable, "-c", "print('child ok')"]


def test_wrap_disables_itself_for_mem_mb_zero():
    assert child_limits.wrap(_CMD, mem_mb=0) == _CMD


def test_wrap_prefixes_the_launcher():
    wrapped = child_limits.wrap(_CMD, mem_mb=256)
    assert wrapped[:2] == [sys.executable, "-c"], str(wrapped[:6])
    assert wrapped[3] == "256", str(wrapped[:6])
    assert wrapped[5:] == _CMD, str(wrapped)


def test_capped_child_still_runs():
    wrapped = child_limits.wrap(_CMD, mem_mb=256)
    ok = subprocess.run(wrapped, capture_output=True, text=True, timeout=30)
    assert ok.returncode == 0 and "child ok" in ok.stdout, f"rc={ok.returncode} err={ok.stderr[-200:]}"


def test_address_space_cap_actually_binds():
    # 600 MiB inside a 256 MiB address space → MemoryError, a normal failure the
    # caller can report instead of the kernel OOM-killing the biggest process.
    hog = [sys.executable, "-c", "b = bytearray(600 * 1024 * 1024); print(len(b))"]
    limited = subprocess.run(child_limits.wrap(hog, mem_mb=256), capture_output=True, text=True, timeout=60)
    assert limited.returncode != 0, f"rc={limited.returncode}"


def test_describe_exit_names_a_signal():
    assert "signal 9" in child_limits.describe_exit(-9, "boom")


def test_describe_exit_keeps_the_stderr_tail():
    assert "Cannot allocate memory" in child_limits.describe_exit(1, "Cannot allocate memory")


def test_is_memory_exit_flags_signal_deaths():
    assert child_limits.is_memory_exit(-9)


if __name__ == "__main__":
    import conftest  # noqa: E402  — sibling module; resolves when run as a script

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
