#!/usr/bin/env python3
"""S16 theme check reads frontend/*.css next to the native entry (ethos-nas#337).

S16 analyses palette tokens of a native package UI. Historically it only read
the ``ui.entry`` file, so packages that keep their whole stylesheet in a static
``frontend/styles.css`` (ethos-photos, ethos-nas#253) were reported as "no
palette tokens found" even with a correct own-token block + both themes. The
S16 source is now the entry merged with ``frontend/*.css``; every other check
stays entry-only. These fixtures pin both directions:

- tokens only in CSS            → pass ("own tokens (N) + 2 themes")
- no tokens anywhere            → error (unchanged)
- entry-only package, tokens    → pass exactly as before (no CSS to merge)
- entry-only package, host vars → drift warn (unchanged)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("ethos_qa", str(ROOT / "scripts" / "ethos-qa"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None and SPEC.loader is not None
ethos_qa = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ethos_qa)

ENTRY = "export function render(container, ctx) { container.textContent = 'ok'; }\n"

# 8 own variables, light base on :root + :root.dark override (the ethos-photos shape).
CSS_TOKENS = """:root{
    --tk-bg:#ffffff; --tk-panel:#f4f5f7; --tk-surface:#e8eaed; --tk-text:#1f2430;
    --tk-text-2:#4b5563; --tk-muted:#5b6472; --tk-border:#e3e5e8; --tk-accent:#2563eb;
}
:root.dark{
    --tk-bg:#111827; --tk-panel:#1a2332; --tk-surface:#243044; --tk-text:#e2e8f0;
    --tk-text-2:#a5b3c4; --tk-muted:#8b98a9; --tk-border:rgba(255,255,255,.08); --tk-accent:#2563eb;
}
.tk-root{color-scheme:light;}
:root.dark .tk-root{color-scheme:dark;}
"""

# 5+ host-variable references (dash-suffixed, as S16 counts them) and no own
# tokens — the pre-migration drift shape.
ENTRY_HOST_VARS = ENTRY + (
    "const s = 'color:var(--text-1);background:var(--surface-0);"
    "border-color:var(--accent-glow);color:var(--text-2);"
    "color:var(--text-3);background:var(--surface-1);';\n"
)


def _check(entry_src: str, css_files: dict[str, str] | None) -> tuple[dict, list[dict]]:
    """Run check_package on a synthetic package; return (row, S16 findings)."""
    with tempfile.TemporaryDirectory(prefix="ethos-qa-s16-") as tmp:
        pkg = Path(tmp) / "tk-package"
        (pkg / "frontend").mkdir(parents=True)
        (pkg / "frontend" / "app.js").write_text(entry_src, encoding="utf-8")
        for name, body in (css_files or {}).items():
            (pkg / "frontend" / name).write_text(body, encoding="utf-8")
        manifest = {"id": "tk-package", "version": "1.0.0", "ui": {"mode": "native", "entry": "frontend/app.js"}}
        report = ethos_qa.Report()
        row = ethos_qa.check_package(pkg, manifest, "http://unused.invalid", (1, 0, 0), report)
        return row, [r for r in report.rows if r["rule"] == "S16"]


class S16CssAwareTests(unittest.TestCase):
    def test_tokens_only_in_css_pass(self):
        row, findings = _check(ENTRY, {"styles.css": CSS_TOKENS})
        self.assertEqual(findings, [], f"unexpected S16 findings: {findings}")
        self.assertEqual(row["theme"], "own tokens (8) + 2 themes")

    def test_no_tokens_anywhere_errors(self):
        row, findings = _check(ENTRY, None)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["level"], "error")
        self.assertIn("no palette tokens", findings[0]["message"])
        self.assertEqual(row["theme"], "none")

    def test_entry_only_tokens_unchanged(self):
        entry = ENTRY + (
            ":root{--tk-bg:#fff;--tk-panel:#f4f5f7;--tk-text:#1f2430;"
            "--tk-text-2:#4b5563;--tk-muted:#5b6472;--tk-border:#e3e5e8;"
            "--tk-accent:#2563eb;--tk-surface:#eee;}\n"
            ":root.dark{--tk-bg:#111827;}\n"
        )
        row, findings = _check(entry, None)
        self.assertEqual(findings, [], f"unexpected S16 findings: {findings}")
        self.assertTrue(row["theme"].startswith("own tokens (8)"))

    def test_entry_only_host_vars_still_warn(self):
        row, findings = _check(ENTRY_HOST_VARS, None)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["level"], "warn")
        self.assertIn("host variables", findings[0]["message"])
        self.assertTrue(row["theme"].startswith("host tokens"))


if __name__ == "__main__":
    unittest.main()
