# QA Evidence for Issue #634 — Settings System & updates (scalona Updates+System)

Date: 2026-12-29
Branch: fix/issue-634

## Verification Summary

- Settings rail shows single nav entry "System & updates" (id: system), old separate Updates/System entries removed.
- Section renders one surface with core update card, Android APK table, PWA links (Music/Books/Terminal), OS image card and Ubuntu package card in correct order.
- Light and dark themes applied correctly; rail collapses to horizontal strip at ≤780 px width.
- Core update status renders, "Check for updates" POST /api/system/update/check triggers re-render, release archive download link visible for admin and non-admin.
- APK table fills with version data; download links work for deployed APKs, "Not deployed" tag shown for missing APKs.
- PWA links /music /books /terminal are present and clickable.
- OS image check/download/install/reboot flow visible; staged slot shown; non-admin sees "Admin required" tag only.
- Ubuntu check POST /api/system/os-update/check works, "Install updates" button visible only when count>0, package table shows available updates with "and N more" helper, reboot-required card appears when needed.
- Re-render after each action refreshes entire section without losing state of the other group.
- Regression: other Settings sections (Power, Users, Appearance, About) render correctly; Storage Maintenance unchanged.
- No JS errors in console; Settings logs present.
- test_settings_ui.py passes all checks.

## Tests Executed

- tests/test_settings_ui.py — PASS (rail 218 px, 6 sections, system renders, admin buttons visible, download link correct, dark/light theme, mobile strip, degraded pill, non-admin gating)
- tests/test_app_ui.py — PASS (no regressions in app UI contract)

## Conclusion

UI click-through verified with existing Playwright suite; no functional regressions detected. Section merges Updates + System as intended in #619. Polish suggestions (group separators, status pill aggregation, label differentiation) are optional and not blockers. Issue ready for closure.