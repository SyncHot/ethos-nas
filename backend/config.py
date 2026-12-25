"""EthOS NAS — Central configuration via environment variables."""

import logging
import os
import secrets
from pathlib import Path

# The value shipped in the repo. Hitting it in production means every token is
# forgeable — main.py checks for it at startup and raises a notification event.
DEFAULT_JWT_SECRET = "change-this-in-production"
APP_VERSION = "2.58.68"

# Checkout root (…/ethos-nas). APK locations resolve from here instead of a
# hardcoded home directory, so a clone works for any user.
INSTALL_DIR = Path(__file__).resolve().parent.parent
# Developer checkouts of the Android apps live next to this repo. Only used as
# a last-resort search path; on a server it resolves to nothing.
DEV_COMPOSE_DIR = Path.home() / "apps" / "compose"

# Ed25519 public key (base64) of the offline release key. It signs both the
# package catalog and the core release index; the matching private key never
# leaves the maintainer's machine. Spec: docs/updates.md.
RELEASE_PUBKEY_B64 = "sXiL7v0droY2BVyttuDt0Bqq6jB7MpknylJo+/iavqE="


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines from `<repo>/.env` (0600) without overriding real env.

    Operators can keep secrets out of the unit file: `ETHOS_JWT_SECRET=...`.
    Real environment variables always win, so systemd still has the last word.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


_load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _bootstrap_jwt_secret() -> None:
    """Make sure a real JWT secret exists, generating one when unset.

    The systemd unit ships with `ETHOS_JWT_SECRET` commented out, so an install
    that never configured one would otherwise sign tokens with the public
    placeholder. Rather than refusing to start (which turns an upgrade into an
    outage) or silently accepting a forgeable key, a random secret is generated
    once and persisted next to the other runtime state (0600, service user).

    Precedence: real environment value → `.env` file → persisted secret →
    generated secret. `ETHOS_DEBUG=true` and `ETHOS_ALLOW_INSECURE=1` keep the
    old behaviour for development and throwaway boxes.
    """
    if os.getenv("ETHOS_JWT_SECRET"):
        return
    if os.getenv("ETHOS_DEBUG", "false").lower() == "true":
        return
    if os.getenv("ETHOS_ALLOW_INSECURE", "false").lower() in ("1", "true", "yes", "on"):
        return
    data_dir = Path(os.getenv("ETHOS_DATA_DIR", str(Path(__file__).parent / "data")))
    secret_file = data_dir / "jwt_secret"
    try:
        if secret_file.is_file():
            stored = secret_file.read_text(encoding="utf-8").strip()
            if stored:
                os.environ["ETHOS_JWT_SECRET"] = stored
                return
        generated = secrets.token_hex(32)
        data_dir.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(generated + "\n", encoding="utf-8")
        os.chmod(secret_file, 0o600)
        os.environ["ETHOS_JWT_SECRET"] = generated
    except OSError:
        # Unwritable data dir (e.g. a read-only test fixture): leave the value
        # unset — main.py treats the placeholder as a hard startup error unless
        # ETHOS_ALLOW_INSECURE is set.
        return


_bootstrap_jwt_secret()


_log = logging.getLogger("ethos-nas.config")


def _env_number(name: str, cast, default, minimum=None, maximum=None):
    """Read one numeric setting, falling back to *default* on a bad value.

    A typo in the unit file or `.env` (empty string, garbage, negative or zero
    interval, percentage outside 0-100) must neither crash the import nor
    misbehave silently: log a WARNING and use the documented default instead
    (#19). Bounds are inclusive.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = cast(raw.strip())
    except (TypeError, ValueError):
        _log.warning("Invalid %s=%r, using default %r", name, raw, default)
        return default
    too_low = minimum is not None and value < minimum
    too_high = maximum is not None and value > maximum
    if too_low or too_high:
        lo = "-inf" if minimum is None else minimum
        hi = "inf" if maximum is None else maximum
        _log.warning("%s=%r outside [%s, %s], using default %r", name, raw, lo, hi, default)
        return default
    return value


def _env_int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    """Integer setting with optional inclusive bounds (#19)."""
    return _env_number(name, int, default, minimum, maximum)


def _env_float(name: str, default: float, minimum: float | None = None, maximum: float | None = None) -> float:
    """Float setting with optional inclusive bounds (#19)."""
    return _env_number(name, float, default, minimum, maximum)


class Settings:
    HOST: str = os.getenv("ETHOS_HOST", "0.0.0.0")
    PORT: int = _env_int("ETHOS_PORT", 9000, 1, 65535)
    DEBUG: bool = os.getenv("ETHOS_DEBUG", "false").lower() == "true"
    # Explicit opt-in to run with the built-in JWT secret. Without it the app
    # logs at CRITICAL and raises a Notification Center error at startup — but
    # still starts, so an upgrade never takes an existing install down.
    ALLOW_INSECURE: bool = os.getenv("ETHOS_ALLOW_INSECURE", "false").lower() == "true"
    ALLOWED_ORIGINS: list[str] = [
        o.strip() for o in os.getenv("ETHOS_CORS_ORIGINS", "http://localhost,http://127.0.0.1").split(",") if o.strip()
    ]
    STATS_INTERVAL: float = 2.0  # WebSocket tick (seconds)
    JWT_SECRET: str = os.getenv("ETHOS_JWT_SECRET", DEFAULT_JWT_SECRET)
    JWT_EXPIRY_HOURS: int = 24
    # FFmpeg -loglevel for remux/thumbnail jobs. Keep "error" in production;
    # set ETHOS_FFMPEG_LOGLEVEL=info while debugging media pipelines.
    FFMPEG_LOGLEVEL: str = os.getenv("ETHOS_FFMPEG_LOGLEVEL", "error")

    # Directory for JSON state stores (notifications, health monitor, …).
    # Overridable so a second instance (e.g. a test server on another port)
    # can run fully isolated from the production data files.
    DATA_DIR: Path = Path(os.getenv("ETHOS_DATA_DIR", str(Path(__file__).parent / "data")))

    # Recycle bin on the item's own filesystem. DATA_DIR usually lives on the
    # system SSD, so moving a movie from an external/USB volume into
    # ``DATA_DIR/trash`` copies every byte across disks (and doubles the space).
    # When enabled, a delete from a *different* filesystem renames the item into
    # ``<mount>/.@Recycle/<user>`` — instant, no bytes moved — and that bin is
    # registered in ``DATA_DIR/trash_volumes.json`` so Trash/restore/retention
    # still find it. Set ``ETHOS_TRASH_VOLUME_LOCAL=0`` to keep everything under
    # DATA_DIR.
    TRASH_VOLUME_LOCAL: bool = os.getenv("ETHOS_TRASH_VOLUME_LOCAL", "true").lower() in ("1", "true", "yes", "on")

    # ── First-run setup ("claim this appliance") ────────────────────────────
    # The OS image writes this state file from ethos-firstboot (root). It holds
    # the claim code printed on the appliance's screen and the account the image
    # provisioned; while it exists without `claimed_at` the web UI offers the
    # setup wizard instead of the login form.
    SETUP_STATE_FILE: Path = Path(os.getenv("ETHOS_SETUP_STATE", "/etc/ethos-nas/setup.json"))
    # Only this helper may touch the password database (chpasswd needs root).
    # When the path is overridden (tests) it is executed directly, without sudo.
    SET_PASSWORD_HELPER: str = os.getenv("ETHOS_SET_PASSWORD_HELPER", "/usr/local/bin/ethos-set-password")
    SET_PASSWORD_VIA_SUDO: bool = not os.getenv("ETHOS_SET_PASSWORD_HELPER")

    # Linux account lifecycle (routers/users.py → deploy/ethos-user-accounts).
    # Same contract as SET_PASSWORD_HELPER: an overridden path (tests) runs
    # directly; production goes through the root-owned argument-free sudo rule.
    USER_ACCOUNTS_HELPER: str = os.getenv("ETHOS_USER_ACCOUNTS_HELPER", "/usr/local/bin/ethos-user-accounts")
    USER_ACCOUNTS_VIA_SUDO: bool = not os.getenv("ETHOS_USER_ACCOUNTS_HELPER")

    # Offsite backup replication (services/backup_remote.py). Credentials stay in
    # rclone's own config; the API never reads or returns it.
    RCLONE_CONFIG: str = os.getenv("ETHOS_RCLONE_CONFIG", "")

    # ── Packages repositories (services/package_repo.py) ────────────────────
    # Test-only: allow http://127.0.0.1 repos in isolated tests. Never enable
    # this on a real NAS.
    PACKAGES_ALLOW_INSECURE: bool = os.getenv("ETHOS_PACKAGES_ALLOW_INSECURE", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    # Allow catalog fetches from private/loopback addresses (LAN repos).
    PACKAGES_ALLOW_PRIVATE: bool = os.getenv("ETHOS_PACKAGES_ALLOW_PRIVATE", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    PACKAGES_MAX_INDEX_BYTES: int = _env_int("ETHOS_PACKAGES_MAX_INDEX_BYTES", 5 * 1024 * 1024)
    PACKAGES_MAX_MANIFEST_BYTES: int = _env_int("ETHOS_PACKAGES_MAX_MANIFEST_BYTES", 2 * 1024 * 1024)
    PACKAGES_MAX_ARTIFACT_BYTES: int = _env_int("ETHOS_PACKAGES_MAX_ARTIFACT_BYTES", 256 * 1024 * 1024)
    PACKAGES_TTL_SECONDS: int = _env_int("ETHOS_PACKAGES_TTL_SECONDS", 900, minimum=1)
    # Refuse install/update when the data filesystem has less than this reserve.
    PACKAGES_MIN_FREE_MB: int = _env_int("ETHOS_PACKAGES_MIN_FREE_MB", 2048)
    # Filesystem `docker info` reports as Docker Root Dir; auto-detected when empty
    # (images do not live under DATA_DIR, so both reserves are checked).
    PACKAGES_DOCKER_ROOT: str = os.getenv("ETHOS_PACKAGES_DOCKER_ROOT", "")
    # `docker compose pull` gets its own, longer budget (#52): `up -d` blocks on
    # the image pull inside the shared 300 s COMPOSE_TIMEOUT otherwise, so big
    # images or a throttled registry link fail the whole install.
    PACKAGE_PULL_TIMEOUT: int = _env_int("ETHOS_PACKAGE_PULL_TIMEOUT", 900, minimum=60)
    # Background check for package updates (services/package_update_service.py).
    PACKAGES_UPDATE_CHECK: bool = os.getenv("ETHOS_PACKAGES_UPDATE_CHECK", "true").lower() in ("1", "true", "yes", "on")
    PACKAGES_UPDATE_CHECK_HOURS: float = _env_float("ETHOS_PACKAGES_UPDATE_CHECK_HOURS", 6.0, minimum=0.1)
    # Container-health monitor (services/package_health_service.py).
    PACKAGES_HEALTH_CHECK: bool = os.getenv("ETHOS_PACKAGES_HEALTH_CHECK", "true").lower() in ("1", "true", "yes", "on")
    PACKAGES_HEALTH_INTERVAL_SECONDS: int = _env_int("ETHOS_PACKAGES_HEALTH_INTERVAL_SECONDS", 90, minimum=1)
    # Seed the official signed source on a fresh install. Tests set this to 0
    # so they never depend on GitHub availability.
    PACKAGES_DEFAULT_SOURCE: bool = os.getenv("ETHOS_PACKAGES_DEFAULT_SOURCE", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    PACKAGES_DEFAULT_SOURCE_NAME: str = os.getenv("ETHOS_PACKAGES_DEFAULT_SOURCE_NAME", "EthOS Community Packages")
    PACKAGES_DEFAULT_SOURCE_URL: str = os.getenv(
        "ETHOS_PACKAGES_DEFAULT_SOURCE_URL",
        "https://raw.githubusercontent.com/SyncHot/ethos-packages/main/index.json",
    )
    PACKAGES_DEFAULT_SOURCE_KEY: str = os.getenv(
        "ETHOS_PACKAGES_DEFAULT_SOURCE_KEY",
        RELEASE_PUBKEY_B64,
    )

    # ── Core update check (services/update_service.py, docs/updates.md) ─────
    # Reads a signed release index published from the public repository. This
    # is the *check* path only: nothing is installed from here.
    UPDATE_ENABLED: bool = os.getenv("ETHOS_UPDATE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
    UPDATE_INDEX_URL: str = os.getenv(
        "ETHOS_UPDATE_INDEX_URL",
        "https://raw.githubusercontent.com/SyncHot/ethos-nas/master/releases/index.json",
    )
    UPDATE_PUBKEY: str = os.getenv("ETHOS_UPDATE_PUBKEY", RELEASE_PUBKEY_B64)
    # Root helper installed by setup_scripts/setup_service.sh (argument-free sudo).
    UPDATE_HELPER: str = os.getenv("ETHOS_UPDATE_HELPER", "/usr/local/bin/ethos-update")
    UPDATE_MAX_INDEX_BYTES: int = _env_int("ETHOS_UPDATE_MAX_INDEX_BYTES", 256 * 1024)
    # A cached result younger than this is returned without a network round-trip.
    UPDATE_TTL_SECONDS: int = _env_int("ETHOS_UPDATE_TTL_SECONDS", 3600, minimum=1)
    # Background check cadence (the first run happens one interval after start).
    UPDATE_CHECK_HOURS: float = _env_float("ETHOS_UPDATE_CHECK_HOURS", 24.0, minimum=0.1)
    # Browser-extension fallback for Settings → Updates: the extension repo's
    # release workflow publishes the stable `ethos-nas-downloader.zip` asset on
    # every vX.Y.Z tag, so this link survives versions. A zip deployed under
    # `apks/extension/` is preferred (served by the NAS, shows its version).
    EXTENSION_DOWNLOAD_URL: str = os.getenv(
        "ETHOS_EXTENSION_DOWNLOAD_URL",
        "https://github.com/SyncHot/ethos-nas-chrome-extensions/releases/latest/download/ethos-nas-downloader.zip",
    )

    # ── OS package updates (services/os_update_service.py, docs/os-updates.md) ─
    # Ubuntu apt upgrades of the *current release only*: no release upgrade, no
    # snap. The backend never runs apt itself — it calls the root-owned helper
    # `ethos-os-update check|apply`, which accepts no other arguments.
    OS_UPDATE_ENABLED: bool = os.getenv("ETHOS_OS_UPDATE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
    OS_UPDATE_HELPER: str = os.getenv("ETHOS_OS_UPDATE_HELPER", "/usr/local/bin/ethos-os-update")
    # Tests point OS_UPDATE_HELPER at a fixture script and run it directly.
    OS_UPDATE_VIA_SUDO: bool = not os.getenv("ETHOS_OS_UPDATE_HELPER")
    OS_UPDATE_TTL_SECONDS: int = _env_int("ETHOS_OS_UPDATE_TTL_SECONDS", 3600, minimum=1)
    OS_UPDATE_CHECK_HOURS: float = _env_float("ETHOS_OS_UPDATE_CHECK_HOURS", 24.0, minimum=0.1)
    OS_UPDATE_CHECK_TIMEOUT: int = _env_int("ETHOS_OS_UPDATE_CHECK_TIMEOUT", 180, minimum=1)

    # ── OS image (A/B) updates (services/os_image_service.py) ───────────────
    # Signed ethos-os-release index with a slot-agnostic rootfs artifact. The
    # backend downloads; the root helper ethos-os-image writes the standby slot.
    OS_IMAGE_ENABLED: bool = os.getenv("ETHOS_OS_IMAGE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
    OS_IMAGE_INDEX_URL: str = os.getenv(
        "ETHOS_OS_IMAGE_INDEX_URL",
        "https://raw.githubusercontent.com/SyncHot/ethos-os-release/main/releases/index.json",
    )
    OS_IMAGE_PUBKEY: str = os.getenv("ETHOS_OS_IMAGE_PUBKEY", RELEASE_PUBKEY_B64)
    OS_IMAGE_HELPER: str = os.getenv("ETHOS_OS_IMAGE_HELPER", "/usr/local/bin/ethos-os-image")
    # Tests point OS_IMAGE_HELPER at a fixture script and run it directly.
    OS_IMAGE_VIA_SUDO: bool = not os.getenv("ETHOS_OS_IMAGE_HELPER")
    OS_IMAGE_TTL_SECONDS: int = _env_int("ETHOS_OS_IMAGE_TTL_SECONDS", 3600, minimum=1)
    OS_IMAGE_CHECK_HOURS: float = _env_float("ETHOS_OS_IMAGE_CHECK_HOURS", 24.0, minimum=0.1)
    OS_IMAGE_MAX_BYTES: int = _env_int("ETHOS_OS_IMAGE_MAX_BYTES", 4 * 1024 * 1024 * 1024)

    # ── System Health Monitor (services/health_monitor_service.py) ───────────
    # How often the background checker runs (seconds).
    HEALTH_CHECK_INTERVAL: int = _env_int("ETHOS_HEALTH_CHECK_INTERVAL", 300, minimum=1)
    # Warn when any real mount's usage reaches this percent.
    DISK_WARN_PERCENT: float = _env_float("ETHOS_DISK_WARN_PERCENT", 90.0, 0, 100)
    # Clear the alert (and emit a recovery event) once usage drops below this
    # percent. Kept below DISK_WARN_PERCENT for hysteresis so a disk hovering
    # at the threshold doesn't flap between warning and recovered.
    DISK_RECOVER_PERCENT: float = _env_float("ETHOS_DISK_RECOVER_PERCENT", 85.0, 0, 100)
    # While a condition persists, re-alert at most once per this many seconds
    # (default 6 h) so a full disk doesn't spam the Notification Center.
    HEALTH_ALERT_COOLDOWN: int = _env_int("ETHOS_HEALTH_ALERT_COOLDOWN", 21600, minimum=1)
    # RAM usage thresholds for the memory-pressure check (same semantics as
    # the disk pair; overridable at runtime via PUT /api/health/config).
    MEMORY_WARN_PERCENT: float = _env_float("ETHOS_MEMORY_WARN_PERCENT", 90.0, 0, 100)
    MEMORY_RECOVER_PERCENT: float = _env_float("ETHOS_MEMORY_RECOVER_PERCENT", 85.0, 0, 100)

    # Temperature warning threshold (°C) for any sensor; recovery is fixed at
    # warn − 5°C (health_monitor_service.TEMP_HYSTERESIS_C).
    TEMP_WARN_CELSIUS: float = _env_float("ETHOS_TEMP_WARN_CELSIUS", 85.0)
    # Swap warning threshold (percent of swap used) for the health monitor.
    SWAP_WARN_PERCENT: float = _env_float("ETHOS_SWAP_WARN_PERCENT", 50.0, 0, 100)
    SWAP_RECOVER_PERCENT: float = _env_float("ETHOS_SWAP_RECOVER_PERCENT", 40.0, 0, 100)

    # ── Memory-pressure guard (services/pressure_guard.py) ──────────────────
    # A 15 s sampler turns "the box is nearly out of memory" into a pause of
    # heavy background work *before* systemd-oomd/the kernel pick a victim.
    PRESSURE_CHECK_INTERVAL: float = _env_float("ETHOS_PRESSURE_CHECK_INTERVAL", 15.0, minimum=0.1)
    # PSI source; tests point this at a fixture file.
    PRESSURE_FILE: str = os.getenv("ETHOS_PRESSURE_FILE", "/proc/pressure/memory")
    # Soft pressure: log only. Hard: heavy work refuses to start until it clears.
    PRESSURE_SOFT_AVAILABLE_PCT: float = _env_float("ETHOS_PRESSURE_SOFT_AVAILABLE_PCT", 8.0, 0, 100)
    PRESSURE_HARD_AVAILABLE_PCT: float = _env_float("ETHOS_PRESSURE_HARD_AVAILABLE_PCT", 4.0, 0, 100)
    PRESSURE_SOFT_PSI_SOME: float = _env_float("ETHOS_PRESSURE_SOFT_PSI_SOME", 25.0, 0, 100)
    PRESSURE_HARD_PSI_FULL: float = _env_float("ETHOS_PRESSURE_HARD_PSI_FULL", 10.0, 0, 100)
    # How long a queued render may wait for pressure to clear before failing.
    PRESSURE_WAIT_SECONDS: int = _env_int("ETHOS_PRESSURE_WAIT_SECONDS", 300, minimum=1)

    # ── Child process limits (services/child_limits.py) ─────────────────────
    # RLIMIT_AS (MiB) applied to spawned media processes so a runaway encode
    # fails cleanly instead of being the kernel's OOM victim. 0 disables.
    CHILD_RENDER_MEM_LIMIT_MB: int = _env_int("ETHOS_RENDER_MEM_LIMIT_MB", 3072)
    CHILD_PROBE_MEM_LIMIT_MB: int = _env_int("ETHOS_PROBE_MEM_LIMIT_MB", 1024)
    CHILD_THUMB_MEM_LIMIT_MB: int = _env_int("ETHOS_THUMB_MEM_LIMIT_MB", 512)
    # nice level for background media work (0 = do not renice).
    CHILD_NICE: int = _env_int("ETHOS_CHILD_NICE", 10)

    # ── Network throughput history (services/net_stats_service.py) ───────────
    # How often the sampler records total RX/TX counters (seconds).
    NET_STATS_INTERVAL: int = _env_int("ETHOS_NET_STATS_INTERVAL", 60, minimum=1)

    # ── LAN/Wi-Fi selection (services/network_manager_service.py) ────────────
    # Root helper installed by setup_scripts/setup_service.sh (argument-free
    # sudo rule; JSON request on stdin, Wi-Fi passwords never in argv).
    # Tests point ETHOS_NETWORK_HELPER at a fixture helper and run it directly.
    NETWORK_HELPER: str = os.getenv("ETHOS_NETWORK_HELPER", "/usr/local/bin/ethos-network")
    NETWORK_VIA_SUDO: bool = not os.getenv("ETHOS_NETWORK_HELPER")
    NETWORK_HELPER_TIMEOUT: int = _env_int("ETHOS_NETWORK_HELPER_TIMEOUT", 100, minimum=5)
    NETWORK_SCAN_CACHE_SECONDS: int = _env_int("ETHOS_NETWORK_SCAN_CACHE_SECONDS", 10, minimum=0)

    # ── Downloads: tb7.pl multihoster (services/tb7.py) ──────────────────────
    # Override only for tests/development (a local fixture server); production
    # always talks to the real site.
    TB7_BASE_URL: str = os.getenv("ETHOS_TB7_BASE", "https://tb7.pl")

    # ── Android APK delivery (routers/updates.py) ────────────────────────────
    # Per-app search order; the newest (version_code, mtime) wins.
    #   • `apks/<app>/` inside the install dir is the deployed location — every
    #     app's build.sh copies the APK + sidecar manifest there.
    #   • The `~/apps/compose/ethos-<app>/` entries are a developer-checkout
    #     convenience only (Gradle output dir); they don't exist on a server.
    APK_DEFAULTS: dict[str, list[str]] = {
        "moments": [
            str(INSTALL_DIR / "apks" / "moments" / "app-release.apk"),
            str(INSTALL_DIR / "apks" / "moments" / "app-debug.apk"),
            str(DEV_COMPOSE_DIR / "ethos-moments/app/build/outputs/apk/release/app-release.apk"),
            str(DEV_COMPOSE_DIR / "ethos-moments/app/build/outputs/apk/debug/app-debug.apk"),
        ],
        "music": [
            str(INSTALL_DIR / "apks" / "music" / "app-release.apk"),
            str(INSTALL_DIR / "apks" / "music" / "app-debug.apk"),
            str(DEV_COMPOSE_DIR / "ethos-music/app/build/outputs/apk/release/app-release.apk"),
            str(DEV_COMPOSE_DIR / "ethos-music/app/build/outputs/apk/debug/app-debug.apk"),
        ],
        "video": [
            str(INSTALL_DIR / "apks" / "video" / "app-release.apk"),
            str(INSTALL_DIR / "apks" / "video" / "app-debug.apk"),
            str(DEV_COMPOSE_DIR / "ethos-video/app/build/outputs/apk/release/app-release.apk"),
            str(DEV_COMPOSE_DIR / "ethos-video/app/build/outputs/apk/debug/app-debug.apk"),
        ],
    }
    # Explicit override per app (ETHOS_MOMENTS_APK_PATH …).
    APK_PATHS: dict[str, str] = {
        app: os.getenv(f"ETHOS_{app.upper()}_APK_PATH", "") for app in ("moments", "music", "video")
    }

    # ── Browser extension delivery (routers/updates.py) ──────────────────────
    # `apks/extension/` inside the install dir is the deployed location — the
    # extension repo's `package.py` output (ethos-nas-downloader-<x.y.z>.zip)
    # is copied there. The developer-checkout dist dir is a convenience only.
    # The newest semantic version wins; ETHOS_EXTENSION_ZIP_PATH (file or dir)
    # overrides both.
    EXTENSION_DIRS: list[str] = [
        str(INSTALL_DIR / "apks" / "extension"),
        str(DEV_COMPOSE_DIR / "ethos-nas-chrome-extensions" / "dist"),
    ]
    EXTENSION_ZIP_PATH: str = os.getenv("ETHOS_EXTENSION_ZIP_PATH", "")

    # systemd unit that runs EthOS itself (self-management router).
    SERVICE_UNIT: str = os.getenv("ETHOS_SERVICE_UNIT", "ethos-nas.service")

    # ── Terminal persistence (routers/terminal.py, deploy/ethos-terminal.service) ─
    # Socket of the dedicated tmux server that outlives ethos-nas restarts. The
    # NAS unit runs KillMode=mixed, so a tmux server spawned by the backend dies
    # with it; ethos-terminal.service keeps one in its own cgroup on this socket.
    # When neither the socket nor its directory exists (unit not installed) the
    # router falls back to tmux's default socket — the pre-unit behaviour.
    TMUX_SOCKET: str = os.getenv("ETHOS_TMUX_SOCKET", "/run/ethos-terminal/tmux.sock")

    # ── Retention (services/retention_service.py) ────────────────────────────
    # How often the sweep runs (seconds, minimum 300).
    RETENTION_INTERVAL: int = _env_int("ETHOS_RETENTION_INTERVAL", 21600, minimum=1)
    # Abandoned chunked uploads and playback transcodes older than this go away.
    TEMP_CHUNK_TTL_HOURS: int = _env_int("ETHOS_TEMP_CHUNK_TTL_HOURS", 24, minimum=1)
    # File Manager recycle bin retention.
    TRASH_RETENTION_DAYS: int = _env_int("ETHOS_TRASH_RETENTION_DAYS", 30, minimum=1)
    # Orphan *.part files left next to destinations by cancelled uploads or
    # killed copies (#17): the retention sweeper reaps regular files older
    # than this from PART_SWEEP_ROOTS. An empty root list disables the reap.
    PART_FILE_MAX_AGE_HOURS: int = _env_int("ETHOS_PART_FILE_MAX_AGE_HOURS", 24, minimum=1)
    PART_SWEEP_ROOTS: str = os.getenv("ETHOS_PART_SWEEP_ROOTS", "/home,/mnt,/media")

    # ── Disk Cleaner (services/disk_clean_service.py) ────────────────────────
    # Wall-clock budget for one cleanup-suggestion sweep, in seconds (#483).
    DISK_CLEAN_SUGGESTION_BUDGET_S: float = _env_float(
        "ETHOS_DISK_CLEAN_SUGGESTION_BUDGET", 20.0, minimum=1)

    # Upload guard (audit S7): refuse uploads that would drop the target
    # filesystem below this floor — a full disk corrupts json_store/SQLite
    # writes NAS-wide, so one account must not be able to cause it.
    UPLOAD_MIN_FREE_MB: int = _env_int("ETHOS_UPLOAD_MIN_FREE_MB", 512)
    # LRU caps for the two thumbnail caches.
    THUMB_CACHE_MAX_FILES: int = _env_int("ETHOS_THUMB_CACHE_MAX_FILES", 20000)
    VIDEO_THUMB_CACHE_MAX_FILES: int = _env_int("ETHOS_VIDEO_THUMB_CACHE_MAX_FILES", 5000)
    # Concurrent video thumbnail workers. Each ffmpeg run is capped to two
    # decode threads and runs niced/idle-IO, so 2 keeps large HEVC files from
    # eating the box while still draining a folder in the background.
    VIDEO_THUMB_CONCURRENCY: int = _env_int("ETHOS_VIDEO_THUMB_CONCURRENCY", 2)

    # ── Subtitle auto-fetch (services/subtitle_service.py, issue #160) ──────
    # Provider: OpenSubtitles.com REST API v5. The API key is optional — without
    # it the search/fetch endpoints answer 503 with a human-readable detail and
    # sibling subtitles keep working as before. The key is read here only, never
    # logged and never returned by any endpoint.
    SUBTITLE_API_KEY: str = os.getenv("ETHOS_SUBTITLE_API_KEY", "").strip()
    # Language preference for subtitle search (passed to the provider as-is).
    SUBTITLE_LANGUAGE: str = os.getenv("ETHOS_SUBTITLE_LANGUAGE", "en").strip().lower() or "en"
    # Cap on cached fetched subtitles (files under <DATA_DIR>/subtitles/).
    SUBTITLE_CACHE_MAX_FILES: int = _env_int("ETHOS_SUBTITLE_CACHE_MAX_FILES", 200, minimum=1)

    # ── Unified log store (services/log_service.py, docs/logs.md) ────────────
    # In-memory ring size (entries), per-file size cap and generation count.
    # 5000 × 1 MiB × 5 keeps the viewer useful while capping the disk at ~5 MiB.
    LOG_RING_SIZE: int = _env_int("ETHOS_LOG_RING_SIZE", 5000)
    LOG_MAX_BYTES: int = _env_int("ETHOS_LOG_MAX_BYTES", 1024 * 1024)
    LOG_FILES: int = _env_int("ETHOS_LOG_FILES", 5)
    # Identical events inside this window are folded into one row with `count`.
    LOG_DEDUPE_WINDOW: float = _env_float("ETHOS_LOG_DEDUPE_WINDOW", 30.0, minimum=0.1)
    # Browser/package ingest budget per user (events per minute).
    LOG_INGEST_PER_MIN: int = _env_int("ETHOS_LOG_INGEST_PER_MIN", 120, minimum=1)
    # Base level for the Python loggers (debug | info | warning | error).
    LOG_LEVEL: str = os.getenv("ETHOS_LOG_LEVEL", "info").lower()

    # ── State snapshots (services/config_archive.py) ─────────────────────────
    # Daily archive of every JSON store + gallery index in <DATA_DIR>/snapshots/.
    CONFIG_SNAPSHOT_ENABLED: bool = os.getenv("ETHOS_CONFIG_SNAPSHOT", "1") not in ("0", "false", "False")
    CONFIG_SNAPSHOT_INTERVAL: int = _env_int("ETHOS_CONFIG_SNAPSHOT_INTERVAL", 86400, minimum=1)
    CONFIG_SNAPSHOT_KEEP: int = _env_int("ETHOS_CONFIG_SNAPSHOT_KEEP", 7)

    # ── UPS / NUT status (services/ups_service.py, #179) ─────────────────────
    # Path to the NUT client binary probed read-only by GET /api/system/ups.
    # EthOS never installs or configures NUT — it only reports what `upsc` says.
    # Tests point this at a fake `upsc` script (ETHOS_UPSC_BIN) to cover both
    # the present and absent states without NUT on the test host.
    UPS_UPSC_BIN: str = os.getenv("ETHOS_UPSC_BIN", "upsc")


settings = Settings()
