"""CSP-safe replacements for Playwright's string-based ``wait_for_function``.

The SPA sends ``Content-Security-Policy: script-src 'self' 'unsafe-inline'
blob:`` (no ``unsafe-eval``). Playwright's ``page.wait_for_function("string")``
compiles the expression with ``eval`` and Chromium rejects it:

    EvalError: Evaluating a string as JavaScript violates the following
    Content Security Policy directive ... 'unsafe-eval' is not an allowed
    source of script

``page.evaluate`` uses the DevTools protocol and is not subject to that check,
so poll it from Python instead.
"""

import time


def wait_for_js(page, expression: str, timeout: float = 5000) -> None:
    """Poll ``page.evaluate(expression)`` until truthy or ``timeout`` ms elapse.

    Raises ``AssertionError`` with the last evaluation error, mirroring
    ``Page.wait_for_function`` timeout semantics.
    """
    deadline = time.time() + timeout / 1000.0
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            if page.evaluate(expression):
                return
        except Exception as exc:  # navigation/render race — retry until deadline
            last_error = exc
        page.wait_for_timeout(100)
    detail = f": {last_error}" if last_error else ""
    raise AssertionError(f"wait_for_js timed out after {timeout}ms for {expression!r}{detail}")
