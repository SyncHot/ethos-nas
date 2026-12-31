#!/usr/bin/env python3
"""Guard: the auto-release decision logic (`scripts/ethos-release auto`, #903).

The orchestrator releases a merged ticket through `scripts/ethos-release auto`.
That command must never publish for docs/CI-only changes, must bump APP_VERSION
according to SemVer, and must promote a real CHANGELOG section. The pure helpers
are tested here so a refactor cannot silently reintroduce the old
"re-publish the index without bumping the version or tagging" behaviour.

Standalone script (no pytest needed), run via ``scripts/ci_fast.sh``.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ethos-release"


def _load_release():
    loader = importlib.machinery.SourceFileLoader("ethos_release_auto", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise SystemExit("cannot build an import spec for scripts/ethos-release")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def main() -> int:
    rel = _load_release()
    failures: list[str] = []

    def check(cond: bool, label: str) -> None:
        if not cond:
            failures.append(label)

    # Runtime classification: only shipped code triggers a release.
    for path in ("backend/main.py", "frontend/static/app.js", "deploy/ethos-update",
                 "setup_scripts/setup_service.sh", "scripts/ethos-release",
                 "requirements.txt", "requirements.lock"):
        check(rel.is_runtime_path(path), f"{path} must count as runtime")
    for path in ("docs/updates.md", "tests/test_release_auto.py", ".forgejo/workflows/ci.yml",
                 ".github/workflows/ci.yml", "releases/index.json", "releases/index.json.sig",
                 "CHANGELOG.md", "README.md"):
        check(not rel.is_runtime_path(path), f"{path} must NOT count as runtime")

    check(rel.runtime_changes(["docs/a.md", "backend/b.py", "backend/b.py", "tests/t.py"])
          == ["backend/b.py"], "runtime_changes must dedupe, sort and drop non-runtime paths")

    # Version bumps.
    for old, level, new in (
        ("2.93.17", "patch", "2.93.18"),
        ("2.93.17", "minor", "2.94.0"),
        ("2.93.17", "major", "3.0.0"),
        ("1.9.9", "patch", "1.9.10"),
    ):
        check(rel.bump_version(old, level) == new, f"bump_version({old}, {level}) != {new}")
    raised = False
    try:
        rel.bump_version("not-a-version", "patch")
    except SystemExit:
        raised = True
    check(raised, "bump_version must reject a non-semver version")

    for subjects, expected in (
        ([], "patch"),
        (["fix(ci): x"], "patch"),
        (["docs: y", "chore: z"], "patch"),
        (["feat(ui): new tab"], "minor"),
        (["fix: a", "feat(api): endpoint"], "minor"),
        (["feat!: breaking"], "major"),
        (["fix: a", "BREAKING CHANGE: drops v1"], "major"),
    ):
        got = rel.bump_level(subjects)
        check(got == expected, f"bump_level({subjects!r}) == {got!r}, expected {expected!r}")

    # Release decision.
    docs_only = rel.release_plan(["docs/updates.md", "tests/test_x.py"], ["docs: x"], "2.93.17")
    check(docs_only["release"] is False, "docs/CI-only diff must not release")
    forced = rel.release_plan(["docs/x.md"], ["docs: x"], "2.93.17", force=True)
    check(forced["release"] is True and forced["version"] == "2.93.18",
          "force must release the next patch")
    runtime_plan = rel.release_plan(["backend/config.py"], ["feat(api): thing"], "2.93.17")
    check(runtime_plan["release"] is True and runtime_plan["version"] == "2.94.0"
          and runtime_plan["level"] == "minor",
          f"feat runtime change must bump minor, got {runtime_plan}")
    requested = rel.release_plan(["backend/config.py"], ["fix: x"], "2.93.17",
                                 requested_version="3.0.0")
    check(requested["version"] == "3.0.0", "--version must win over the computed bump")

    # CHANGELOG promotion.
    base = ("# Changelog\n\n## [Unreleased]\n\n### Added\n\n- **Feature X** — did a thing.\n\n"
            "## [2.93.16] - 2026-12-30\n\n### Fixed\n\n- old fix\n")
    promoted = rel.changelog_with_release(base, "2.93.17", "2026-12-31", ["feat: x"])
    check(promoted.startswith("# Changelog\n\n## [Unreleased]\n\n## [2.93.17] - 2026-12-31\n\n### Added"),
          "non-empty [Unreleased] must be promoted to the release section with a fresh [Unreleased] above")
    check("- **Feature X** — did a thing." in promoted, "promoted section must keep the [Unreleased] bullets")
    check(promoted.count("## [Unreleased]") == 1, "there must be exactly one [Unreleased] heading")
    check(promoted.count("## [2.93.17]") == 1, "there must be exactly one release heading")
    check("## [2.93.16]" in promoted, "older sections must survive")

    empty = "# Changelog\n\n## [Unreleased]\n\n## [2.93.16] - 2026-12-30\n"
    synthesized = rel.changelog_with_release(empty, "2.93.17", "2026-12-31", ["fix(a): b"])
    check("## [2.93.17] - 2026-12-31" in synthesized, "empty [Unreleased] must still produce the release section")
    check("- fix(a): b" in synthesized, "synthesized section must list the commit bullets")
    check(synthesized.count("## [Unreleased]") == 1,
          "an empty [Unreleased] must be reused, never duplicated (v2.94.0 regression)")
    check(synthesized.count("## [2.93.17]") == 1, "synthesized section must appear exactly once")

    bare = "# Changelog\n\nIntro line.\n\n## [2.93.16] - 2026-12-30\n"
    inserted = rel.changelog_with_release(bare, "2.93.17", "2026-12-31", ["fix(a): b"])
    check(inserted.index("## [Unreleased]") < inserted.index("## [2.93.17]")
          < inserted.index("## [2.93.16]"), "missing [Unreleased] must be inserted above the release section")

    # release.yml must refuse a tag whose sha is not the published release (#903).
    workflow = (ROOT / ".forgejo" / "workflows" / "release.yml").read_text(encoding="utf-8")
    check("Verify the tag is the published signed release" in workflow,
          "release.yml must keep the tag-vs-signed-index guard step")
    check(".releases[]" in workflow and ".git_sha_full" in workflow
          and "releases/index.json" in workflow,
          "release.yml guard must compare the tag sha with the matching index entry's git_sha_full")
    check(".latest.git_sha_full" not in workflow,
          "release.yml guard must not require the tag to be the latest release (historical tags)")

    # The publish guard must reject a shallow clone / a build count that goes backwards
    # (the v2.94.0 incident: an orchestrator clone shipped build 29 under version 2.94.0).
    script_text = SCRIPT.read_text(encoding="utf-8")
    check("--is-shallow-repository" in script_text,
          "scripts/ethos-release must refuse a shallow clone (bogus build number)")
    check("is not greater than the highest published build" in script_text,
          "publish must refuse a build number that does not exceed the published maximum")

    if failures:
        print(f"\n{len(failures)} check(s) failed:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("release auto OK — runtime classification, semver bump, changelog promotion and decision guards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
