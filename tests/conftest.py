"""Shared pytest fixtures + collection guard for the EthOS test suite.

Most ``tests/test_*.py`` files are standalone scripts (driven by
``run_tests.py`` / ``scripts/ci_fast.sh``): they run their checks at import
time and call ``sys.exit``, which crashes pytest collection. This conftest
therefore ignores every file that does not define pytest-style ``test_*``
functions; as a script is converted to pytest it is picked up automatically.

Shared fixtures (issue #36): ``base_url``, ``token``, ``tmp_library``,
``page`` — usable by converted scripts and new tests.
"""

import asyncio
import inspect
import os
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent


def _defines_pytest_tests(path: Path) -> bool:
    """True when the file defines top-level/nested ``test_*`` functions."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.lstrip().startswith(("def test_", "async def test_")) for line in text.splitlines())


# Standalone scripts (no test_* functions) must not be imported by pytest —
# their module-level checks would run (and sys.exit) during collection.
collect_ignore = [path for path in sorted(_TESTS_DIR.glob("test_*.py")) if not _defines_pytest_tests(path)]


@pytest.fixture
def base_url() -> str:
    """Base URL of the instance under test (ETHOS_TEST_BASE or local default)."""
    return os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")


@pytest.fixture
def token(base_url: str, request) -> str:
    """JWT for the test account; skips when no server/credentials exist."""
    password = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not password:
        pytest.skip("ETHOS_TEST_PASSWORD not set")
    import json
    import urllib.request

    body = json.dumps({"username": os.environ.get("ETHOS_TEST_USER", "marcin"), "password": password}).encode()
    req = urllib.request.Request(
        base_url + "/api/auth/login",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())["token"]
    except Exception as exc:  # noqa: BLE001 — fixture skips on any server issue
        pytest.skip(f"no test instance at {base_url}: {exc}")


@pytest.fixture
def tmp_library(tmp_path: Path) -> Path:
    """Throwaway library/data directory for one test."""
    lib = tmp_path / "library"
    lib.mkdir()
    return lib


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """Generic per-test working directory (used by test_music_export_zip)."""
    return tmp_path


def run_tests_standalone(mod) -> int:
    """Run every ``test_*`` function of a converted module outside pytest.

    Converted scripts keep their ``__main__`` entry point (issue #36): this
    helper provides stand-ins for the shared temp-dir fixtures, prints the
    familiar ``[PASS]``/``[FAIL]`` lines and returns the process exit code.
    """
    import tempfile

    names = sorted(name for name in vars(mod) if name.startswith("test_") and callable(getattr(mod, name)))
    failed: list[str] = []
    passed = 0
    for name in names:
        fn = getattr(mod, name)
        kwargs: dict = {}
        tmp_ctx: tempfile.TemporaryDirectory | None = None
        try:
            params = inspect.signature(fn).parameters
            for pname in params:
                if pname in ("tmp_path", "workdir"):
                    if tmp_ctx is None:
                        tmp_ctx = tempfile.TemporaryDirectory(prefix="ethos-test-")
                    kwargs[pname] = Path(tmp_ctx.name)
                elif pname == "tmp_library":
                    if tmp_ctx is None:
                        tmp_ctx = tempfile.TemporaryDirectory(prefix="ethos-test-")
                    lib = Path(tmp_ctx.name) / "library"
                    lib.mkdir(exist_ok=True)
                    kwargs[pname] = lib
                else:
                    raise TypeError(f"{name}: unsupported fixture parameter {pname!r}")
            result = fn(**kwargs)
            if inspect.isawaitable(result):
                asyncio.run(result)
            passed += 1
            print(f"  [PASS] {name}")
        except Exception as exc:  # noqa: BLE001 — report and keep going
            failed.append(name)
            print(f"  [FAIL] {name} — {exc}")
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()
    print(f"\n{passed}/{len(names)} checks passed")
    return 1 if failed else 0


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """Run unmarked ``async def`` tests without pytest-asyncio.

    The repo has no pytest-asyncio dependency; a handful of already-pytest-shaped
    suites (test_graceful_shutdown, test_pressure_guard, test_video_engine) use
    bare ``async def test_*`` functions. Tests marked for anyio are left to the
    anyio plugin.
    """
    func = pyfuncitem.obj
    if not inspect.iscoroutinefunction(func):
        return None
    if "anyio" in pyfuncitem.keywords:
        return None
    kwargs = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(func(**kwargs))
    return True


@pytest.fixture
def page(base_url: str, token: str):
    """Playwright page pre-authenticated with the test token.

    Skips when Playwright or a browser is unavailable.
    """
    pw = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"no chromium browser: {exc}")
        context = browser.new_context()
        pg = context.new_page()
        pg.goto(base_url, wait_until="domcontentloaded")
        pg.evaluate("(t) => { localStorage.setItem('token', t); }", token)
        yield pg
        context.close()
        browser.close()
