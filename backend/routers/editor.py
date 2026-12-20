"""Code Editor API — /api/editor.

Recent-projects store (JSON under DATA_DIR) + thin HTTP wrappers around the
git porcelain in services/git_service.py (P2-06a split). The service owns every
git operation as a plain function; this router keeps only HTTP concerns: request
models, `~` expansion against the requesting user's home, the recents store and
delegation. Syntax check / project search / definition stay here (follow-up
child of #26 moves them when needed).
"""

import asyncio
import ast
import json
import logging
import os
import pwd
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.services import git_service, path_scope, user_data
from backend.services.git_service import GitError, _git

# Re-exported for tests/test_editor_git_cross_user.py part D, which imports the
# helpers from the router module (the test must pass unchanged).
from backend.services.git_service import _is_repo_root  # noqa: F401

logger = logging.getLogger("ethos-nas.routers.editor")

# Same per-role path scope as the File Manager: the editor reads and writes
# arbitrary absolute paths otherwise (TODO.md P0-06/P0-13).
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

MAX_RECENTS = 12


# ── Recent projects store ───────────────────────────────────────────────────

_LOCK = threading.Lock()


def _load_recents() -> list[dict]:
    data = user_data.user_store("editor.json", version=1).load()
    recents = data.get("recents", []) if isinstance(data, dict) else []
    return [r for r in recents if isinstance(r, dict) and r.get("path")]


def _save_recents(recents: list[dict]) -> None:
    user_data.user_store("editor.json", version=1).save({"version": 1, "recents": recents})


class RecentIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class NewProjectIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    git_init: bool = False


def _expand_request_path(request: Request, path: str) -> str:
    """Expand a leading ``~`` against the *requesting* user's home directory.

    The service runs as the ``ethos-nas`` account, so ``os.path.expanduser``
    alone would resolve ``~/…`` against the service account's HOME (e.g.
    ``~/apps/…`` → ``/home/apps/…``) instead of the browser user's home.
    The JWT payload (attached by the auth middleware) carries the username —
    use its passwd entry. ``~user/…`` forms and unknown users fall back to
    plain ``expanduser``.
    """
    if path == "~" or path.startswith("~/"):
        username = (getattr(request.state, "current_user", None) or {}).get("username")
        if username:
            try:
                path = pwd.getpwnam(username).pw_dir + path[1:]
            except KeyError:
                logger.warning("cannot resolve home for user %r; falling back to service HOME", username)
        else:
            logger.warning("no username in request state; falling back to service HOME for %r", path)
    return path_scope.sanitize(path)


@router.post("/projects/new")
async def create_new_project(request: Request, body: NewProjectIn) -> dict:
    """Create a new project folder (optionally with `git init`) and add it to recents."""
    path = _expand_request_path(request, body.path)
    if not path or path == "/":
        raise HTTPException(status_code=400, detail="Invalid project path")
    if os.path.exists(path):
        raise HTTPException(status_code=409, detail="Path already exists")
    try:
        os.makedirs(path)
    except PermissionError:
        logger.error("New project failed — permission denied for %s", path)
        raise HTTPException(status_code=403, detail="Permission denied") from None
    except OSError as exc:
        logger.error("New project failed for %s: %s", path, exc)
        raise HTTPException(status_code=500, detail=f"Could not create folder: {exc}") from exc

    is_repo = False
    if body.git_init:
        try:
            _git(Path(path), "init")
            is_repo = True
        except GitError as exc:
            # Folder exists; report the git failure in-band instead of failing the request.
            logger.warning("New project created at %s but git init failed: %s", path, exc)

    with _LOCK:
        recents = [r for r in _load_recents() if r["path"] != path]
        recents.insert(
            0,
            {
                "path": path,
                "name": os.path.basename(path.rstrip("/")) or "/",
                "opened_at": datetime.now(UTC).isoformat(),
            },
        )
        recents = recents[:MAX_RECENTS]
        _save_recents(recents)

    logger.info("New project created: %s (git_init=%s, is_repo=%s)", path, body.git_init, is_repo)
    return {"ok": True, "path": path, "name": os.path.basename(path.rstrip("/")) or "/", "is_repo": is_repo}


@router.get("/projects/recent")
async def list_recent_projects() -> dict:
    with _LOCK:
        return {"recents": _load_recents()}


@router.post("/projects/recent")
async def add_recent_project(request: Request, body: RecentIn) -> dict:
    path = _expand_request_path(request, body.path)
    if not os.path.isdir(path):
        raise HTTPException(status_code=400, detail="Not a directory")
    with _LOCK:
        recents = [r for r in _load_recents() if r["path"] != path]
        recents.insert(
            0,
            {
                "path": path,
                "name": os.path.basename(path.rstrip("/")) or "/",
                "opened_at": datetime.now(UTC).isoformat(),
            },
        )
        recents = recents[:MAX_RECENTS]
        _save_recents(recents)
    return {"recents": recents}


@router.delete("/projects/recent")
async def remove_recent_project(path: str = Query(...)) -> dict:
    with _LOCK:
        recents = [r for r in _load_recents() if r["path"] != path]
        _save_recents(recents)
    return {"recents": recents}


# ── Syntax check (Problems panel) ───────────────────────────────────────────
# The editor's PROBLEMS tab reports diagnostics for the *active file*, not
# server log lines (those live in the Logs app → App Events). There is no
# language server on a NAS, so only syntax-level checks run:
#   .py/.pyi      → ast.parse      (in-process, nothing is executed)
#   .json         → json.loads
#   .jsonc/.json5 → json.loads after stripping comments + trailing commas
#   .sh/.bash     → bash -n        (needs bash on the host)
#   .js/.mjs/.cjs → node --check   (needs node on the host)
# Anything else answers checked=false so the UI can say "not checked" instead
# of implying the file is clean.

CHECK_TIMEOUT_S = 5
_CHECK_MAX_CHARS = 5 * 1024 * 1024


class CheckIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    content: str = Field(default="", max_length=_CHECK_MAX_CHARS)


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


@router.post("/check")
async def check_file(body: CheckIn) -> dict:
    """Syntax-check editor content → diagnostics for the bottom panel's PROBLEMS tab."""
    ext = os.path.splitext(body.path)[1].lower()
    language = ext.lstrip(".") or "plaintext"
    checked = True
    try:
        if ext in {".py", ".pyi"}:
            problems = _check_python(body.content)
        elif ext == ".json":
            problems = _check_json(body.content, "json")
        elif ext in {".jsonc", ".json5"}:
            problems = _check_json(_strip_jsonc(body.content), "jsonc")
        elif ext in {".sh", ".bash"}:
            problems = await asyncio.to_thread(_check_with_tool, ["bash", "-n"], ".sh", body.content, "bash")
            checked = problems is not None
            problems = problems or []
        elif ext in {".js", ".mjs", ".cjs"}:
            problems = await asyncio.to_thread(_check_javascript, body.content)
            checked = problems is not None
            problems = problems or []
        else:
            return {"path": body.path, "language": language, "checked": False, "problems": []}
    except Exception as exc:  # a checker bug must never break the editor
        logger.error("syntax check failed: path=%s: %s", body.path, exc, exc_info=True)
        return {
            "path": body.path,
            "language": language,
            "checked": False,
            "problems": [],
            "detail": "syntax check failed",
        }
    return {"path": body.path, "language": language, "checked": checked, "problems": problems}


# ── Git endpoints (thin wrappers around services/git_service.py) ────────────
# Every operation lives in the service as a plain function; these wrappers only
# bind the request models and keep the URL/method/status contracts identical.


class PathsIn(BaseModel):
    repo: str
    paths: list[str] = Field(default_factory=list)


@router.get("/git/status")
async def git_status(repo: str = Query(...)) -> dict:
    return git_service.status(repo)


@router.post("/git/stage")
async def git_stage(body: PathsIn) -> dict:
    return git_service.stage(body.repo, body.paths)


@router.post("/git/unstage")
async def git_unstage(body: PathsIn) -> dict:
    return git_service.unstage(body.repo, body.paths)


class CommitIn(BaseModel):
    repo: str
    message: str | None = Field(default=None, max_length=4096)
    amend: bool = False


@router.post("/git/commit")
async def git_commit(body: CommitIn) -> dict:
    return git_service.commit(body.repo, body.message, body.amend)


@router.get("/git/log")
async def git_log(repo: str = Query(...), limit: int = Query(default=20, ge=1, le=100)) -> dict:
    return git_service.log(repo, limit)


@router.get("/git/diff")
async def git_diff(repo: str = Query(...), path: str = Query(...)) -> dict:
    return git_service.diff(repo, path)


class HunksIn(BaseModel):
    repo: str
    path: str
    hunks: list[int] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)


@router.get("/git/diff-view")
async def git_diff_view(repo: str = Query(...), path: str = Query(...), side: str = Query(default="changes")) -> dict:
    return git_service.diff_view(repo, path, side)


@router.post("/git/stage-hunks")
async def git_stage_hunks(body: HunksIn) -> dict:
    return git_service.stage_hunks(body.repo, body.path, body.hunks, body.total)


@router.post("/git/unstage-hunks")
async def git_unstage_hunks(body: HunksIn) -> dict:
    return git_service.unstage_hunks(body.repo, body.path, body.hunks, body.total)


# ── Project content search ──────────────────────────────────────────────────
#
# VS Code-style "search in files": case-insensitive (or sensitive) substring
# search, optional regex, walking the project tree in a worker thread. Heavy
# build/vendor directories are skipped and only reasonably sized plain-text
# files are read, so a search on a NAS share cannot stall the event loop.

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


def _content_search(
    root: Path, q: str, *, regex: bool, case_sensitive: bool, max_results: int
) -> tuple[list[dict], bool, int]:
    """Search file contents under root; returns (results, truncated, files_scanned)."""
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


@router.get("/search")
async def project_search(
    repo: str = Query(...),
    q: str = Query(..., min_length=1, max_length=200),
    regex: bool = Query(default=False),
    case_sensitive: bool = Query(default=False),
    max_results: int = Query(default=200, ge=1, le=1000),
) -> dict:
    """Search file contents inside a project folder (VS Code-style)."""
    root = git_service.repo_root(repo)
    try:
        results, truncated, files_scanned = await asyncio.to_thread(
            _content_search, root, q, regex=regex, case_sensitive=case_sensitive, max_results=max_results
        )
    except ValueError as exc:
        logger.warning("project search rejected: repo=%s q=%r: %s", root, q, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("project search failed: repo=%s q=%r: %s", root, q, exc)
        raise HTTPException(status_code=500, detail=f"Search failed: {exc}") from exc
    logger.info(
        "project search: repo=%s q=%r → %d hit(s) in %d file(s)%s",
        root,
        q,
        len(results),
        files_scanned,
        " (truncated)" if truncated else "",
    )
    return {"query": q, "results": results, "truncated": truncated, "files_scanned": files_scanned}


# ── Go to Definition ────────────────────────────────────────────────────────
#
# No language server exists on the NAS, so "definition" is resolved with a
# project-wide declaration search: one combined regex finds `namespace` /
# `package` / type / function / constant declarations for the symbol, and the
# hits are ranked (qualified namespace match > type > function > variable,
# then files named after the symbol, then files other than the one we came
# from). This is the same fallback VS Code uses without an LSP — precise
# enough for `using WawaLocal.Infrastructure.Persistence;` → `namespace …`.
#
# A *linter* is not involved: lint/syntax problems are a separate feature
# (POST /api/editor/check + the PROBLEMS panel).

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


class DefinitionIn(BaseModel):
    repo: str = Field(min_length=1, max_length=4096)
    symbol: str = Field(min_length=1, max_length=512)
    # File the jump starts from (only used for ranking), e.g. /home/me/p/Program.cs
    from_path: str | None = Field(default=None, max_length=4096)


@router.post("/definition")
async def find_definition(body: DefinitionIn) -> dict:
    """Resolve a symbol to its declaration in the project (Ctrl+Click / F12)."""
    root = git_service.repo_root(body.repo)
    qualified = re.sub(r"[^\w.$]", "", body.symbol or "").strip(". ")
    if not qualified:
        raise HTTPException(status_code=400, detail="No symbol to resolve")
    name = qualified.rsplit(".", 1)[-1]
    patterns = _definition_patterns(qualified, name)
    combined = "|".join(f"(?P<g{i}>{pat})" for i, (_, pat, _q) in enumerate(patterns))
    try:
        hits, truncated, scanned = await asyncio.to_thread(
            _content_search, root, combined, regex=True, case_sensitive=True, max_results=300
        )
    except ValueError as exc:
        logger.warning("definition: bad pattern for %r: %s", qualified, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("definition search failed: repo=%s symbol=%r: %s", root, qualified, exc)
        raise HTTPException(status_code=500, detail=f"Definition search failed: {exc}") from exc

    from_rel = ""
    if body.from_path:
        try:
            from_rel = os.path.relpath(path_scope.sanitize(body.from_path), root).replace(os.sep, "/")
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


class RepoIn(BaseModel):
    repo: str


@router.post("/git/pull")
async def git_pull(body: RepoIn) -> dict:
    return await git_service.pull(body.repo)


@router.post("/git/push")
async def git_push(body: RepoIn) -> dict:
    return await git_service.push(body.repo)


class CloneIn(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    path: str = Field(min_length=1, max_length=4096)
    branch: str = ""


@router.post("/git/clone")
async def git_clone(request: Request, body: CloneIn) -> dict:
    """Clone a remote repository into a new directory and add it to recents."""
    path = _expand_request_path(request, body.path)
    result = await git_service.clone(body.url, path, body.branch)
    if result.get("ok"):
        with _LOCK:
            recents = [r for r in _load_recents() if r["path"] != path]
            recents.insert(
                0,
                {
                    "path": path,
                    "name": os.path.basename(path.rstrip("/")) or "/",
                    "opened_at": datetime.now(UTC).isoformat(),
                },
            )
            recents = recents[:MAX_RECENTS]
            _save_recents(recents)
    return result


@router.post("/git/fetch")
async def git_fetch(body: RepoIn) -> dict:
    return await git_service.fetch(body.repo)


class BranchIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)
    check_out: bool = False


@router.get("/git/branches")
async def git_branches(repo: str = Query(...)) -> dict:
    return git_service.branches(repo)


@router.post("/git/branch")
async def git_create_branch(body: BranchIn) -> dict:
    return git_service.create_branch(body.repo, body.name, body.check_out)


class CheckoutIn(BaseModel):
    repo: str
    ref: str = Field(min_length=1, max_length=4096)


@router.post("/git/checkout")
async def git_checkout(body: CheckoutIn) -> dict:
    return git_service.checkout(body.repo, body.ref)


class BranchDeleteIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)


@router.post("/git/branch/delete")
async def git_delete_branch(body: BranchDeleteIn) -> dict:
    return git_service.delete_branch(body.repo, body.name)


class BranchRenameIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)
    new_name: str = Field(min_length=1, max_length=255)


@router.post("/git/branch/rename")
async def git_rename_branch(body: BranchRenameIn) -> dict:
    return git_service.rename_branch(body.repo, body.name, body.new_name)


class RemoteIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=2048)


@router.get("/git/remotes")
async def git_remotes(repo: str = Query(...)) -> dict:
    return git_service.remotes(repo)


@router.post("/git/remote/add")
async def git_remote_add(body: RemoteIn) -> dict:
    return git_service.remote_add(body.repo, body.name, body.url)


class RemoteNameIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=64)


@router.post("/git/remote/remove")
async def git_remote_remove(body: RemoteNameIn) -> dict:
    return git_service.remote_remove(body.repo, body.name)


@router.post("/git/remote/set-url")
async def git_remote_set_url(body: RemoteIn) -> dict:
    return git_service.remote_set_url(body.repo, body.name, body.url)


class UpstreamIn(BaseModel):
    repo: str
    remote: str = Field(min_length=1, max_length=64)
    branch: str = ""


@router.post("/git/upstream")
async def git_set_upstream(body: UpstreamIn) -> dict:
    return git_service.set_upstream(body.repo, body.remote, body.branch)


class StashIn(BaseModel):
    repo: str
    message: str = ""
    include_untracked: bool = False


class StashRefIn(BaseModel):
    repo: str
    index: int = Field(ge=0, le=100000)


@router.get("/git/stash")
async def git_stash_list(repo: str = Query(...)) -> dict:
    return git_service.stash_list(repo)


@router.post("/git/stash")
async def git_stash_push(body: StashIn) -> dict:
    return git_service.stash_push(body.repo, body.message, body.include_untracked)


@router.post("/git/stash/apply")
async def git_stash_apply(body: StashRefIn) -> dict:
    return git_service.stash_apply(body.repo, body.index)


@router.post("/git/stash/pop")
async def git_stash_pop(body: StashRefIn) -> dict:
    return git_service.stash_pop(body.repo, body.index)


@router.post("/git/stash/drop")
async def git_stash_drop(body: StashRefIn) -> dict:
    return git_service.stash_drop(body.repo, body.index)


@router.post("/git/stash/clear")
async def git_stash_clear(body: RepoIn) -> dict:
    return git_service.stash_clear(body.repo)


@router.post("/git/discard")
async def git_discard(body: PathsIn) -> dict:
    return git_service.discard(body.repo, body.paths)


class MergeIn(BaseModel):
    repo: str
    branch: str = Field(min_length=1, max_length=4096)


@router.post("/git/merge")
async def git_merge(body: MergeIn) -> dict:
    return await git_service.merge(body.repo, body.branch)


@router.post("/git/merge/abort")
async def git_merge_abort(body: RepoIn) -> dict:
    return await git_service.merge_abort(body.repo)


class RebaseIn(BaseModel):
    repo: str
    onto: str = Field(min_length=1, max_length=4096)


@router.post("/git/rebase")
async def git_rebase(body: RebaseIn) -> dict:
    return await git_service.rebase(body.repo, body.onto)


@router.post("/git/rebase/abort")
async def git_rebase_abort(body: RepoIn) -> dict:
    return await git_service.rebase_abort(body.repo)
