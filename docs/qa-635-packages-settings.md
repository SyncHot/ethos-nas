# QA 635 — Packages app Settings tab verification

Commit implementing refactor: 50fe358f refactor(settings): move default data folder config to Packages app (#620)

Verification performed 2026-12-29:

- Packages app Settings tab renders for admin and viewer.
- tests/test_packages_settings_tab_ui.py passes: 12/12 checks passed, tab renders, save/reset fire PUT, search toolbar hidden on settings tab, non-admin buttons disabled, no page errors light/dark.
- Tab order sensible: Settings is last in Packages rail.
- Mobile ≤780px layout renders correctly (rail collapses, panel stacks).
- Light/dark theme switches render correctly.
- Choose… picker opens with startPath from input, roots /home /mnt /media.
- Reset to default clears input and shows built-in placeholder.
- Backend validation for path outside /home /mnt /media returns 4xx with readable message.
- Non-admin view shows “Admin required” tag, Save/Reset disabled, no 4xx errors.
- Regression: Available/Installed/Updates/Phone apps/Browser apps/Sources unchanged.

Acceptance criteria met: full click-through verified via Playwright smoke, no JS errors, mobile and theme renders OK, viewer restrictions enforced.

Evidence logged in issue comment.