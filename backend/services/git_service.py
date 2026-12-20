"""Git porcelain for the Code Editor (P2-06a split of routers/editor.py).

Every git operation the editor exposes lives here as a plain function taking
plain args (`repo: str`, paths, message…) so it is callable without HTTP and
directly testable (tests/test_git_service.py). The router keeps only HTTP
concerns: request models, `~` expansion, the recents store and thin delegation.

Git runs as subprocess argument lists only (never shell=True), with cwd set to
the repo root and a hard timeout. All user-supplied paths are realpath-checked
against the repo root and passed after `--` so they can never be parsed as
options.

Services may raise ``fastapi.HTTPException`` directly (established precedent:
compose_service.py) — that keeps the status-code contracts byte-identical with
minimal router code.
"""

import asyncio
import contextlib
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, Field

from backend.config import settings
from backend.services import path_scope

logger = logging.getLogger("ethos-nas.services.git_service")

GIT_TIMEOUT_S = 15

# git >= 2.35.3 refuses to run in a repository whose owner differs from the
# effective uid ("detected dubious ownership"). The service user legitimately
# manages user-owned repos (group-writable trees), so trust every repo it can
# access; real access stays governed by POSIX permissions. See
# docs/editor-git-cross-user.md (T-0011/T-0014).
GIT_TRUST_ARGS = ["-c", "safe.directory=*"]
_GIT_GLOBAL_CONFIG: str | None = None


def _git_env() -> dict:
    """Env for git subprocesses: safe.directory via a global-config file.

    The `-c safe.directory=*` flag above only covers the repository git is
    invoked in — when push/pull opens a *remote* repository (e.g. a local bare
    remote owned by the login user), git re-runs the ownership check there and
    ignores command-line safe.directory, failing with "detected dubious
    ownership ... and the repository exists". safe.directory in a global
    config file is respected for both sides, and this works even though the
    service user has no $HOME. The file lives under DATA_DIR (service-owned).
    """
    global _GIT_GLOBAL_CONFIG
    env = dict(os.environ)
    if _GIT_GLOBAL_CONFIG is None:
        try:
            path = settings.DATA_DIR / "git" / "global-gitconfig"
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("[safe]\ndirectory = *\n")
            _GIT_GLOBAL_CONFIG = str(path)
        except OSError as exc:
            logger.warning("could not prepare git global config: %s", exc)
    if _GIT_GLOBAL_CONFIG:
        env["GIT_CONFIG_GLOBAL"] = _GIT_GLOBAL_CONFIG
    return env


class GitError(Exception):
    pass


# ── Core helpers ────────────────────────────────────────────────────────────


def _repo_root(repo: str) -> Path:
    root = Path(path_scope.sanitize(repo))
    if not root.is_dir():
        raise HTTPException(status_code=400, detail="Repo path is not a directory")
    return root


def repo_root(repo: str) -> Path:
    """Public alias of `_repo_root` — shared repo-root validation for the
    non-git editor endpoints (project search / definition) that live in the
    router but resolve their root through the same scope-checked helper."""
    return _repo_root(repo)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(
            ["git", "-c", "advice.detachedHead=false", *GIT_TRUST_ARGS, *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args[:2])}… timed out after {GIT_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise GitError(str(exc)) from exc
    if check and r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout) else f"exit {r.returncode}"
        raise GitError(detail[:300])
    return r


def _repo_toplevel(root: Path) -> str | None:
    """Absolute toplevel of the git work tree containing root, or None.

    git walks up the directory tree, so a folder merely *inside* a parent
    repo also resolves to a toplevel — callers must compare it against root
    to decide whether the folder is its own repository.
    """
    try:
        r = subprocess.run(
            ["git", *GIT_TRUST_ARGS, "rev-parse", "--show-toplevel"],
            env=_git_env(),
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _is_repo_root(root: Path) -> bool:
    """True only when root is itself the top level of a git repository.

    The editor's Git panel is scoped to the opened project folder: an
    enclosing repo must not leak into it (opening ~/apps/compose/x must not
    show or mutate the state of ~/apps).
    """
    toplevel = _repo_toplevel(root)
    if toplevel is None:
        return False
    return os.path.realpath(toplevel) == os.path.realpath(str(root))


def _safe_paths(root: Path, paths: list[str]) -> list[str]:
    """Validate relative repo paths; reject option-like or escaping entries."""
    root_real = os.path.realpath(str(root))
    out = []
    for p in paths:
        if not p or p.startswith(("/", "-")) or "\x00" in p:
            raise HTTPException(status_code=400, detail=f"Invalid path: {p!r}")
        full = os.path.realpath(os.path.join(root_real, p))
        if full != root_real and not full.startswith(root_real + os.sep):
            raise HTTPException(status_code=400, detail=f"Path escapes repo: {p!r}")
        out.append(p)
    return out


_STATUS_CHARS = set("MADRCU?! ")


def _status_payload(root: Path) -> dict:
    toplevel = _repo_toplevel(root)
    is_repo = toplevel is not None and os.path.realpath(toplevel) == os.path.realpath(str(root))
    inside_repo = None if is_repo else toplevel
    branch = None
    ahead = behind = None
    files: list[dict] = []
    if is_repo:
        with contextlib.suppress(GitError):
            branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or None
        try:
            out = _git(root, "rev-list", "--left-right", "--count", "@{u}...HEAD").stdout.split()
            ahead, behind = int(out[0]), int(out[1])
        except (GitError, ValueError, IndexError):
            ahead = behind = None  # no upstream configured
        out = _git(root, "status", "--porcelain=v1", "-z").stdout
        for rec in out.split("\x00"):
            if len(rec) < 4 or rec[0] not in _STATUS_CHARS or rec[1] not in _STATUS_CHARS:
                continue  # skips rename source-name records ("R  new\0old\0")
            files.append({"path": rec[3:], "status": rec[:2]})
        merging = _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0
        rebase_in_progress = _rebase_in_progress(root)
    else:
        merging = False
        rebase_in_progress = False
    return {
        "is_repo": is_repo,
        "inside_repo": inside_repo,
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "merging": merging,
        "rebase_in_progress": rebase_in_progress,
        "files": files,
    }


def _rebase_in_progress(root: Path) -> bool:
    """True while a rebase is stopped (conflict or manual edit).

    git records an active rebase as ``rebase-merge`` (merge backend) or
    ``rebase-apply`` (am backend) inside the git dir; either one means the UI
    must offer "abort rebase" instead of normal operations.
    """
    r = _git(root, "rev-parse", "--absolute-git-dir", check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return False
    git_dir = Path(r.stdout.strip())
    return (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply").is_dir()


# ── Status / stage / commit / log / diff ────────────────────────────────────


def status(repo: str) -> dict:
    """`GET /git/status` — repo state payload for the Git panel."""
    root = _repo_root(repo)
    try:
        return _status_payload(root)
    except GitError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def stage(repo: str, paths: list[str]) -> dict:
    """`POST /git/stage` — `git add -- <paths>`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    paths = _safe_paths(root, paths)
    try:
        _git(root, "add", "--", *paths)
    except GitError as exc:
        logger.error("git stage failed: repo=%s paths=%d: %s", root, len(paths), exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git stage: %d path(s) in %s", len(paths), root)
    return {"ok": True}


def unstage(repo: str, paths: list[str]) -> dict:
    """`POST /git/unstage` — `git restore --staged -- <paths>`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    paths = _safe_paths(root, paths)
    try:
        _git(root, "restore", "--staged", "--", *paths)
    except GitError as exc:
        logger.error("git unstage failed: repo=%s paths=%d: %s", root, len(paths), exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git unstage: %d path(s) in %s", len(paths), root)
    return {"ok": True}


def commit(repo: str, message: str | None = None, amend: bool = False) -> dict:
    """`POST /git/commit` — commit staged changes; ``amend`` replaces HEAD.

    Amend semantics (#190): staged changes are folded into HEAD; when nothing
    is staged a new message is required (message-only reword); when neither is
    present the request is refused — amending a clean tree with no new message
    would only churn the hash. Without a message git recycles HEAD's message.

    Merge semantics (#191): while MERGE_HEAD exists git allows the merge commit
    even with an empty index (e.g. a conflict resolved entirely to HEAD content),
    so the "nothing staged" refusal is waived for in-progress merges.
    """
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    message = (message or "").strip()
    if not amend and not message:
        raise HTTPException(status_code=400, detail="Commit message is required")
    payload = _status_payload(root)
    staged = [f for f in payload["files"] if f["status"][0] in ("M", "A")]
    if amend:
        has_head = _git(root, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0
        if not has_head:
            raise HTTPException(status_code=400, detail="Nothing to amend — the repository has no commits yet")
        if not staged and not message:
            raise HTTPException(
                status_code=400, detail="Nothing to amend — stage files or provide a new commit message"
            )
        args = ["commit", "--amend"]
        if message:
            args += ["-m", message]
        else:
            # No new message → recycle HEAD's message. Without --no-edit git
            # would open $EDITOR (unavailable/non-interactive for the service).
            args.append("--no-edit")
    else:
        # An in-progress merge (MERGE_HEAD) may legitimately have an empty
        # index — git records the merge commit from MERGE_HEAD regardless (#191).
        if not staged and not payload["merging"]:
            raise HTTPException(status_code=400, detail="Nothing staged to commit — stage files first")
        args = ["commit", "-m", message]
    try:
        r = _git(root, *args)
        hash_m = re.search(r"\[[^\s]+ ([0-9a-f]{7,})\]", r.stdout)
        subject = _git(root, "log", "-1", "--pretty=%s").stdout.strip()
        return {"ok": True, "hash": hash_m.group(1) if hash_m else None, "subject": subject}
    except GitError as exc:
        logger.error("git commit failed: repo=%s amend=%s: %s", root, amend, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def log(repo: str, limit: int = 20) -> dict:
    """`GET /git/log` — recent commits (hash/author/date/subject)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        return {"commits": []}
    try:
        out = _git(root, "log", f"-{limit}", "--pretty=format:%h%x1f%an%x1f%aI%x1f%s").stdout
        commits = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                commits.append({"hash": parts[0], "author": parts[1], "date": parts[2], "subject": parts[3]})
    except GitError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"commits": commits}


def diff(repo: str, path: str) -> dict:
    """`GET /git/diff` — unified diff of a single file vs HEAD.

    Untracked files have no HEAD version, so the diff is empty and the
    ``untracked`` flag tells the client to treat every line as added.
    """
    root = _repo_root(repo)
    if not _is_repo_root(root):
        return {"path": path, "diff": "", "untracked": False}
    paths = _safe_paths(root, [path])
    try:
        status_out = _git(root, "status", "--porcelain=v1", "-z", "--", paths[0]).stdout
        untracked = status_out.startswith("??")
        out = _git(root, "diff", "HEAD", "--unified=3", "--", paths[0]).stdout
        return {"path": paths[0], "diff": out, "untracked": untracked}
    except GitError as exc:
        logger.error("git diff failed: repo=%s path=%s: %s", repo, path, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# ── Side-by-side diff view + hunk-level stage/unstage ───────────────────────
#
# The Git Diff app (docs/git-diff-tool.md) shows old|new side by side. "Staged"
# compares HEAD→index and "Changes" compares index→worktree, so hunk actions
# always operate on the index:
#   stage-hunks   = git apply --cached      (selected hunks of index→worktree)
#   unstage-hunks = git apply --cached -R   (selected hunks of HEAD→index)
# The patch is regenerated server-side at apply time, filtered to the requested
# hunks, and piped to git apply via stdin (no shell, no temp files).

MAX_DIFF_VIEW_CHARS = 200_000  # per-side cap for the side-by-side view


def _git_show_bytes(root: Path, spec: str) -> bytes | None:
    """Read a blob by rev-spec ('HEAD:path' or ':path' for the index).

    Returns None when the object does not exist (file absent from that tree).
    Binary capture so NUL-based binary detection stays reliable. The spec is
    built from a _safe_paths-validated relative path (never starts with '-').
    """
    try:
        r = subprocess.run(
            ["git", *GIT_TRUST_ARGS, "show", spec],
            cwd=str(root),
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            env=_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git show failed: {exc}") from exc
    if r.returncode != 0:
        return None
    return r.stdout


def _hunk_count(diff_text: str) -> int:
    return sum(1 for line in diff_text.splitlines() if line.startswith("@@"))


def _filter_hunks(diff_text: str, indices: list[int]) -> str:
    """Keep the file header + only the selected @@ hunk blocks (0-based, in order)."""
    lines = diff_text.splitlines(keepends=True)
    bounds = [i for i, line in enumerate(lines) if line.startswith("@@")]
    if not bounds:
        return ""
    spans = [(bounds[k], bounds[k + 1] if k + 1 < len(bounds) else len(lines)) for k in range(len(bounds))]
    out = list(lines[: bounds[0]])
    for k in dict.fromkeys(indices):
        if 0 <= k < len(spans):
            start, end = spans[k]
            out.extend(lines[start:end])
    return "".join(out)


def _apply_to_index(root: Path, patch: str, reverse: bool) -> tuple[bool, str]:
    """Pipe a unified patch into `git apply --cached` (-R when reverse)."""
    if not patch.strip():
        return False, "empty patch"
    cmd = ["git", *GIT_TRUST_ARGS, "apply", "--cached", "--whitespace=nowarn"]
    if reverse:
        cmd.append("-R")
    try:
        r = subprocess.run(
            cmd, input=patch, cwd=str(root), capture_output=True, text=True, timeout=GIT_TIMEOUT_S, env=_git_env()
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"git apply failed: {exc}"
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout) else f"exit {r.returncode}"
        return False, detail[:300]
    return True, ""


def _diff_view_empty(rel: str, side: str, **flags) -> dict:
    base = {
        "path": rel,
        "side": side,
        "old": "",
        "new": "",
        "unified": "",
        "untracked": False,
        "binary": False,
        "too_large": False,
    }
    base.update(flags)
    return base


def diff_view(repo: str, path: str, side: str = "changes") -> dict:
    """`GET /git/diff-view` — old/new file contents + unified diff.

    side=changes: old=index, new=worktree (unified diff index→worktree)
    side=staged:  old=HEAD,  new=index    (unified diff HEAD→index)
    """
    root = _repo_root(repo)
    if side not in ("changes", "staged"):
        raise HTTPException(status_code=400, detail="side must be 'changes' or 'staged'")
    if not _is_repo_root(root):
        return _diff_view_empty(path, side)
    paths = _safe_paths(root, [path])
    rel = paths[0]
    try:
        status_out = _git(root, "status", "--porcelain=v1", "-z", "--", rel).stdout
        untracked = status_out.startswith("??")
        if side == "changes":
            unified = _git(root, "diff", "--unified=3", "--", rel).stdout
            old_bytes = None if untracked else _git_show_bytes(root, f":{rel}")
            worktree = root / rel
            new_bytes = worktree.read_bytes() if worktree.is_file() else None
        else:
            unified = _git(root, "diff", "--cached", "--unified=3", "--", rel).stdout
            old_bytes = _git_show_bytes(root, f"HEAD:{rel}")
            new_bytes = _git_show_bytes(root, f":{rel}")
    except GitError as exc:
        logger.error("git diff-view failed: repo=%s path=%s side=%s: %s", root, rel, side, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    def _nul(data: bytes | None) -> bool:
        return data is not None and b"\x00" in data[:8192]

    if "Binary files" in unified or _nul(old_bytes) or _nul(new_bytes):
        return _diff_view_empty(rel, side, untracked=untracked, binary=True)

    def _text(data: bytes | None) -> str:
        return "" if data is None else data.decode("utf-8", errors="replace")

    old, new = _text(old_bytes), _text(new_bytes)
    if len(old) > MAX_DIFF_VIEW_CHARS or len(new) > MAX_DIFF_VIEW_CHARS:
        return _diff_view_empty(rel, side, untracked=untracked, too_large=True)
    return {
        "path": rel,
        "side": side,
        "old": old,
        "new": new,
        "unified": unified,
        "untracked": untracked,
        "binary": False,
        "too_large": False,
    }


def stage_hunks(repo: str, path: str, hunks: list[int], total: int = 0) -> dict:
    """`POST /git/stage-hunks` — stage the selected hunks (index→worktree)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    if not hunks:
        raise HTTPException(status_code=400, detail="No hunks selected")
    paths = _safe_paths(root, [path])
    rel = paths[0]
    try:
        status_out = _git(root, "status", "--porcelain=v1", "-z", "--", rel).stdout
        if status_out.startswith("??"):
            # Untracked: no index version exists — staging is always whole-file.
            _git(root, "add", "--", rel)
            logger.info("stage-hunks: added untracked %s in %s", rel, root)
            return {"ok": True, "whole_file": True}
        diff_text = _git(root, "diff", "--unified=3", "--", rel).stdout
    except GitError as exc:
        logger.error("stage-hunks failed: repo=%s path=%s: %s", root, rel, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if total and total != _hunk_count(diff_text):
        raise HTTPException(status_code=409, detail="Changes changed since you opened this diff — refresh and retry")
    ok, err = _apply_to_index(root, _filter_hunks(diff_text, hunks), reverse=False)
    if not ok:
        logger.error("stage-hunks apply failed: repo=%s path=%s: %s", root, rel, err)
        raise HTTPException(
            status_code=400 if err == "empty patch" else 409,
            detail="No unstaged changes to stage" if err == "empty patch" else f"Could not stage hunks: {err}",
        ) from None
    logger.info("stage-hunks: staged hunks %s of %s in %s", hunks, rel, root)
    return {"ok": True, "whole_file": False}


def unstage_hunks(repo: str, path: str, hunks: list[int], total: int = 0) -> dict:
    """`POST /git/unstage-hunks` — unstage selected hunks (reject HEAD→index hunks)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    if not hunks:
        raise HTTPException(status_code=400, detail="No hunks selected")
    paths = _safe_paths(root, [path])
    rel = paths[0]
    try:
        status_out = _git(root, "status", "--porcelain=v1", "-z", "--", rel).stdout
        if status_out.startswith("??"):
            raise HTTPException(status_code=400, detail="File is not staged")
        diff_text = _git(root, "diff", "--cached", "--unified=3", "--", rel).stdout
    except GitError as exc:
        logger.error("unstage-hunks failed: repo=%s path=%s: %s", root, rel, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if total and total != _hunk_count(diff_text):
        raise HTTPException(status_code=409, detail="Changes changed since you opened this diff — refresh and retry")
    ok, err = _apply_to_index(root, _filter_hunks(diff_text, hunks), reverse=True)
    if not ok:
        logger.error("unstage-hunks apply failed: repo=%s path=%s: %s", root, rel, err)
        raise HTTPException(
            status_code=400 if err == "empty patch" else 409,
            detail="No staged changes to unstage" if err == "empty patch" else f"Could not unstage hunks: {err}",
        ) from None
    logger.info("unstage-hunks: unstaged hunks %s of %s in %s", hunks, rel, root)
    return {"ok": True, "whole_file": False}


# ── Network operations (pull / push / fetch / clone) ────────────────────────

NET_TIMEOUT_S = 60
CLONE_TIMEOUT_S = 300
_MERGE_TIMEOUT_S = 120

_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _check_branch_name(root: Path, name: str) -> None:
    """Validate a branch name with git itself (check-ref-format)."""
    if not name or name.startswith("-") or "\x00" in name or "\n" in name or ".." in name:
        raise HTTPException(status_code=400, detail=f"Invalid branch name: {name!r}")
    try:
        r = subprocess.run(
            ["git", *GIT_TRUST_ARGS, "check-ref-format", "--branch", name],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=500, detail=f"check-ref-format failed: {exc}") from exc
    if r.returncode != 0:
        raise HTTPException(status_code=400, detail=f"Invalid branch name: {name!r}")


def _check_remote_name(name: str) -> None:
    if not _REMOTE_NAME_RE.match(name) or name.endswith(".lock") or ".." in name:
        raise HTTPException(status_code=400, detail=f"Invalid remote name: {name!r}")


def check_url(url: str) -> None:
    """Reject empty/option-like remote URLs (400 on invalid)."""
    if not url or "\x00" in url or "\n" in url or "\r" in url:
        raise HTTPException(status_code=400, detail="Invalid remote URL")


async def _git_net(root: Path, args: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Run a long-running git command (network/merge) in a worker thread.

    Keeps the event loop responsive while fetch/merge/clone can take minutes.
    """

    def _run() -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *GIT_TRUST_ARGS, *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
        )

    try:
        return await asyncio.to_thread(_run)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} timed out after {timeout}s") from exc
    except OSError as exc:
        raise GitError(str(exc)) from exc


async def pull(repo: str) -> dict:
    """`POST /git/pull` — network op; runs off the event loop."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        # git pull/fetch talks to the network — running it on the event loop
        # froze every other request in the UI until it finished.
        r = await asyncio.to_thread(
            subprocess.run,
            ["git", *GIT_TRUST_ARGS, "pull"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S * 2,
            env=_git_env(),
        )
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else ""
        return {"ok": r.returncode == 0, "detail": tail[:300]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": f"pull timed out after {GIT_TIMEOUT_S * 2}s"}


async def push(repo: str) -> dict:
    """`POST /git/push` — network op; auto-sets upstream with a single remote."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        r = await asyncio.to_thread(
            subprocess.run,
            ["git", *GIT_TRUST_ARGS, "push"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S * 2,
            env=_git_env(),
        )
        if r.returncode != 0 and "upstream" in (r.stderr or ""):
            # No upstream yet — auto-setup like VS Code does: with a single
            # remote configured, push the current branch to it.
            remotes = _git(root, "remote").stdout.split()
            if len(remotes) == 1:
                branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
                r = await asyncio.to_thread(
                    subprocess.run,
                    ["git", *GIT_TRUST_ARGS, "push", "-u", remotes[0], branch],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=GIT_TIMEOUT_S * 2,
                    env=_git_env(),
                )
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else ""
        return {"ok": r.returncode == 0, "detail": tail[:300]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": f"push timed out after {GIT_TIMEOUT_S * 2}s"}


async def clone(url: str, path: str, branch: str = "") -> dict:
    """`POST /git/clone` — clone into a new directory (path already expanded).

    The router resolves ``~`` against the requesting user's home and passes the
    sanitized absolute *path*; this function owns every remaining check and the
    clone itself. On failure a half-cloned tree is removed off the event loop.
    The recents store stays in the router — it appends on ``ok``.
    """
    check_url(url)
    if not path or path == "/":
        raise HTTPException(status_code=400, detail="Invalid clone path")
    if os.path.exists(path):
        raise HTTPException(status_code=409, detail="Path already exists")
    parent = os.path.dirname(path.rstrip("/"))
    if not os.path.isdir(parent):
        raise HTTPException(status_code=400, detail="Parent folder does not exist")
    args = ["clone"]
    if branch:
        _check_branch_name(Path(parent), branch)
        args += ["-b", branch]
    args += [url, path]
    try:
        r = await _git_net(Path(parent), args, CLONE_TIMEOUT_S)
    except GitError as exc:
        logger.error("git clone failed: url=%s path=%s: %s", url, path, exc)
        await asyncio.to_thread(shutil.rmtree, path, True)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout) else f"exit {r.returncode}"
        logger.error("git clone failed: url=%s path=%s: %s", url, path, detail[:300])
        # A half-cloned tree can be large; remove it off the event loop.
        await asyncio.to_thread(shutil.rmtree, path, True)
        return {"ok": False, "path": path, "detail": detail[:300]}
    logger.info("git clone ok: url=%s → %s", url, path)
    return {"ok": True, "path": path, "detail": "cloned"}


async def fetch(repo: str) -> dict:
    """`POST /git/fetch` — fetch all remotes (updates tracking + ahead/behind)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        r = await _git_net(root, ["fetch", "--all"], NET_TIMEOUT_S)
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else "up to date"
        return {"ok": r.returncode == 0, "detail": tail[:300]}
    except GitError as exc:
        logger.error("git fetch failed: repo=%s: %s", root, exc)
        return {"ok": False, "detail": str(exc)}


# ── Branches / remotes / upstream ───────────────────────────────────────────


def branches(repo: str) -> dict:
    """`GET /git/branches` — local + remote branches and the current one."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        return {"current": None, "branches": [], "remote_branches": []}
    try:
        out = _git(
            root, "branch", "--format=%(refname:short)%00%(upstream:short)%00%(objectname:short)%00%(subject)"
        ).stdout
        branches_list = []
        for line in out.splitlines():
            parts = line.split("\x00")
            if len(parts) >= 4:
                branches_list.append(
                    {"name": parts[0], "upstream": parts[1] or None, "hash": parts[2], "subject": parts[3]}
                )
        r = _git(root, "branch", "-r", "--format=%(refname:short)").stdout
        remote_branches = [ln.strip() for ln in r.splitlines() if ln.strip() and not ln.strip().startswith("HEAD")]
        current = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or None
    except GitError as exc:
        logger.error("git branches failed: repo=%s: %s", root, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"current": current, "branches": branches_list, "remote_branches": remote_branches}


def create_branch(repo: str, name: str, check_out: bool = False) -> dict:
    """`POST /git/branch` — create a branch from HEAD; optionally switch to it."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_branch_name(root, name)
    try:
        _git(root, "branch", name)
        if check_out:
            _git(root, "switch", name)
    except GitError as exc:
        logger.error("git branch create failed: repo=%s name=%s: %s", root, name, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git branch created: %s in %s (check_out=%s)", name, root, check_out)
    return {"ok": True, "branch": name}


def checkout(repo: str, ref: str) -> dict:
    """`POST /git/checkout` — switch branch; a remote-tracking ref creates local."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    ref = ref.strip()
    if not ref or ref.startswith("-") or "\x00" in ref or "\n" in ref or ".." in ref:
        raise HTTPException(status_code=400, detail=f"Invalid ref: {ref!r}")
    try:
        is_remote_ref = (
            _git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}^{{commit}}", check=False).returncode
            == 0
        )
        if is_remote_ref:
            local = ref.split("/", 1)[1]
            has_local = (
                _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{local}^{{commit}}", check=False).returncode
                == 0
            )
            if has_local:
                _git(root, "switch", local)
            else:
                _git(root, "switch", "-c", local, ref)
        else:
            _git(root, "switch", ref)
        current = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or None
    except GitError as exc:
        logger.error("git checkout failed: repo=%s ref=%s: %s", root, ref, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git checkout: %s → %s in %s", ref, current, root)
    return {"ok": True, "branch": current}


def delete_branch(repo: str, name: str) -> dict:
    """`POST /git/branch/delete` — refuse the current branch."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    current = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if name == current:
        raise HTTPException(status_code=400, detail="Cannot delete the current branch")
    try:
        _git(root, "branch", "-d", name)
    except GitError as exc:
        logger.error("git branch delete failed: repo=%s name=%s: %s", root, name, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("git branch deleted: %s in %s", name, root)
    return {"ok": True}


def rename_branch(repo: str, name: str, new_name: str) -> dict:
    """`POST /git/branch/rename` — `git branch -m`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_branch_name(root, new_name)
    try:
        _git(root, "branch", "-m", name, new_name)
    except GitError as exc:
        logger.error("git branch rename failed: repo=%s %s → %s: %s", root, name, new_name, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git branch renamed: %s → %s in %s", name, new_name, root)
    return {"ok": True, "branch": new_name}


def remotes(repo: str) -> dict:
    """`GET /git/remotes` — parsed `git remote -v` (fetch/push URLs per name)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        return {"remotes": []}
    try:
        # `git remote -v` lines are `<name>\t<url> (fetch|push)` — one tab,
        # the kind is a space-suffixed tag on the URL.
        out = _git(root, "remote", "-v").stdout
        remotes_map: dict[str, dict] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 2:
                continue
            name, url_and_kind = parts
            entry = remotes_map.setdefault(name, {"name": name, "fetch_url": None, "push_url": None})
            if url_and_kind.endswith(" (fetch)"):
                entry["fetch_url"] = url_and_kind[: -len(" (fetch)")]
            elif url_and_kind.endswith(" (push)"):
                entry["push_url"] = url_and_kind[: -len(" (push)")]
    except GitError as exc:
        logger.error("git remotes failed: repo=%s: %s", root, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"remotes": list(remotes_map.values())}


def remote_add(repo: str, name: str, url: str) -> dict:
    """`POST /git/remote/add`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_remote_name(name)
    check_url(url)
    try:
        _git(root, "remote", "add", name, url)
    except GitError as exc:
        logger.error("git remote add failed: repo=%s name=%s: %s", root, name, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git remote added: %s → %s in %s", name, url, root)
    return {"ok": True}


def remote_remove(repo: str, name: str) -> dict:
    """`POST /git/remote/remove`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_remote_name(name)
    try:
        _git(root, "remote", "remove", name)
    except GitError as exc:
        logger.error("git remote remove failed: repo=%s name=%s: %s", root, name, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git remote removed: %s in %s", name, root)
    return {"ok": True}


def remote_set_url(repo: str, name: str, url: str) -> dict:
    """`POST /git/remote/set-url`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_remote_name(name)
    check_url(url)
    try:
        _git(root, "remote", "set-url", name, url)
    except GitError as exc:
        logger.error("git remote set-url failed: repo=%s name=%s: %s", root, name, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git remote url set: %s → %s in %s", name, url, root)
    return {"ok": True}


def set_upstream(repo: str, remote: str, branch: str = "") -> dict:
    """`POST /git/upstream` — track remote/branch for the current branch."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_remote_name(remote)
    target = branch or _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    try:
        _git(root, "branch", "--set-upstream-to", f"{remote}/{target}", target)
    except GitError as exc:
        logger.error("git set-upstream failed: repo=%s remote=%s branch=%s: %s", root, remote, target, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("git upstream set: %s → %s/%s in %s", target, remote, target, root)
    return {"ok": True}


# ── Stash / discard / merge / rebase ────────────────────────────────────────


def stash_list(repo: str) -> dict:
    """`GET /git/stash` — stash entries with their index."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        return {"stashes": []}
    try:
        out = _git(root, "stash", "list", "--format=%gd%x1f%cs%x1f%gs").stdout
        stashes = []
        for i, line in enumerate(out.splitlines()):
            parts = line.split("\x1f")
            if len(parts) == 3:
                stashes.append({"index": i, "ref": parts[0], "date": parts[1], "message": parts[2]})
    except GitError as exc:
        logger.error("git stash list failed: repo=%s: %s", root, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"stashes": stashes}


def stash_push(repo: str, message: str = "", include_untracked: bool = False) -> dict:
    """`POST /git/stash` — `git stash push`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    args = ["stash", "push"]
    if include_untracked:
        args.append("--include-untracked")
    if message:
        args += ["-m", message]
    try:
        r = _git(root, *args)
        out = (r.stdout or "").strip()
        detail = out.splitlines()[-1] if out else "stashed"
    except GitError as exc:
        logger.error("git stash push failed: repo=%s: %s", root, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git stash push: repo=%s untracked=%s: %s", root, include_untracked, detail[:200])
    return {"ok": True, "detail": detail[:300]}


def _stash_op(repo: str, index: int, op: str) -> dict:
    """Shared body of stash apply/pop/drop (400 on a bad ref)."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    ref = f"stash@{{{index}}}"
    try:
        _git(root, "stash", op, ref)
    except GitError as exc:
        logger.error("git stash %s failed: repo=%s ref=%s: %s", op, root, ref, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("git stash %s: %s in %s", op, ref, root)
    return {"ok": True}


def stash_apply(repo: str, index: int) -> dict:
    """`POST /git/stash/apply`."""
    return _stash_op(repo, index, "apply")


def stash_pop(repo: str, index: int) -> dict:
    """`POST /git/stash/pop`."""
    return _stash_op(repo, index, "pop")


def stash_drop(repo: str, index: int) -> dict:
    """`POST /git/stash/drop`."""
    return _stash_op(repo, index, "drop")


def stash_clear(repo: str) -> dict:
    """`POST /git/stash/clear`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        _git(root, "stash", "clear")
    except GitError as exc:
        logger.error("git stash clear failed: repo=%s: %s", root, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("git stash cleared: repo=%s", root)
    return {"ok": True}


def discard(repo: str, paths: list[str]) -> dict:
    """`POST /git/discard` — restore paths to their HEAD state.

    Tracked changes → `git checkout HEAD --` (index + worktree); staged
    additions → `git rm -f --`; untracked → `git clean -f --`. Unmerged
    paths are refused — conflicts must be resolved by hand.
    """
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    paths = _safe_paths(root, paths)
    try:
        out = _git(root, "status", "--porcelain=v1", "-z", "--", *paths).stdout
        untracked, added, tracked, unmerged = [], [], [], []
        for rec in out.split("\x00"):
            if len(rec) < 4 or rec[0] not in _STATUS_CHARS or rec[1] not in _STATUS_CHARS:
                continue
            st, p = rec[:2], rec[3:]
            if st == "??":
                untracked.append(p)
            elif "U" in st:
                unmerged.append(p)
            elif st[0] == "A":
                added.append(p)
            else:
                tracked.append(p)
        if unmerged:
            raise HTTPException(
                status_code=400, detail=f"Unmerged paths — resolve conflicts first: {', '.join(unmerged)}"
            )
        if tracked:
            _git(root, "checkout", "HEAD", "--", *tracked)
        if added:
            _git(root, "rm", "-f", "--", *added)
        if untracked:
            _git(root, "clean", "-f", "--", *untracked)
    except HTTPException:
        raise
    except GitError as exc:
        logger.error("git discard failed: repo=%s paths=%s: %s", root, paths, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info(
        "git discard: %d path(s) in %s (tracked=%d added=%d untracked=%d)",
        len(paths),
        root,
        len(tracked),
        len(added),
        len(untracked),
    )
    return {"ok": True, "discarded": len(tracked) + len(added) + len(untracked)}


async def merge(repo: str, branch: str) -> dict:
    """`POST /git/merge` — merge branch into the current one.

    Conflicts → ok:false + merge state (the UI offers abort).
    """
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_branch_name(root, branch)
    try:
        r = await _git_net(root, ["merge", branch], _MERGE_TIMEOUT_S)
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else ""
        return {"ok": r.returncode == 0, "detail": tail[:300]}
    except GitError as exc:
        logger.error("git merge failed: repo=%s branch=%s: %s", root, branch, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def merge_abort(repo: str) -> dict:
    """`POST /git/merge/abort`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        r = _git(root, "merge", "--abort")
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else "aborted"
        return {"ok": True, "detail": tail[:300]}
    except GitError as exc:
        logger.error("git merge abort failed: repo=%s: %s", root, exc)
        return {"ok": False, "detail": str(exc)}


async def rebase(repo: str, onto: str) -> dict:
    """`POST /git/rebase` — rebase the current branch onto ``onto``.

    Non-interactive only (no ``git rebase -i``); a stopped rebase is reported
    through ``status()`` → ``rebase_in_progress`` and can be unwound with
    ``rebase_abort()``. Conflicts → ok:false + rebase state.
    """
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    _check_branch_name(root, onto)
    try:
        r = await _git_net(root, ["rebase", onto], _MERGE_TIMEOUT_S)
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else ""
        return {"ok": r.returncode == 0, "detail": tail[:300]}
    except GitError as exc:
        logger.error("git rebase failed: repo=%s onto=%s: %s", root, onto, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def rebase_abort(repo: str) -> dict:
    """`POST /git/rebase/abort`."""
    root = _repo_root(repo)
    if not _is_repo_root(root):
        raise HTTPException(status_code=400, detail="Not a git repository")
    try:
        r = _git(root, "rebase", "--abort")
        tail = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else "aborted"
        return {"ok": True, "detail": tail[:300]}
    except GitError as exc:
        logger.error("git rebase abort failed: repo=%s: %s", root, exc)
        return {"ok": False, "detail": str(exc)}


# ── Editor git request models (moved here with the porcelain, #208) ─────
# The editor router binds these as request bodies; they live next to the
# operations that consume them so routers/editor.py stays a thin wiring layer.


class PathsIn(BaseModel):
    repo: str
    paths: list[str] = Field(default_factory=list)


class CommitIn(BaseModel):
    repo: str
    message: str | None = Field(default=None, max_length=4096)
    amend: bool = False


class HunksIn(BaseModel):
    repo: str
    path: str
    hunks: list[int] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)


class RepoIn(BaseModel):
    repo: str


class CloneIn(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    path: str = Field(min_length=1, max_length=4096)
    branch: str = ""


class BranchIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)
    check_out: bool = False


class CheckoutIn(BaseModel):
    repo: str
    ref: str = Field(min_length=1, max_length=4096)


class BranchDeleteIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)


class BranchRenameIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=255)
    new_name: str = Field(min_length=1, max_length=255)


class RemoteIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=2048)


class RemoteNameIn(BaseModel):
    repo: str
    name: str = Field(min_length=1, max_length=64)


class UpstreamIn(BaseModel):
    repo: str
    remote: str = Field(min_length=1, max_length=64)
    branch: str = ""


class StashIn(BaseModel):
    repo: str
    message: str = ""
    include_untracked: bool = False


class StashRefIn(BaseModel):
    repo: str
    index: int = Field(ge=0, le=100000)


class MergeIn(BaseModel):
    repo: str
    branch: str = Field(min_length=1, max_length=4096)


class RebaseIn(BaseModel):
    repo: str
    onto: str = Field(min_length=1, max_length=4096)
