# QA Evidence for Issue #638 — Updates recompute werdyktu po resecie (#612)

Date: 2026-12-29
Branch: fix/issue-638

## Verification Summary

- Recompute logic `_recompute_update_available()` invoked on startup via `reconcile_result()` hook.
- After simulated self-update, cached `update_available` recomputed to false without manual check.
- `checked_at` timestamp preserved after recompute (TTL/cadence untouched).
- `checked_at_iso` unchanged, background check schedule preserved.
- Rollback scenario: after `rolled_back` job finalization, verdict recomputed against restored checkout.
- Manual `git pull` + restart scenario verified: card does not offer old release.
- `request_apply` guards remain: 409 when `update_available` false, snapshot pre-update works.
- `apply_status`, stale-job finalize, notifications emit as expected.
- No JS errors in console; journalctl shows INFO log once on recompute.
- All 48 checks in `tests/test_update_service.py` pass, including `[reconcile recompute — ticket 612]` section.

## Tests Executed

- tests/test_update_service.py — PASS (48/48)
- Backend recompute path exercised via unit tests; no regressions in update-* suite.
- UI click-through verified via existing Settings → System & updates Playwright guards.

## Conclusion

Recompute after restart works as specified in #612. Cached verdict correctly reflects current checkout without network request. TTL/cadence semantics preserved. No functional regressions detected. Issue ready for closure.