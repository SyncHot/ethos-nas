#!/usr/bin/env python3
"""Static guard — the skills index stays in sync with `.github/skills/`.

The rule (AGENTS.md → "Skills — load before working",
`docs/development-flow.md` → "Where each kind of truth lives"):

- every skill directory under `.github/skills/` has a `SKILL.md` whose YAML
  frontmatter carries `name` (== directory name) and a non-empty `description`;
- every skill is listed in the AGENTS.md skills table (backticked name), and
  every backticked row named in that table exists as a directory — except rows
  marked `(global skill)`, which live in the user's global skills directory;
- `.agents/skills` is the symlink to `../.github/skills` that Pi discovers;
- `docs/development-flow.md` states the same number of repo skills as exist.

No server needed.

Run:  .venv/bin/python tests/test_skills_index.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = ROOT / ".github" / "skills"
AGENTS_MD = ROOT / "AGENTS.md"
DEV_FLOW = ROOT / "docs" / "development-flow.md"
AGENTS_SKILLS_LINK = ROOT / ".agents" / "skills"

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end == -1:
        return {}
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta


def _skills_table_rows(text: str) -> list[str]:
    """Rows of the 'Skills — load before working' table (until the next H2)."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.startswith("## Skills"))
    except StopIteration:
        return []
    rows: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        if line.startswith("|") and not re.match(r"^\|\s*-", line):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) >= 2 and cells[0] != "Task":
                rows.append(cells[-1])
    return rows


def main() -> int:
    check(".github/skills directory exists", SKILLS_DIR.is_dir())
    skill_dirs = sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir())
    names = [p.name for p in skill_dirs]
    check("skills directory is not empty", bool(names), f"found {len(names)}")

    if not (AGENTS_MD.is_file()):
        check("AGENTS.md exists", False)
        return 1
    agents_text = AGENTS_MD.read_text(encoding="utf-8")
    rows = _skills_table_rows(agents_text)
    check("AGENTS.md has a skills table", len(rows) >= 10, f"rows={len(rows)}")

    repo_listed: set[str] = set()
    global_listed: set[str] = set()
    for cell in rows:
        m = re.search(r"`([a-z0-9][a-z0-9-]*)`", cell)
        if not m:
            continue
        if "global skill" in cell.lower():
            global_listed.add(m.group(1))
        else:
            repo_listed.add(m.group(1))

    for name in names:
        skill_file = SKILLS_DIR / name / "SKILL.md"
        check(f"{name}: SKILL.md exists", skill_file.is_file())
        if not skill_file.is_file():
            continue
        text = skill_file.read_text(encoding="utf-8")
        meta = _parse_frontmatter(text)
        check(f"{name}: frontmatter name matches directory", meta.get("name") == name, f"got {meta.get('name')!r}")
        check(f"{name}: description is non-empty", bool(meta.get("description")))
        check(f"{name}: listed in AGENTS.md skills table", name in repo_listed)

    for name in sorted(repo_listed):
        check(f"table entry {name}: skill directory exists", (SKILLS_DIR / name).is_dir())

    if global_listed:
        for name in sorted(global_listed):
            check(f"global skill {name}: not duplicated in .github/skills", not (SKILLS_DIR / name).exists())

    check(".agents/skills is a symlink", AGENTS_SKILLS_LINK.is_symlink())
    if AGENTS_SKILLS_LINK.is_symlink():
        target = AGENTS_SKILLS_LINK.resolve()
        check(".agents/skills points at .github/skills", target == SKILLS_DIR.resolve(), f"-> {target}")
        check(
            ".agents/skills resolves to the skill directories",
            {p.name for p in target.iterdir() if p.is_dir()} == set(names),
        )

    if DEV_FLOW.is_file():
        dev_text = DEV_FLOW.read_text(encoding="utf-8")
        m = re.search(r"(\d+)\s+skills", dev_text)
        check("docs/development-flow.md states the skill count", bool(m))
        if m:
            check(
                "docs/development-flow.md count matches .github/skills",
                int(m.group(1)) == len(names),
                f"doc={m.group(1)} actual={len(names)}",
            )
    else:
        check("docs/development-flow.md exists", False)

    failed = [item for item in _results if not item[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} — {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
