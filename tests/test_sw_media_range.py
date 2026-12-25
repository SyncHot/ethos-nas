#!/usr/bin/env python3
"""Regression guard for the service-worker offline-media Range parser (#496).

`serveMedia()` in `frontend/sw.js` answers `<video>`/`<audio>` range requests
from the cached Blob. The RFC 7233 suffix form `bytes=-N` means the LAST N
bytes; an earlier revision treated it as the FIRST N bytes (start=0), so
players probing "give me the tail" received the head of the file.

The parser lives in `parseByteRange()` and is a pure function, so this test
extracts it from sw.js and exercises it under node — no browser or server
needed. Skips gracefully when node is not on PATH.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SW_JS = ROOT / "frontend" / "sw.js"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _extract_parser(sw_js: str) -> str:
    """Pull the `parseByteRange` function source out of sw.js verbatim."""
    start = sw_js.index("function parseByteRange(")
    depth = 0
    for i in range(start, len(sw_js)):
        ch = sw_js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return sw_js[start : i + 1]
    raise AssertionError("unbalanced braces in parseByteRange")


def main() -> int:
    sw_js = SW_JS.read_text(encoding="utf-8")

    # Static guard: serveMedia must delegate to the parser, not re-parse inline.
    check(
        "serveMedia delegates to parseByteRange",
        "parseByteRange(range, size)" in sw_js,
    )
    check(
        "no legacy inline range parsing left in serveMedia",
        not re.search(r"let start = match && match\[1\]", sw_js),
    )

    node = shutil.which("node")
    if not node:
        check("node available", False, "node not on PATH — skipping runtime checks")
        return 1 if any(not ok for _, ok, _ in RESULTS) else 0

    parser_src = _extract_parser(sw_js)
    script = f"""
{parser_src}
const cases = [
    // [header, size, expected {{start,end}} or null]
    ["bytes=-500", 1000, {{ start: 500, end: 999 }}],   // #496: suffix = LAST N bytes
    ["bytes=-500", 300,  {{ start: 0, end: 299 }}],     // suffix clamped to whole file
    ["bytes=-1", 1000,   {{ start: 999, end: 999 }}],   // last byte only
    ["bytes=0-", 1000,   {{ start: 0, end: 999 }}],     // open-ended from 0
    ["bytes=500-", 1000, {{ start: 500, end: 999 }}],   // open-ended resume
    ["bytes=200-499", 1000, {{ start: 200, end: 499 }}],// explicit range
    ["bytes=800-1200", 1000, {{ start: 800, end: 999 }}], // end clamped to size-1
    ["bytes=999-", 1000, {{ start: 999, end: 999 }}],   // last byte via open range
    ["bytes=1000-", 1000, null],                        // unsatisfiable → 416
    ["bytes=-", 1000, null],                            // malformed → 416
    ["items=abc-def", 1000, null],                      // wrong unit → 416
    ["", 1000, null],                                   // empty header → 416
    [null, 1000, null],                                 // missing header → 416
    ["bytes=0-0", 0, null],                             // empty cache entry → 416
];
const bad = [];
for (const [header, size, want] of cases) {{
    const got = parseByteRange(header, size);
    if (JSON.stringify(got) !== JSON.stringify(want)) {{
        bad.push(`parseByteRange(${{JSON.stringify(header)}}, ${{size}}) = ${{JSON.stringify(got)}} != ${{JSON.stringify(want)}}`);
    }}
}}
console.log(JSON.stringify({{ bad }}));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        check("parseByteRange runtime", False, proc.stderr.strip()[:300])
        return 1
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    check(
        "suffix/open/explicit/unsatisfiable ranges all parse per RFC 7233",
        not out["bad"],
        "; ".join(out["bad"]),
    )

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
