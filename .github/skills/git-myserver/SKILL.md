---
name: git-myserver
description: "Token access to the Forgejo instance at git.myserver.pl outside the forgejo MCP server: token resolution, HTTPS git push, and secret-handling rules. Use for scripted/API access when MCP is unavailable."
argument-hint: "What do you need from git.myserver.pl?"
---

# git.myserver.pl (Forgejo) — token access

Prefer the **`forgejo` MCP server** (lazy tools via `load_tool_area`) for API work. This skill
covers what MCP cannot do: git transport over HTTPS and direct curl scripting.

## Token

- File: `~/.config/forgejo/myserver.token` (mode 600); `~/.bashrc` exports it as `$FORGEJO_TOKEN`.
- If missing: user creates one at `https://git.myserver.pl/user/settings/applications` — never ask
  for the token in chat.
- Owners: user `marcin`, org `SyncHot`.

## Instance quirks

- API base `https://git.myserver.pl/api/v1`; anonymous calls are rejected instance-wide.
- **Bare `Authorization: <token>` returns 403** — use `Authorization: token <sha>` /
  `Bearer <sha>`, or basic auth `-u "x-token-auth:$TOKEN"`.

## Git over HTTPS with the token

SSH remotes (`ssh://git@git.myserver.pl:2222/<owner>/<repo>.git`) stay canonical; use this only
for scripted pushes. The URL is ephemeral — never `git remote add` or commit it:

```bash
git push "https://x-token-auth:${FORGEJO_TOKEN}@git.myserver.pl/marcin/<repo>.git" HEAD:main
```

## Hard rules

- Never echo, log, or commit the token; mask any URL that contains it (`sed "s/${FORGEJO_TOKEN}/***/g"`).
- Token file stays `600` under `~/.config/forgejo/`, never inside a repo.
- Destructive operations (delete repo/branch/release, force-push, merge) need explicit user confirmation.
