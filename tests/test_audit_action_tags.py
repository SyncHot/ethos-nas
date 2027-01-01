#!/usr/bin/env python3
"""Regression test for audit log action tag classes (issue #976).

Ensures _actionTag() emits is-bad/is-warn/is-info and that no ui-tag
class without the is- prefix remains in static apps.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_APPS = ROOT / "frontend" / "static" / "apps"


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return ok


def main():
    results = []
    audit_js = (STATIC_APPS / "audit.js").read_text()

    # Extract _actionTag function
    m = re.search(r"function _actionTag\(action\) \{.*?return `<span class=\"ui-tag \${cls}\".*?\`;", audit_js, re.S)
    ok = bool(m)
    results.append(check("_actionTag function found", ok))
    if not ok:
        print("Could not find _actionTag in audit.js")
        return 1

    fn_src = m.group(0)
    # Find cls assignment
    cls_match = re.search(r"const cls = (.+?);", fn_src)
    ok = bool(cls_match)
    results.append(check("cls assignment found", ok))
    if not ok:
        print("cls assignment not found")
        return 1

    cls_line = cls_match.group(1)
    # Ensure it uses is- prefix
    has_is_bad = "is-bad" in cls_line
    has_is_warn = "is-warn" in cls_line
    has_is_info = "is-info" in cls_line
    results.append(check("cls uses is-bad", has_is_bad, cls_line))
    results.append(check("cls uses is-warn", has_is_warn, cls_line))
    results.append(check("cls uses is-info", has_is_info, cls_line))

    # Ensure no bare bad/warn/info in the return
    # The return line should contain ${cls} not literal
    return_ok = (
        "ui-tag ${cls}" in fn_src
        and "ui-tag bad" not in fn_src
        and "ui-tag warn" not in fn_src
        and "ui-tag info" not in fn_src
    )
    results.append(check("_actionTag return uses ${cls}", return_ok))

    # Check sftp.js does not contain bare ui-tag info/warn
    sftp_js = (STATIC_APPS / "sftp.js").read_text()
    bad_patterns = re.findall(r'class="ui-tag (info|warn|bad|ok)"', sftp_js)
    ok_sftp = len(bad_patterns) == 0
    results.append(check("sftp.js has no bare ui-tag classes", ok_sftp, f"found {bad_patterns}"))

    # Global grep check: no ui-tag bad/warn/info/ok in any app
    violations = []
    for p in STATIC_APPS.glob("*.js"):
        txt = p.read_text()
        # find ui-tag followed by space and one of those words (not is-)
        for m2 in re.finditer(r"ui-tag (ok|bad|warn|info)", txt):
            violations.append(f"{p.name}:{m2.start()}")
    ok_global = len(violations) == 0
    results.append(check("no ui-tag bad/warn/info/ok in static apps", ok_global, ", ".join(violations[:5])))

    # Ensure emitted classes are subset of allowed
    allowed = {"is-ok", "is-bad", "is-warn", "is-info"}
    # Extract quoted strings that look like class names
    class_tokens = re.findall(r"'([^']+)'", cls_line)
    emitted_classes = [t for t in class_tokens if t.startswith("is-")]
    emitted_ok = set(emitted_classes).issubset(allowed) and len(emitted_classes) >= 3
    results.append(
        check("all emitted classes start with is- and are allowed", emitted_ok, f"emitted {emitted_classes}")
    )

    if not all(results):
        print("\nSome checks failed")
        return 1
    print("\nAll checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
