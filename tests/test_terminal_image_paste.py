#!/usr/bin/env python3
"""EthOS NAS — clipboard image paste in the terminals (regression guard).

The terminals sell "paste a screenshot, get its path" (spec: docs/terminal.md,
docs/terminal-pwa.md). That only works when the `paste` listener runs in the
**capture** phase: xterm.js registers its own handler on the helper textarea and
that handler calls `ev.stopPropagation()` (`handlePasteEvent`), so a bubbling
listener on the terminal container is dead code while the terminal has focus —
which is exactly when a user pastes.

This test pins that invariant in the pure-frontend sense (source shape) and
covers the backend helper that writes the uploaded image.

Run standalone:  .venv/bin/python tests/test_terminal_image_paste.py
Or via the suite: ETHOS_TEST_PASSWORD=*** .venv/bin/python run_tests.py --filter image_paste
"""

import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-paste-test-"))

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.routers import terminal as term  # noqa: E402

CLIENTS = {
    "desktop": ROOT / "frontend" / "static" / "apps" / "terminal.js",
    "pwa": ROOT / "frontend" / "static" / "terminal" / "terminal.js",
}

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000154a24f5f0000000049454e44ae426082"
)


def _listener_args(src: str) -> list[str]:
    """Return the trailing argument of every `addEventListener('paste', …)` call.

    Walks the callback body by brace depth (the first `)` after the callback's
    closing `}` ends the call), so nested calls in the body do not confuse it.
    """
    out = []
    for m in re.finditer(r"addEventListener\(\s*'paste'\s*,", src):
        i = src.find("{", m.end())
        if i < 0:
            out.append("<no-callback>")
            continue
        depth = 0
        while i < len(src):
            if src[i] == "{":
                depth += 1
            elif src[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        close = src.find(")", i)
        tail = src[i + 1 : close].strip().lstrip(",").strip()
        out.append(tail)
    return out


def test_paste_listeners_use_capture_phase():
    for name, path in CLIENTS.items():
        src = path.read_text(encoding="utf-8")
        args = _listener_args(src)
        assert args, f"{name}: no 'paste' listener found in {path}"
        for arg in args:
            assert arg == "true", (
                f"{name}: paste listener in {path} must use the capture phase "
                f"(true), got {arg!r} — xterm's handlePasteEvent calls "
                f"stopPropagation(), so a bubbling listener never fires"
            )


def test_paste_handlers_upload_images_only():
    for name, path in CLIENTS.items():
        src = path.read_text(encoding="utf-8")
        assert "image/" in src, f"{name}: no image MIME check"
        assert "/api/terminal/paste-image" in src, f"{name}: no upload call"
        # The old `hasText` short-circuit skipped the image whenever the
        # clipboard also carried text (screenshots from some apps do that).
        assert not re.search(r"hasText\s*\)\s*return", src), (
            f"{name}: the image paste must not bail out on text in the clipboard"
        )


def test_write_paste_image_creates_unique_files():
    with tempfile.TemporaryDirectory() as tmp:
        p1 = term._write_paste_image(tmp, ".png", PNG)
        p2 = term._write_paste_image(tmp, ".png", PNG)
        assert p1 != p2, "paste-image must not overwrite an earlier pasted file"
        for path in (p1, p2):
            assert os.path.dirname(path) == tmp
            assert path.endswith(".png")
            assert Path(path).read_bytes() == PNG


def test_unique_paste_name_is_server_generated():
    with tempfile.TemporaryDirectory() as tmp:
        # `ext` is the bare extension (the helper adds the dot itself).
        name = term._unique_paste_name(tmp, "png")
        assert name.startswith("pasted-") and name.endswith(".png"), name
        assert "/" not in name and ".." not in name
        # A second call in the same second must not reuse the name.
        Path(tmp, name).write_bytes(b"x")
        other = term._unique_paste_name(tmp, "png")
        assert other != name, "paste names must stay unique within the same second"


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
