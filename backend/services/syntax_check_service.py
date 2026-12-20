"""EthOS NAS — editor syntax-check service (P2-06b split of #26/#208).

The editor's PROBLEMS tab reports diagnostics for the *active file*, not
server log lines (those live in the Logs app → App Events). There is no
language server on a NAS, so only syntax-level checks run:

  .py/.pyi      → ast.parse      (in-process, nothing is executed)
  .json         → json.loads
  .jsonc/.json5 → json.loads after stripping comments + trailing commas
  .sh/.bash     → bash -n        (needs bash on the host)
  .js/.mjs/.cjs → node --check   (needs node on the host)

Anything else answers checked=false so the UI can say "not checked" instead
of implying the file is clean. Extracted from ``routers/editor.py`` so the
router keeps only HTTP concerns; ``check_content`` is synchronous and blocking
— callers on the event loop must wrap it in ``asyncio.to_thread``.
"""

import ast
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger("ethos-nas.services.syntax_check_service")

CHECK_TIMEOUT_S = 5
CHECK_MAX_CHARS = 5 * 1024 * 1024


def _problem(severity: str, line, col, message: str, source: str) -> dict:
    def _int(value, default: int) -> int:
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default

    return {
        "severity": severity,
        "line": _int(line, 1),
        "col": _int(col, 1),
        "message": (message or "syntax error").strip()[:500],
        "source": source,
    }


def _check_python(text: str) -> list[dict]:
    try:
        ast.parse(text)
    except SyntaxError as exc:
        return [_problem("error", exc.lineno, exc.offset, exc.msg, "python")]
    except ValueError as exc:  # e.g. null bytes in the source
        return [_problem("error", 1, 1, str(exc), "python")]
    return []


def _strip_jsonc(text: str) -> str:
    """Blank out // and /* */ comments (string-aware), then drop trailing commas."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.extend((" ", " "))
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            if i < n:
                out.extend((" ", " "))
                i += 2
            continue
        out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _check_json(text: str, source: str) -> list[dict]:
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return [_problem("error", exc.lineno, exc.colno, exc.msg, source)]
    return []


def _parse_tool_error(output: str, source: str) -> list[dict]:
    """Turn `bash -n` / `node --check` stderr into a single diagnostic."""
    text = (output or "").strip()
    if not text:
        return [_problem("error", 1, 1, "syntax check failed", source)]
    first = text.splitlines()[0]
    if source == "bash":
        m = re.search(r": line (\d+): (.*)", text)
        if m:
            return [_problem("error", m.group(1), 1, m.group(2), source)]
        return [_problem("error", 1, 1, first, source)]
    # node --check: "<file>:<line>" then the source line, caret, "SyntaxError: …"
    line = 1
    m = re.search(r":(\d+)\s*$", first) or re.search(r":(\d+)\b", text)
    if m:
        line = m.group(1)
    msg = next((ln for ln in text.splitlines() if ln.lstrip().startswith(("SyntaxError", "Error"))), first)
    return [_problem("error", line, 1, msg, source)]


def _check_with_tool(cmd: list[str], suffix: str, text: str, source: str) -> list[dict] | None:
    """Run an external syntax checker on a temp copy of *text*.

    Returns None when the tool is not installed (nothing was checked) so the
    caller can report checked=false rather than "no problems".
    """
    if not shutil.which(cmd[0]):
        return None
    tmp = Path(tempfile.mkdtemp(prefix="ethos-check-"))
    try:
        target = tmp / f"check{suffix}"
        try:
            target.write_text(text, encoding="utf-8")
        except OSError as exc:
            logger.warning("syntax check: cannot write temp file: %s", exc)
            return None
        try:
            proc = subprocess.run(
                [*cmd, str(target)], capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("syntax check (%s) failed to run: %s", source, exc)
            return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if proc.returncode == 0:
        return []
    return _parse_tool_error(proc.stderr or proc.stdout, source)


def _check_javascript(text: str) -> list[dict] | None:
    # node interprets .mjs as ESM and .cjs as CommonJS; pick by top-level syntax.
    esm = re.search(r"^\s*(?:import|export)\b", text, re.MULTILINE) is not None
    return _check_with_tool(["node", "--check"], ".mjs" if esm else ".cjs", text, "node")


def check_content(path: str, content: str) -> dict:
    """Syntax-check editor content → diagnostics for the PROBLEMS tab.

    Blocking (may run external tools); event-loop callers wrap in
    ``asyncio.to_thread``. A checker bug must never break the editor, so any
    unexpected exception degrades to ``checked=false`` with a detail note.
    """
    ext = os.path.splitext(path)[1].lower()
    language = ext.lstrip(".") or "plaintext"
    checked = True
    try:
        if ext in {".py", ".pyi"}:
            problems = _check_python(content)
        elif ext == ".json":
            problems = _check_json(content, "json")
        elif ext in {".jsonc", ".json5"}:
            problems = _check_json(_strip_jsonc(content), "jsonc")
        elif ext in {".sh", ".bash"}:
            problems = _check_with_tool(["bash", "-n"], ".sh", content, "bash")
            checked = problems is not None
            problems = problems or []
        elif ext in {".js", ".mjs", ".cjs"}:
            problems = _check_javascript(content)
            checked = problems is not None
            problems = problems or []
        else:
            return {"path": path, "language": language, "checked": False, "problems": []}
    except Exception as exc:  # a checker bug must never break the editor
        logger.error("syntax check failed: path=%s: %s", path, exc, exc_info=True)
        return {
            "path": path,
            "language": language,
            "checked": False,
            "problems": [],
            "detail": "syntax check failed",
        }
    return {"path": path, "language": language, "checked": checked, "problems": problems}
