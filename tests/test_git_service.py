#!/usr/bin/env python3
"""Git service unit tests (P2-06a) — operations callable WITHOUT HTTP.

Every git operation in backend/services/git_service.py takes plain args and is
exercised here directly against temp repos, so the porcelain no longer needs a
running server to be tested (the HTTP contracts stay covered by
tests/test_editor.py). Run: .venv/bin/python tests/test_git_service.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile

_DATA = tempfile.mkdtemp(prefix="ethos-git-service-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": _DATA,
        "ETHOS_JWT_SECRET": "git-service-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fastapi import HTTPException  # noqa: E402

from backend.services import git_service, path_scope  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok and detail else ""))
    if not ok:
        FAILURES.append(name)
    return bool(ok)


def run(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"{cmd} failed: {r.stderr}"
    return r


def make_repo() -> str:
    """A repo with one commit on the default branch + git identity configured."""
    repo = tempfile.mkdtemp(prefix="ethos-git-svc-repo-")
    run(["git", "init", "-q", "."], repo)
    run(["git", "config", "user.email", "svc@test"], repo)
    run(["git", "config", "user.name", "svc"], repo)
    with open(os.path.join(repo, "a.txt"), "w") as fh:
        fh.write("line1\nline2\nline3\n")
    run(["git", "add", "a.txt"], repo)
    run(["git", "commit", "-qm", "init"], repo)
    return repo


def expect_http(code, fn, *args, **kwargs):
    """Call fn and return (matched, detail) for an HTTPException with `code`."""
    try:
        fn(*args, **kwargs)
    except HTTPException as exc:
        return exc.status_code == code, f"HTTP {exc.status_code}: {exc.detail}"
    return False, "no HTTPException raised"


def main() -> int:
    print(f"git service tests (P2-06a), data dir {_DATA}")
    # system_scope = admin identity so sanitize() accepts the temp paths.
    with path_scope.system_scope():
        repo = make_repo()

        # ── status / stage / unstage / commit / log ────────────────────────
        st = git_service.status(repo)
        check("status: is_repo on a fresh repo", st["is_repo"] is True, str(st))
        check("status: clean tree, no files", st["files"] == [] and st["branch"], str(st))

        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("line4\n")
        with open(os.path.join(repo, "new.txt"), "w") as fh:
            fh.write("new\n")
        st = git_service.status(repo)
        statuses = {f["path"]: f["status"] for f in st["files"]}
        check(
            "status: modified + untracked detected",
            statuses.get("a.txt", "").strip() == "M" and statuses.get("new.txt") == "??",
            str(statuses),
        )

        git_service.stage(repo, ["a.txt"])
        st = git_service.status(repo)
        staged = {f["path"]: f["status"] for f in st["files"] if f["status"][0] != " " and f["status"][0] != "?"}
        check("stage: a.txt staged", staged.get("a.txt") == "M ", str(staged))

        git_service.unstage(repo, ["a.txt"])
        st = git_service.status(repo)
        unstaged = [f for f in st["files"] if f["path"] == "a.txt" and f["status"] != " M"]
        check("unstage: a.txt back to unstaged", not unstaged, str(st))

        # commit refuses an empty index
        ok, detail = expect_http(400, git_service.commit, repo, "msg")
        check("commit: nothing staged → 400", ok, detail)

        git_service.stage(repo, ["a.txt"])
        res = git_service.commit(repo, "add line4")
        check("commit: ok + hash + subject", res["ok"] and res["hash"] and res["subject"] == "add line4", str(res))

        commits = git_service.log(repo, limit=5)["commits"]
        check(
            "log: two commits, newest first", len(commits) == 2 and commits[0]["subject"] == "add line4", str(commits)
        )

        # amend without message recycles HEAD's message
        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("line5\n")
        git_service.stage(repo, ["a.txt"])
        res = git_service.commit(repo, None, amend=True)
        check("commit: amend --no-edit recycles message", res["ok"] and res["subject"] == "add line4", str(res))

        # ── path safety ────────────────────────────────────────────────────
        ok, detail = expect_http(400, git_service.stage, repo, ["../escape.txt"])
        check("stage: escaping path → 400", ok, detail)
        ok, detail = expect_http(400, git_service.stage, repo, ["--option-like"])
        check("stage: option-like path → 400", ok, detail)
        ok, detail = expect_http(400, git_service.status, "/nonexistent-dir-xyz")
        check("status: non-directory repo → 400", ok, detail)

        plain = tempfile.mkdtemp(prefix="ethos-git-svc-plain-")
        ok, detail = expect_http(400, git_service.stage, plain, ["a.txt"])
        check("stage: non-repo folder → 400 Not a git repository", ok and "Not a git" in detail, detail)

        # ── diff / diff-view ───────────────────────────────────────────────
        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("line6\n")
        d = git_service.diff(repo, "a.txt")
        check("diff: unified diff vs HEAD contains line6", "+line6" in d["diff"] and not d["untracked"], str(d)[:200])
        d = git_service.diff(repo, "new.txt")
        check("diff: untracked flagged", d["untracked"] is True and d["diff"] == "", str(d))

        view = git_service.diff_view(repo, "a.txt", "changes")
        check(
            "diff-view changes: old=index new=worktree",
            view["old"].count("\n") >= 5 and "line6" in view["new"] and "@@" in view["unified"],
            str(view)[:200],
        )
        ok, detail = expect_http(400, git_service.diff_view, repo, "a.txt", "bogus")
        check("diff-view: bad side → 400", ok, detail)

        # ── hunk stage/unstage (dedicated repo: two far-apart changes so the
        # unified=3 diff really produces two separate hunks) ────────────────
        repo2 = make_repo()
        with open(os.path.join(repo2, "f.txt"), "w") as fh:
            fh.write("".join(f"line{i}\n" for i in range(1, 21)))
        run(["git", "add", "f.txt"], repo2)
        run(["git", "commit", "-qm", "long file"], repo2)
        with open(os.path.join(repo2, "f.txt"), "w") as fh:
            lines = [f"line{i}\n" for i in range(1, 21)]
            lines[2] = "X3\n"  # change at line 3
            lines[17] = "Y18\n"  # change at line 18 — far apart → 2 hunks
            fh.write("".join(lines))
        diff_text = git_service.diff(repo2, "f.txt")["diff"]
        n_hunks = git_service._hunk_count(diff_text)
        check("hunks: two hunks detected", n_hunks == 2, diff_text)
        res = git_service.stage_hunks(repo2, "f.txt", [0], total=2)
        check("stage-hunks: first hunk staged", res == {"ok": True, "whole_file": False}, str(res))
        st = git_service.status(repo2)
        entry = next(f for f in st["files"] if f["path"] == "f.txt")
        check("stage-hunks: status shows partial staging (MM)", entry["status"] == "MM", entry["status"])
        res = git_service.unstage_hunks(repo2, "f.txt", [0], total=1)
        check("unstage-hunks: staged hunk reverted", res == {"ok": True, "whole_file": False}, str(res))
        st = git_service.status(repo2)
        entry = next(f for f in st["files"] if f["path"] == "f.txt")
        check("unstage-hunks: back to unstaged-only ( M)", entry["status"] == " M", entry["status"])

        # ── branches ───────────────────────────────────────────────────────
        b = git_service.branches(repo)
        check("branches: current + one local branch", b["current"] and len(b["branches"]) == 1, str(b))
        git_service.create_branch(repo, "topic", check_out=True)
        check("create_branch: switched to topic", git_service.branches(repo)["current"] == "topic")
        git_service.checkout(repo, b["current"] or "main")
        ok, detail = expect_http(400, git_service.create_branch, repo, "bad..name")
        check("create_branch: invalid name → 400", ok, detail)
        git_service.rename_branch(repo, "topic", "topic2")
        names = [x["name"] for x in git_service.branches(repo)["branches"]]
        check("rename_branch: topic → topic2", "topic2" in names and "topic" not in names, str(names))
        git_service.delete_branch(repo, "topic2")
        ok, detail = expect_http(400, git_service.delete_branch, repo, git_service.branches(repo)["current"])
        check("delete_branch: current branch refused → 400", ok, detail)

        # ── remotes ────────────────────────────────────────────────────────
        bare = tempfile.mkdtemp(prefix="ethos-git-svc-bare-")
        run(["git", "init", "-q", "--bare", "."], bare)
        git_service.remote_add(repo, "origin", bare)
        rms = git_service.remotes(repo)["remotes"]
        check("remote add/list: origin with fetch+push urls", len(rms) == 1 and rms[0]["fetch_url"] == bare, str(rms))
        ok, detail = expect_http(400, git_service.remote_add, repo, "bad name", bare)
        check("remote add: invalid name → 400", ok, detail)
        git_service.remote_set_url(repo, "origin", bare + "-x")
        check(
            "remote set-url applied",
            git_service.remotes(repo)["remotes"][0]["fetch_url"] == bare + "-x",
        )
        git_service.remote_remove(repo, "origin")
        check("remote remove", git_service.remotes(repo)["remotes"] == [])

        # ── push/pull against a local bare remote ──────────────────────────
        git_service.remote_add(repo, "origin", bare)
        pushed = asyncio.run(git_service.push(repo))
        check("push: ok (auto upstream setup)", pushed["ok"] is True, str(pushed))
        st = git_service.status(repo)
        check("push: upstream tracked (ahead/behind None)", st["ahead"] is None or st["ahead"] == 0, str(st))
        pulled = asyncio.run(git_service.pull(repo))
        check("pull: ok", pulled["ok"] is True, str(pulled))

        # ── clone ──────────────────────────────────────────────────────────
        dest = os.path.join(_DATA, "cloned-repo")
        res = asyncio.run(git_service.clone(bare, dest))
        check("clone: ok + repo present", res["ok"] is True and os.path.isdir(os.path.join(dest, ".git")), str(res))
        ok, detail = expect_http(409, lambda: asyncio.run(git_service.clone(bare, dest)))
        check("clone: existing path → 409", ok, detail)
        ok, detail = expect_http(400, git_service.check_url, "")
        check("check_url: empty → 400", ok, detail)

        # ── stash ──────────────────────────────────────────────────────────
        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("stash-me\n")
        res = git_service.stash_push(repo, message="wip")
        check("stash push: ok", res["ok"] is True, str(res))
        stashes = git_service.stash_list(repo)["stashes"]
        # `--format=%gs` is the full stash subject: "On <branch>: <message>".
        check("stash list: one entry", len(stashes) == 1 and "wip" in stashes[0]["message"], str(stashes))
        res = git_service.stash_apply(repo, 0)
        check("stash apply: ok", res["ok"] is True, str(res))
        check("stash apply: change back in worktree", "stash-me" in open(os.path.join(repo, "a.txt")).read())
        git_service.stash_drop(repo, 0)  # apply keeps the entry — drop it before pop
        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("again\n")
        git_service.stash_push(repo)
        res = git_service.stash_pop(repo, 0)
        check("stash pop: ok", res["ok"] is True and git_service.stash_list(repo)["stashes"] == [], str(res))
        git_service.stash_push(repo)
        git_service.stash_drop(repo, 0)
        check("stash drop: list empty", git_service.stash_list(repo)["stashes"] == [])

        # ── discard ────────────────────────────────────────────────────────
        with open(os.path.join(repo, "a.txt"), "a") as fh:
            fh.write("discard-tracked\n")
        with open(os.path.join(repo, "junk.txt"), "w") as fh:
            fh.write("junk\n")
        res = git_service.discard(repo, ["a.txt", "junk.txt"])
        check(
            "discard: tracked restored + untracked removed",
            res == {"ok": True, "discarded": 2}
            and "discard-tracked" not in open(os.path.join(repo, "a.txt")).read()
            and not os.path.exists(os.path.join(repo, "junk.txt")),
            str(res),
        )

        # ── merge (fast-forward) + abort path ──────────────────────────────
        current = git_service.branches(repo)["current"]
        git_service.create_branch(repo, "ff-topic", check_out=True)
        with open(os.path.join(repo, "ff.txt"), "w") as fh:
            fh.write("ff\n")
        git_service.stage(repo, ["ff.txt"])
        git_service.commit(repo, "ff commit")
        git_service.checkout(repo, current or "main")
        res = asyncio.run(git_service.merge(repo, "ff-topic"))
        check("merge: fast-forward ok", res["ok"] is True, str(res))

    shutil.rmtree(_DATA, ignore_errors=True)
    print(f"\n{'=' * 50}\nRESULT: {'PASS' if not FAILURES else f'{len(FAILURES)} FAILURE(S): {FAILURES}'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
