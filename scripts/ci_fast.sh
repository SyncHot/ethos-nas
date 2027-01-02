#!/usr/bin/env bash
# Fast CI gate shared by GitHub Actions (.github/workflows/ci.yml) and the
# Forgejo pipeline (.forgejo/workflows/ci.yml) — one list, no drift.
#
# Every test below boots its own isolated instance or needs no server.
# Run one test per process: `python a.py b.py` only executes a.py.
# Needs ETHOS_TEST_PASSWORD in the environment (tests skip auth-only paths
# when it is unset, same as the GitHub workflow).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
PYTHON="${PYTHON:-python}"

# Cheap static audit: no new host-only test patterns (baseline checked in).
echo ""
echo "=== scripts/check_test_portability.py"
"$PYTHON" scripts/check_test_portability.py

echo ""
echo "=== scripts/check_i18n.py"
"$PYTHON" scripts/check_i18n.py

for t in tests/test_stores.py \
    tests/test_store_migrations.py \
    tests/test_task_registry.py \
    tests/test_task_detach_guard.py \
    tests/test_graceful_shutdown.py \
    tests/test_pressure_guard.py \
    tests/test_child_limits.py \
    tests/test_startup_guard.py \
    tests/test_retention.py \
    tests/test_disk_clean.py \
    tests/test_trash_service.py \
    tests/test_trash_multiuser_api.py \
    tests/test_file_versions.py \
    tests/test_logging_convention.py \
    tests/test_logging_ui.py \
    tests/test_i18n_guard.py \
    tests/test_user_preferences_i18n.py \
    tests/test_ethos_pack_i18n.py \
    tests/test_package_i18n_schema.py \
    tests/test_log_service.py \
    tests/test_update_service.py \
    tests/test_update_helper.py \
    tests/test_requirements_lock.py \
    tests/test_pyright_gate.py \
    tests/test_release_auto.py \
    tests/test_pack_auto.py \
    tests/test_logs_api.py \
    tests/test_logs_ws.py \
    tests/test_stats_ws.py \
    tests/test_surveillance_ws.py \
    tests/test_security_invariants.py \
    tests/test_sync_api.py \
    tests/test_router_smoke.py \
    tests/test_video_engine.py \
    tests/test_video_render.py \
    tests/test_video_hls.py \
    tests/test_video_library.py \
    tests/test_video_api.py \
    tests/test_video_metadata.py \
    tests/test_tmdb.py \
    tests/test_config_export.py \
    tests/test_config_snapshot_robustness.py \
    tests/test_desktop_trash.py \
    tests/test_desktop_icons_ui.py \
    tests/test_taskbar_focus.py \
    tests/test_part_cleanup.py \
    tests/test_frontend_escaping.py \
    tests/test_frontend_size_budget.py \
    tests/test_podcast_feed.py \
    tests/test_music_search_service.py \
    tests/test_music_catalog_api.py \
    tests/test_music_stream_proxy.py \
    tests/test_pwa_assets.py \
    tests/test_poller.py \
    tests/test_shares_service.py \
    tests/test_shares_acl.py \
    tests/test_shares_accounts.py \
    tests/test_shares_accounts_api.py \
    tests/test_samba_accounts_helper.py \
    tests/test_user_accounts_helper.py \
    tests/test_users_api.py \
    tests/test_downloads.py \
    tests/test_qb_compat.py \
    tests/test_bencode.py \
    tests/test_debrid_service.py \
    tests/test_download_config.py \
    tests/test_download_tasks.py \
    tests/test_download_nzb.py \
    tests/test_download_transfer.py \
    tests/test_rss_service.py \
    tests/test_ws_contract.py \
    tests/test_ui_states.py \
    tests/test_upload_status_ui.py \
    tests/test_progress_ui.py \
    tests/test_notification_ui.py \
    tests/test_notifications_ws.py \
    tests/test_notification_delivery.py \
    tests/test_delete_ux.py \
    tests/test_delete_edge_cases.py \
    tests/test_video_thumb_pipeline.py \
    tests/test_video_player_teardown.py \
    tests/test_a11y.py \
    tests/test_reboot_error_toast.py \
    tests/test_package_proxy_error.py \
    tests/test_package_core_state.py \
    tests/test_skills_index.py \
    tests/test_tooling_scripts.py \
    tests/test_app_ui.py \
    tests/test_card_shell.py \
    tests/test_ups_api.py \
    tests/test_shutdown_policy_api.py \
    tests/test_ddns_api.py \
    tests/test_storage_api.py; do
    echo ""
    echo "=== $t"
    "$PYTHON" "$t"
done

echo ""
echo "fast suite OK ($(date -u +%FT%TZ))"
