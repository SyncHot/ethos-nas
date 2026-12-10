---
name: work-issue
description: "Work a Forgejo issue (marcin/ethos-nas on git.myserver.pl) end to end: triage the open list, refine a vague one, implement it, verify, and close with a reference. Use when the user names an issue number ('implement #4') or says 'start implementing from project issues'."
argument-hint: "Issue number (e.g. #4), or 'list' to triage open issues"
---

# Work a Forgejo issue

Issues live on Forgejo (`marcin/ethos-nas` at git.myserver.pl), **not** in `TODO.md`.
`TODO.md` stays the health/quality backlog; Forgejo issues are user-facing features and bugs.
Never mirror one into the other.

## Fetching

Prefer the **forgejo MCP**: `load_tool_area(["issues"])`, then `get_issue`, `list_issues`,
`list_issue_comments`, `edit_issue`, `create_issue_comment`. Fallback when MCP is unavailable:
the `git-myserver` skill (curl + `$FORGEJO_TOKEN`).

## Mode A — triage ("start implementing from project issues")

1. `list_issues(state="open")`; render a compact table: `#num · title · labels · age · thin body?`.
2. Flag issues with no acceptance criteria or an empty `ref` as **needs refinement**.
3. Recommend an order (dependencies, quick wins first) and **wait for the user to pick**.
   Never start several issues at once.

## Mode B — refine

For a chosen issue whose body is thin:

1. Read the full body + every comment.
2. Draft in chat: problem statement, checkable acceptance criteria, file map (which
   `backend/routers|services`, `static/apps/…` files it will touch), open questions.
3. Post to the issue (`edit_issue` body or a `create_issue_comment`) **only after the user
   confirms the draft**.

## Mode C — implement

1. Re-read the issue + comments; re-verify any cited `path:line` anchors against current code
   (same rule as `todo-item`).
2. New feature → plan doc `docs/<feature>.md` via the `feature-doc` skill (plan, file map,
   status checkboxes updated as work lands). Bug → minimal fix + regression test (`add-test`).
3. Load every domain skill the issue touches (`add-api-endpoint`, `ws-endpoint`, `frontend-app`,
   `app-ui`, `notification-ui`, `state-store`, …) before writing code.
4. Implement minimally; respect the AGENTS.md hard rules (authz, paths, logging, stores,
   notifications, app windows). No drive-by refactors.
5. Verify with `verify-changes`; never restart the production service yourself — ask the user.

## Mode D — close

1. Commit referencing the issue: `feat(<scope>): <what> (#<num>)` / `fix(<scope>): … (#<num>)`.
2. Push per AGENTS.md (runtime changes go through `release-tag-changelog`).
3. After push + green verification: comment on the issue with the commit sha and close it
   (`edit_issue(state="closed")`).
4. Partially done → leave the issue **open** and comment exactly what remains.

## Report

State the issue number/title, mode used, changed files, verification commands/results, and
whether the issue was closed or left open with a remainder note.

## Anti-patterns

- Coding from the title alone; skipping comments or stale anchors.
- Posting edits/comments to Forgejo without user confirmation of the draft.
- Closing an issue that is only partially done.
- Bundling multiple issues into one branch or commit.
- Duplicating a Forgejo issue into `TODO.md` (or vice versa).