"""Bounded polling helpers for tests that talk to a slow/loaded QA VM.

Timeouts alone turn a temporarily busy VM (PAM login 20 s+, API restart) into
flaky failures. Poll instead of failing on the first timeout, but keep a hard
deadline so a genuinely wedged guest still fails the test.
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

POLL_SECONDS = float(os.environ.get("ETHOS_TEST_POLL_SECONDS", "5"))
READY_TIMEOUT = float(os.environ.get("ETHOS_TEST_READY_TIMEOUT", "300"))


def wait_api(base: str, *, timeout: float | None = None, interval: float | None = None) -> bool:
    """Poll GET /api/system/status until it answers 401/200 or deadline expires."""
    timeout = READY_TIMEOUT if timeout is None else timeout
    interval = POLL_SECONDS if interval is None else interval
    url = base.rstrip("/") + "/api/system/status"
    deadline = time.monotonic() + timeout
    last: Any = "no response"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:  # nosec B310 — test URL
                if resp.status in (200, 401):
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code in (200, 401):
                return True
            last = f"HTTP {exc.code}"
        except Exception as exc:  # network error / timeout — keep polling
            last = exc
        remaining = deadline - time.monotonic()
        if remaining <= 5:
            print(f"  [wait] API at {base} still not ready after {timeout:.0f}s ({last})")
            return False
        delay = min(interval, remaining)
        print(f"  [wait] API at {base} not ready ({last}); retrying in {delay:.0f}s")
        time.sleep(delay)


def retry_call(
    fn: Callable[[], Any],
    *,
    timeout: float | None = None,
    interval: float | None = None,
) -> Any:
    """Call fn; on transient network/timeout errors poll every `interval` until deadline."""
    timeout = READY_TIMEOUT if timeout is None else timeout
    interval = POLL_SECONDS if interval is None else interval
    deadline = time.monotonic() + timeout
    while True:
        try:
            return fn()
        except urllib.error.HTTPError:
            raise
        except (TimeoutError, ConnectionError, OSError, urllib.error.URLError) as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 5:
                raise
            delay = min(interval, remaining)
            print(f"  [wait] request failed ({exc}); retrying in {delay:.0f}s")
            time.sleep(delay)
