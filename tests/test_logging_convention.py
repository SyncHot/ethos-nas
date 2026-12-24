#!/usr/bin/env python3
"""Logging convention guard (TODO.md P1-02).

Every module under backend/routers and backend/services must define a child
logger whose name is the dotted module path under the `ethos-nas` root:

    backend/routers/health.py          -> ethos-nas.routers.health
    backend/services/camera_service.py -> ethos-nas.services.camera_service

That is what routes records into the App Events store and makes filtering by
module reliable. No server needed.

Pytest-shaped (issue #36) and still runnable standalone:

    .venv/bin/python -m pytest tests/test_logging_convention.py
    .venv/bin/python tests/test_logging_convention.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGGER_RE = re.compile(r"getLogger\(\s*[\"'](ethos-nas[^\"']*)[\"']")


def expected_name(rel: Path) -> str:
    return "ethos-nas." + ".".join(rel.with_suffix("").parts)


def _scan_logger_convention() -> tuple[list[str], list[str]]:
    """Return (modules without an ethos logger, modules with a wrong name)."""
    missing: list[str] = []
    mismatched: list[str] = []
    for sub in ("routers", "services"):
        for path in sorted((ROOT / "backend" / sub).glob("*.py")):
            if path.name == "__init__.py":
                continue
            rel = path.relative_to(ROOT / "backend")
            expected = expected_name(rel)
            text = path.read_text(encoding="utf-8", errors="replace")
            names = LOGGER_RE.findall(text)
            if not names:
                missing.append(str(rel))
            elif expected not in names:
                mismatched.append(f"{rel}: expected {expected}, found {names}")
    return missing, mismatched


def test_every_router_service_defines_an_ethos_logger():
    missing, _mismatched = _scan_logger_convention()
    assert not missing, ", ".join(missing)


def test_logger_names_match_the_module_path():
    _missing, mismatched = _scan_logger_convention()
    assert not mismatched, "; ".join(mismatched)


# ── Frontend apps: catch without a logger (#397) ─────────────────────────────
# Every core app under frontend/static/apps/*.js that catches errors must also
# report them through core/logger.js, so failures are replayable from the Log
# Viewer (browser:<app> source) instead of dying in a toast. Documented
# exceptions: terminal.js only has defensive xterm/ws/fit cleanup catches and
# is explicitly out of scope for #397; fm-controls.js catches are pure
# localStorage preference persistence (no user-visible failure path).
FRONTEND_APPS_DIR = ROOT / "frontend" / "static" / "apps"
FRONTEND_LOGGER_ALLOWLIST = {"terminal.js", "fm-controls.js"}
CATCH_RE = re.compile(r"\bcatch\b")


def test_frontend_apps_with_catch_report_through_the_logger():
    offenders = []
    for path in sorted(FRONTEND_APPS_DIR.glob("*.js")):
        if path.name in FRONTEND_LOGGER_ALLOWLIST:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if CATCH_RE.search(text) and "core/logger.js" not in text:
            offenders.append(path.name)
    assert not offenders, (
        "apps with catch blocks must import core/logger.js (logError/logWarn) "
        "or be added to FRONTEND_LOGGER_ALLOWLIST with a reason: " + ", ".join(offenders)
    )


def test_main_defines_the_root_logger():
    # The root logger must exist in main.py (the AppLogHandler attaches to it).
    main_src = (ROOT / "backend/main.py").read_text(encoding="utf-8")
    assert 'getLogger("ethos-nas")' in main_src


def test_main_attaches_the_unified_log_handler():
    main_src = (ROOT / "backend/main.py").read_text(encoding="utf-8")
    assert "_applog_attach()" in main_src


def test_main_imports_the_unified_store():
    main_src = (ROOT / "backend/main.py").read_text(encoding="utf-8")
    assert "backend.services.log_service" in main_src


def test_main_keeps_the_store_under_data_dir_logs():
    main_src = (ROOT / "backend/main.py").read_text(encoding="utf-8")
    assert 'settings.DATA_DIR / "logs"' in main_src


def test_only_log_service_writes_the_unified_store():
    # A second log store is a regression: only log_service.py touches the file.
    offenders = []
    for path in sorted((ROOT / "backend").rglob("*.py")):
        if path.name == "log_service.py" or "data" in path.relative_to(ROOT / "backend").parts[:1]:
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if ".jsonl" in line and ("open(" in line or "write_text" in line):
                offenders.append(str(path.relative_to(ROOT)))
                break
    assert not offenders, ", ".join(offenders)


if __name__ == "__main__":
    import conftest  # noqa: E402  — sibling module; resolves when run as a script

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
