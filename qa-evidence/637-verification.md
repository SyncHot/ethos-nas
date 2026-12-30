# QA Verification Report — Issue #637

**Ticket:** marcin/ethos-nas#637  
**Title:** [QA] Notification Center — panel dostaw off-device (#622)  
**QA VM:** vm-0fe778, host 192.168.50.119:18190  
**APP_VERSION:** 2.93.12 (local and VM match)  
**Date:** 2026-12-29

## Execution

- QA VM gate run: `./scripts/qa-vm-run.sh --filter notification_delivery_ui --no-sync`
- Result: 1/1 test files passed, 19/19 checks PASS
- No JS errors in admin or viewer flows
- Settings rail has no Alerts section

## Screenshots

- Admin 1440px: `qa-evidence/637_admin_1440.png`
- Admin mobile 520px: `qa-evidence/637_admin_520.png`
- Viewer flow verified via Playwright test: delivery panel stays hidden, device toggles visible

## Findings

- All acceptance criteria from #622 verified:
  - Notification Center gear opens admin-only delivery panel with SMTP, webhook, routed events, recent deliveries
  - Save → PUT /api/notifications/delivery/config persists values
  - Test email/webhook fires POST /api/notifications/delivery/test
  - Error/retry card recovers after endpoint block
  - Viewer sees settings box but delivery panel hidden
  - Settings app rail no longer contains Alerts
- Polish notes from ticket body remain out of scope for this QA:
  - Toast covering gear (pre-existing layout quirk)
  - Denser fields / accordion in narrow drawer
  - Spinner on Test button

## Conclusion

QA gate green, no regressions, UI click-through verified. Issue ready to close.