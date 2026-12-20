"""EthOS NAS — project content search + go-to-definition service (P2-06b, #208).

VS Code-style "search in files": case-insensitive (or sensitive) substring
search, optional regex, walking the project tree. Heavy build/vendor directories
are skipped and only reasonably sized plain-text files are read, so a search on
a NAS share cannot stall the event loop.

"Go to definition" has no language server on the NAS, so it is resolved with a
project-wide declaration search: one combined regex finds `namespace` /
`package` / type / function / constant declarations for the symbol, and the
hits are ranked (qualified namespace match > type > function > variable, then
files named after the symbol, then files other than the one we came from). This
is the same fallback VS Code uses without an LSP — precise enough for
``using WawaLocal.Infrastructure.Persistence;`` → ``namespace …``.

A *linter* is not involved: lint/syntax problems are a separate feature
(``syntax_check_service`` + POST /api/editor/check). Extracted from
``routers/editor.py``; every public function here is synchronous and blocking —
event-loop callers must wrap them in ``asyncio.to_thread``.
"""

import logging
import os
import re
from pathlib import Path

from backend.services import path_scope

logger = logging.getLogger("ethos-nas.services.code_search_service")

SEARCH_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    ".cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".gradle",
    ".idea",
    ".vscode",
    "vendor",
    "coverage",
    ".parcel-cache",
}
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_SEARCH_FILES = 5000
MAX_RESULT_LINE_CHARS = 400


def content_search(
    root: Path, q: str, *, regex: bool, case_sensitive: bool, max_results: int
) -> tuple[list[dict], bool, int]:
    """Search file contents under root; returns (results, truncated, files_scanned).

    Raises ``ValueError`` for an invalid regex and propagates ``OSError``.
    """
    # Both names exist on every path: pyright cannot correlate `regex` with the
    # branch that assigns them, and an unbound local would be a crash here.
    pattern = None
    needle = ""
    if regex:
        try:
            pattern = re.compile(q, 0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression: {exc}") from exc
    else:
        needle = q if case_sensitive else q.lower()

    results: list[dict] = []
    truncated = False
    files_scanned = 0
    stop = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SEARCH_SKIP_DIRS and not d.startswith(".git"))
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError as exc:
                logger.warning("project search: cannot stat %s: %s", full, exc)
                continue
            if not os.path.isfile(full) or st.st_size > MAX_SEARCH_FILE_BYTES:
                continue
            files_scanned += 1
            if files_scanned > MAX_SEARCH_FILES:
                truncated = stop = True
                break
            try:
                with open(full, "rb") as fh:
                    data = fh.read(MAX_SEARCH_FILE_BYTES)
            except OSError as exc:
                logger.warning("project search: cannot read %s: %s", full, exc)
                continue
            if b"\x00" in data[:8192]:
                continue  # binary — not text
            text = data.decode("utf-8", errors="replace")
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            for lineno, line in enumerate(text.splitlines(), 1):
                if regex:
                    match = pattern.search(line) if pattern else None
                    if not match:
                        continue
                    column = match.start() + 1
                else:
                    haystack = line if case_sensitive else line.lower()
                    pos = haystack.find(needle)
                    if pos < 0:
                        continue
                    column = pos + 1
                results.append({"path": rel, "line": lineno, "column": column, "text": line[:MAX_RESULT_LINE_CHARS]})
                if len(results) >= max_results:
                    truncated = stop = True
                    break
            if stop:
                break
        if stop:
            break
    return results, truncated, files_scanned


DEFINITION_KIND_RANK = {"namespace": 0, "package": 0, "type": 1, "function": 2, "variable": 3}


def _definition_patterns(qualified: str, name: str) -> list[tuple[str, str, bool]]:
    """(kind, regex, matched_full_qualified_name) — most specific first."""
    q, n = re.escape(qualified), re.escape(name)
    return [
        ("namespace", rf"\bnamespace\s+{q}\b", True),
        ("namespace", rf"\bpackage\s+{q}\b", True),
        ("namespace", rf"\b(?:namespace|package)\s+{n}\b", False),
        ("type", rf"\b(?:class|interface|struct|enum|record|trait|protocol|object|module)\s+{n}\b", False),
        ("type", rf"\btype\s+{n}\b", False),
        ("function", rf"\b(?:def|function|func|fn|fun|sub)\s+{n}\b", False),
        ("variable", rf"\b(?:const|let|var|val|readonly|final)\s+{n}\b", False),
    ]


def _definition_kind(line: str, patterns: list[tuple[str, str, bool]]) -> tuple[str, bool] | None:
    for kind, pattern, qualified in patterns:
        if re.search(pattern, line):
            return kind, qualified
    return None


def find_definition(root: Path, symbol: str, from_path: str | None) -> dict:
    """Resolve *symbol* to its declaration under *root* (Ctrl+Click / F12).

    Blocking; event-loop callers wrap in ``asyncio.to_thread``. Raises
    ``ValueError`` when the symbol/pattern is unusable and propagates
    ``OSError`` — the router maps those to 400/500.
    """
    qualified = re.sub(r"[^\w.$]", "", symbol or "").strip(". ")
    if not qualified:
        raise ValueError("No symbol to resolve")
    name = qualified.rsplit(".", 1)[-1]
    patterns = _definition_patterns(qualified, name)
    combined = "|".join(f"(?P<g{i}>{pat})" for i, (_, pat, _q) in enumerate(patterns))
    hits, truncated, scanned = content_search(root, combined, regex=True, case_sensitive=True, max_results=300)

    from_rel = ""
    if from_path:
        try:
            from_rel = os.path.relpath(path_scope.sanitize(from_path), root).replace(os.sep, "/")
        except (ValueError, OSError):
            from_rel = ""

    name_l = name.lower()
    ranked: list[tuple[int, dict]] = []
    for hit in hits:
        kind = _definition_kind(hit["text"], patterns)
        if not kind:
            continue
        kind_name, full_name = kind
        score = DEFINITION_KIND_RANK.get(kind_name, 9) + (0 if full_name else 1)
        stem = os.path.splitext(os.path.basename(hit["path"]))[0].lower()
        if stem == name_l:
            score -= 3
        elif name_l in hit["path"].lower():
            score -= 1
        if hit["path"] == from_rel:
            score += 1  # prefer the declaration elsewhere over a local mention
        ranked.append((score, {**hit, "kind": kind_name}))
    ranked.sort(key=lambda t: (t[0], t[1]["path"], t[1]["line"]))

    candidates = [h for _s, h in ranked[:10]]
    if not candidates:
        logger.info("definition: %r not found in %s (%d file(s) scanned)", qualified, root, scanned)
        return {"found": False, "symbol": qualified, "candidates": [], "truncated": truncated, "files_scanned": scanned}
    best = candidates[0]
    logger.info("definition: %r → %s:%d (%s)", qualified, best["path"], best["line"], best["kind"])
    return {
        "found": True,
        "symbol": qualified,
        "path": best["path"],
        "line": best["line"],
        "column": best["column"],
        "kind": best["kind"],
        "candidates": candidates,
        "truncated": truncated,
        "files_scanned": scanned,
    }
