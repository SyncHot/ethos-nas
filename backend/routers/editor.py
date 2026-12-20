"""Code Editor API — /api/editor.

Recent-projects store (JSON under DATA_DIR) + thin HTTP wrappers around the
git porcelain in services/git_service.py (P2-06a split) and the syntax-check /
project-search / definition logic in services/syntax_check_service.py and
services/code_search_service.py (P2-06b split, #208). The services own every
operation as plain blocking functions; this router keeps only HTTP concerns:
request models, `~` expansion against the requesting user's home, the recents
store and delegation.
"""

import asyncio
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.services import code_search_service, git_service, path_scope
from backend.services import editor_projects_service as editor_projects
from backend.services import syntax_check_service

# _is_repo_root is re-exported for tests/test_editor_git_cross_user.py part D,
# which imports the helpers from the router module (the test must pass unchanged).
from backend.services.git_service import (
    GitError,
    _git,
    BranchDeleteIn,
    BranchIn,
    BranchRenameIn,
    CheckoutIn,
    CloneIn,
    CommitIn,
    HunksIn,
    MergeIn,
    PathsIn,
    RemoteIn,
    RemoteNameIn,
    RepoIn,
    RebaseIn,
    StashIn,
    StashRefIn,
    UpstreamIn,
    _is_repo_root,  # noqa: F401
)

logger = logging.getLogger("ethos-nas.routers.editor")

# Same per-role path scope as the File Manager: the editor reads and writes
# arbitrary absolute paths otherwise (TODO.md P0-06/P0-13).
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

# ── Recent projects store ───────────────────────────────────────────────────
# The store itself lives in services/editor_projects_service.py (#208); these
# endpoints bind the request models and delegate.


class RecentIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class NewProjectIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    git_init: bool = False


@router.post("/projects/new")
async def create_new_project(request: Request, body: NewProjectIn) -> dict:
    """Create a new project folder (optionally with `git init`) and add it to recents."""
    path = editor_projects.expand_request_path(request, body.path)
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

    editor_projects.add_recent(path)
    logger.info("New project created: %s (git_init=%s, is_repo=%s)", path, body.git_init, is_repo)
    return {"ok": True, "path": path, "name": os.path.basename(path.rstrip("/")) or "/", "is_repo": is_repo}


@router.get("/projects/recent")
async def list_recent_projects() -> dict:
    return {"recents": editor_projects.list_recents()}


@router.post("/projects/recent")
async def add_recent_project(request: Request, body: RecentIn) -> dict:
    path = editor_projects.expand_request_path(request, body.path)
    if not os.path.isdir(path):
        raise HTTPException(status_code=400, detail="Not a directory")
    return {"recents": editor_projects.add_recent(path)}


@router.delete("/projects/recent")
async def remove_recent_project(path: str = Query(...)) -> dict:
    return {"recents": editor_projects.remove_recent(path)}


# ── Syntax check (Problems panel) ───────────────────────────────────────────
# Diagnostics live in services/syntax_check_service.py (#208); the endpoint is
# a thin delegation — the service is blocking, so it runs in a worker thread.


class CheckIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    content: str = Field(default="", max_length=syntax_check_service.CHECK_MAX_CHARS)


@router.post("/check")
async def check_file(body: CheckIn) -> dict:
    """Syntax-check editor content → diagnostics for the bottom panel's PROBLEMS tab."""
    return await asyncio.to_thread(syntax_check_service.check_content, body.path, body.content)


# ── Git endpoints (thin wrappers around services/git_service.py) ────────────
# Every operation lives in the service as a plain function; these wrappers only
# bind the request models and keep the URL/method/status contracts identical.


@router.get("/git/status")
async def git_status(repo: str = Query(...)) -> dict:
    return git_service.status(repo)


@router.post("/git/stage")
async def git_stage(body: PathsIn) -> dict:
    return git_service.stage(body.repo, body.paths)


@router.post("/git/unstage")
async def git_unstage(body: PathsIn) -> dict:
    return git_service.unstage(body.repo, body.paths)


@router.post("/git/commit")
async def git_commit(body: CommitIn) -> dict:
    return git_service.commit(body.repo, body.message, body.amend)


@router.get("/git/log")
async def git_log(repo: str = Query(...), limit: int = Query(default=20, ge=1, le=100)) -> dict:
    return git_service.log(repo, limit)


@router.get("/git/diff")
async def git_diff(repo: str = Query(...), path: str = Query(...)) -> dict:
    return git_service.diff(repo, path)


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
# The walk lives in services/code_search_service.py (#208); blocking, so the
# endpoint delegates through a worker thread and maps errors to 400/500.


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
            code_search_service.content_search,
            root,
            q,
            regex=regex,
            case_sensitive=case_sensitive,
            max_results=max_results,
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
# Declaration search + ranking live in services/code_search_service.py (#208);
# the endpoint only resolves the repo root and maps ValueError/OSError.


class DefinitionIn(BaseModel):
    repo: str = Field(min_length=1, max_length=4096)
    symbol: str = Field(min_length=1, max_length=512)
    # File the jump starts from (only used for ranking), e.g. /home/me/p/Program.cs
    from_path: str | None = Field(default=None, max_length=4096)


@router.post("/definition")
async def find_definition(body: DefinitionIn) -> dict:
    """Resolve a symbol to its declaration in the project (Ctrl+Click / F12)."""
    root = git_service.repo_root(body.repo)
    try:
        return await asyncio.to_thread(code_search_service.find_definition, root, body.symbol, body.from_path)
    except ValueError as exc:
        logger.warning("definition: bad symbol/pattern %r: %s", body.symbol, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("definition search failed: repo=%s symbol=%r: %s", root, body.symbol, exc)
        raise HTTPException(status_code=500, detail=f"Definition search failed: {exc}") from exc


@router.post("/git/pull")
async def git_pull(body: RepoIn) -> dict:
    return await git_service.pull(body.repo)


@router.post("/git/push")
async def git_push(body: RepoIn) -> dict:
    return await git_service.push(body.repo)


@router.post("/git/clone")
async def git_clone(request: Request, body: CloneIn) -> dict:
    """Clone a remote repository into a new directory and add it to recents."""
    path = editor_projects.expand_request_path(request, body.path)
    result = await git_service.clone(body.url, path, body.branch)
    if result.get("ok"):
        editor_projects.add_recent(path)
    return result


@router.post("/git/fetch")
async def git_fetch(body: RepoIn) -> dict:
    return await git_service.fetch(body.repo)


@router.get("/git/branches")
async def git_branches(repo: str = Query(...)) -> dict:
    return git_service.branches(repo)


@router.post("/git/branch")
async def git_create_branch(body: BranchIn) -> dict:
    return git_service.create_branch(body.repo, body.name, body.check_out)


@router.post("/git/checkout")
async def git_checkout(body: CheckoutIn) -> dict:
    return git_service.checkout(body.repo, body.ref)


@router.post("/git/branch/delete")
async def git_delete_branch(body: BranchDeleteIn) -> dict:
    return git_service.delete_branch(body.repo, body.name)


@router.post("/git/branch/rename")
async def git_rename_branch(body: BranchRenameIn) -> dict:
    return git_service.rename_branch(body.repo, body.name, body.new_name)


@router.get("/git/remotes")
async def git_remotes(repo: str = Query(...)) -> dict:
    return git_service.remotes(repo)


@router.post("/git/remote/add")
async def git_remote_add(body: RemoteIn) -> dict:
    return git_service.remote_add(body.repo, body.name, body.url)


@router.post("/git/remote/remove")
async def git_remote_remove(body: RemoteNameIn) -> dict:
    return git_service.remote_remove(body.repo, body.name)


@router.post("/git/remote/set-url")
async def git_remote_set_url(body: RemoteIn) -> dict:
    return git_service.remote_set_url(body.repo, body.name, body.url)


@router.post("/git/upstream")
async def git_set_upstream(body: UpstreamIn) -> dict:
    return git_service.set_upstream(body.repo, body.remote, body.branch)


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


@router.post("/git/merge")
async def git_merge(body: MergeIn) -> dict:
    return await git_service.merge(body.repo, body.branch)


@router.post("/git/merge/abort")
async def git_merge_abort(body: RepoIn) -> dict:
    return await git_service.merge_abort(body.repo)


@router.post("/git/rebase")
async def git_rebase(body: RebaseIn) -> dict:
    return await git_service.rebase(body.repo, body.onto)


@router.post("/git/rebase/abort")
async def git_rebase_abort(body: RepoIn) -> dict:
    return await git_service.rebase_abort(body.repo)
