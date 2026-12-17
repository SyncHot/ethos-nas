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
import time
from pathlib import Path

os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-paste-test-"))

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.routers import terminal as term  # noqa: E402

CLIENTS = {
    "desktop": ROOT / "frontend" / "static" / "apps" / "terminal.js",
    "pwa": ROOT / "frontend" / "static" / "terminal" / "terminal.js",
}
# Since ticket #74 the clients delegate to ONE shared helper (capture-phase
# paste listener, multi-image upload, POSIX quoting, drag & drop, progress).
HELPER = ROOT / "frontend" / "static" / "core" / "terminal-paste-image.js"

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


def test_clients_delegate_to_shared_helper():
    for name, path in CLIENTS.items():
        src = path.read_text(encoding="utf-8")
        assert "attachImagePaste" in src, f"{name}: must attach the shared image-paste helper"
        assert "core/terminal-paste-image.js" in src, f"{name}: helper import missing"


def test_paste_listeners_use_capture_phase():
    # The only `paste` listener lives in the shared helper now (see above).
    src = HELPER.read_text(encoding="utf-8")
    args = _listener_args(src)
    assert args, f"no 'paste' listener found in {HELPER}"
    for arg in args:
        assert arg == "true", (
            f"the paste listener in {HELPER} must use the capture phase "
            f"(true), got {arg!r} — xterm's handlePasteEvent calls "
            f"stopPropagation(), so a bubbling listener never fires"
        )


def test_helper_uploads_images_only():
    src = HELPER.read_text(encoding="utf-8")
    assert "image/" in src, "helper: no image MIME check"
    assert "/api/terminal/paste-image" in src, "helper: no upload call"
    # The old `hasText` short-circuit skipped the image whenever the
    # clipboard also carried text (screenshots from some apps do that).
    assert not re.search(r"hasText\s*\)\s*return", src), (
        "helper: the image paste must not bail out on text in the clipboard"
    )


def test_helper_supports_multi_image_drop_and_quoting():
    src = HELPER.read_text(encoding="utf-8")
    # All images in the clipboard are uploaded (filter over files, not .find).
    assert ".filter((f)" in src, "helper: must collect EVERY image, not just the first"
    # Drag & drop of image files (ticket #74 AC).
    assert re.search(r"addEventListener\(\s*'dragover'", src), "helper: no dragover listener"
    assert re.search(r"addEventListener\(\s*'drop'", src), "helper: no drop listener"
    # Paths with spaces are quoted before insertion; several images become
    # several quoted paths.
    assert "export function quoteShellPath" in src, "helper: no quoteShellPath export"
    assert ".map(quoteShellPath).join(' ')" in src, "helper: must insert every quoted path"
    # Bigger batches report through core/progress.js — never a bespoke UI.
    assert "startTask" in src and "core/progress.js" in src.replace("'./progress.js'", "core/progress.js")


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


def test_sweep_pastes_removes_only_old_entries():
    with tempfile.TemporaryDirectory() as tmp:
        old_path = term._write_paste_image(tmp, "png", PNG)
        new_path = term._write_paste_image(tmp, "png", PNG)
        now = time.time()
        store = term._pastes_store()
        store.save([
            {"path": old_path, "created": now - term._PASTE_TTL_S - 60, "container": None},
            {"path": new_path, "created": now, "container": None},
        ])
        removed = term.sweep_pastes(now=now)
        assert removed == 1, f"sweep must remove exactly the stale entry, got {removed}"
        assert not os.path.exists(old_path), "stale pasted-* file must be deleted"
        assert os.path.exists(new_path), "fresh pasted-* file must survive"
        entries = store.load()
        assert [e["path"] for e in entries] == [new_path], "registry must drop swept entries"


def test_remove_paste_file_never_touches_other_names():
    with tempfile.TemporaryDirectory() as tmp:
        keep = Path(tmp, "important.png")
        keep.write_bytes(b"x")
        term._remove_paste_file({"path": str(keep), "container": None})
        assert keep.exists(), "cleanup must only ever remove server-generated pasted-* names"


def test_record_paste_trims_registry_and_deletes_overflow():
    old_keep = term._PASTE_REGISTRY_KEEP
    store = term._pastes_store()
    try:
        term._PASTE_REGISTRY_KEEP = 3
        with tempfile.TemporaryDirectory() as tmp:
            paths = [term._write_paste_image(tmp, "png", PNG) for _ in range(4)]
            store.save([])
            for p in paths:
                term.record_paste(p)
            entries = store.load()
            assert len(entries) == 3, "registry must stay capped"
            assert not os.path.exists(paths[0]), "overflow (oldest) file must be deleted"
            assert all(os.path.exists(p) for p in paths[1:]), "kept files must survive"
    finally:
        term._PASTE_REGISTRY_KEEP = old_keep
        store.save([])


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
