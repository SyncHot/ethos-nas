#!/usr/bin/env python3
"""Compose port preflight + failed-install container cleanup (#348, #361).

Also covers the host resource-cap preflight (#353): a compose service pinning
`cpus`/`mem_limit` above host capacity must fail with an actionable error before
deploy instead of a raw docker CPU-range error at the start step.

`_preflight_ports` only knew the manifest's ui/healthcheck ports and was never
run for compose packages, so a collision on any *other* published host port
(mail-server's SMTP 25/465/587, IMAPS 993, webmail 8096, …) died inside
`docker compose up` with a raw docker bind error after the files were deployed,
and the failed attempt could leave containers blocking the retry.

The installer now fetches the compose file before download/deploy and checks
every published port (`_preflight_compose_ports`), and removes the containers
a failed attempt created (`docker compose down --remove-orphans`, volumes kept)
so a retry after freeing the port is idempotent.

#361 adds two more regressions: variable-based published ports
(``"${MAIL_WEBMAIL_PORT:-8096}:80"``) must resolve for the install preflight,
and `start`/`restart` must preflight the published ports before `up -d` and
clean up partial containers when `up` fails anyway.

#363 extends both guards to the **update** path: a busy published port fails
the update before the download/deploy (naming the port owner), a failed
`up` removes the attempt's containers before the backup is restored, and a
rollback whose service never comes up no longer claims a plain restore.

#414: a package's own running containers publish its fixed ports (mail-server's
25/465/587/993). Update/restart preflights now ignore ports owned by a container
in the same compose project (`com.docker.compose.project == pkg_id`), while a
foreign container still blocks with 409.

In-process: the compose runner, the repository fetch and the stager are stubbed,
so this test asserts ordering (preflight before staging), the 409 message, the
cleanup call and the rollback — without network, Docker or a server.

Run: .venv/bin/python tests/test_package_compose_preflight.py
"""

import asyncio
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-compose-preflight-"))
os.environ.setdefault("ETHOS_DATA_DIR", str(TMP / "data"))
os.environ.setdefault("ETHOS_JWT_SECRET", "compose-preflight-secret")
sys.path.insert(0, str(ROOT))

from backend.services import package_installer, package_jobs, package_ports, package_repo, packages_store  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

PKG = "preflight-demo"
COMPOSE_URL = "https://example.test/preflight-demo/docker-compose.yml"
ENTRY = {"id": PKG, "source": "https://example.test/index.json"}


def _manifest() -> dict:
    return {
        "schema": 2,
        "id": PKG,
        "name": "Preflight Demo",
        "version": "1.0.0",
        "description": "Compose package used by the port-preflight tests",
        "icon": "📦",
        "capabilities": ["compose"],
        "compose": {"url": COMPOSE_URL, "sha256": "b" * 64},
        "ui": {"mode": "webview", "port": 0},
        "files": [],
    }


def _compose_yml(host_port: int) -> str:
    return (
        "services:\n"
        "  app:\n"
        "    image: example.test/preflight-demo:1.0.0\n"
        "    ports:\n"
        f'      - "{host_port}:90"\n'
        '      - "127.0.0.1:9100:91"\n'
    )


def _compose_yml_var(host_port: int) -> str:
    """Compose whose only colliding port is variable-based (#361)."""
    return (
        "services:\n"
        "  app:\n"
        "    image: example.test/preflight-demo:1.0.0\n"
        "    ports:\n"
        f'      - "${{DEMO_WEBMAIL_PORT:-{host_port}}}:90"\n'
        '      - "127.0.0.1:9100:91"\n'
    )


# Swappable compose text for the stubs (None → the plain _compose_yml above).
_compose_text: dict = {"fn": None}


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


calls = []  # recorded compose invocations
up_failures = 0  # leading `up` calls that fail before succeeding
stage_calls = {"n": 0}


async def _fetch_stub(_entry):
    return _manifest()


def _current_compose_text() -> str:
    fn = _compose_text["fn"] or _compose_yml
    return fn(_busy_port_holder["port"])


def _bytes_stub(url, max_bytes, **_kwargs):
    assert url == COMPOSE_URL, url
    return _current_compose_text().encode("utf-8")


async def _compose_spy(pkg_id, path, *args, timeout=package_installer.COMPOSE_TIMEOUT):
    global up_failures
    calls.append(tuple(args))
    if args[0] == "up" and up_failures > 0:
        up_failures -= 1
        raise PackageError("docker compose up failed: port is already allocated", 500)


def _stage_stub():
    async def _stage(entry, job_id, manifest=None):
        stage_calls["n"] += 1
        staging = packages_store.STAGING_DIR / f"{PKG}-{stage_calls['n']}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "docker-compose.yml").write_text(_current_compose_text(), encoding="utf-8")
        (staging / "ethos-package.json").write_text("{}", encoding="utf-8")
        return dict(manifest or _manifest()), staging

    return _stage


def _new_job():
    package_jobs._ACTIVE_PACKAGES.discard(PKG)
    return package_jobs.create("install", PKG)


async def _catalog_stub(_pkg_id, force=False):
    # A newer version than the installed fixture (v1.0.0) so `update` proceeds.
    return {"id": PKG, "name": "Preflight Demo", "version": "2.0.0", "source": ENTRY["source"]}


def _reset():
    package_jobs._ACTIVE_PACKAGES.discard(PKG)
    if packages_store.get_package(PKG):
        packages_store.remove_package(PKG)
    shutil.rmtree(packages_store.package_dir(PKG), ignore_errors=True)


_busy_port_holder = {"port": 0}


def main() -> int:
    global _busy_port_holder, up_failures
    (TMP / "data").mkdir(parents=True, exist_ok=True)

    # --- 0. the compose port parser covers every published-port form ----------
    ports = package_installer._published_ports(
        {
            "services": {
                "mail": {"ports": ["25:25", "465:465/udp", "8090-8092:80", "127.0.0.1:8096:80"]},
                "web": {
                    "ports": [
                        {"published": "9099", "target": 90, "protocol": "tcp"},
                        "80",  # container port only — random host port, skipped
                        42,  # non-string spec, skipped
                    ]
                },
            }
        }
    )
    check(
        "parser reads short, IP-bound, range, udp and long syntax",
        ports == [25, 465, 8090, 8091, 8092, 8096, 9099],
        str(ports),
    )

    # --- 0a. variable-based host ports resolve like compose interpolation (#361)
    var_ports = package_installer._published_ports(
        {
            "services": {
                "mail": {
                    "ports": [
                        "${DEMO_WEBMAIL_PORT:-8096}:80",  # ${VAR:-default}
                        "${DEMO_SMTP_PORT-2525}:25",  # ${VAR-default}
                        "${DEMO_UNSET_VAR}:81",  # unresolvable — skipped
                        "${DEMO_WEBMAIL_PORT:-8096}/udp",  # protocol suffix + variable
                    ]
                },
                "web": {"ports": [{"published": "${DEMO_API_PORT:-9292}", "target": 90}]},
            }
        }
    )
    check(
        "variable port specs resolve to their defaults",
        var_ports == [8096, 2525, 9292],
        str(var_ports),
    )
    overridden = package_installer._published_ports(
        {"services": {"mail": {"ports": ["${DEMO_WEBMAIL_PORT:-8096}:80"]}}},
        env={"DEMO_WEBMAIL_PORT": "9191"},
    )
    check("env override wins over the default", overridden == [9191], str(overridden))

    # --- 0b. resource caps above host capacity fail before deploy (#353) -------
    over_cap = "services:\n  plex:\n    image: example.test/plex:1.0.5\n    cpus: 3.0\n    mem_limit: 6g\n"
    try:
        package_installer._check_compose_resource_caps(over_cap, PKG, host_cpus=2, host_mem_bytes=4 * 1024**3)
        check("over-capacity cpus/mem_limit raises", False, "no error for cpus 3.0 on a 2-CPU/4 GiB host")
    except PackageError as exc:
        check("over-capacity cpus/mem_limit raises", True)
        check(
            "error names service, field and host capacity",
            exc.status == 409
            and "plex" in exc.detail
            and "cpus: 3.0" in exc.detail
            and "2 CPU" in exc.detail
            and "mem_limit: 6g" in exc.detail
            and "4.0 GiB" in exc.detail,
            f"{exc.status} {exc.detail}",
        )
    within_cap = "services:\n  app:\n    image: example.test/app:1.0.0\n    cpus: 2.0\n    mem_limit: 2g\n"
    try:
        package_installer._check_compose_resource_caps(within_cap, PKG, host_cpus=2, host_mem_bytes=4 * 1024**3)
        check("caps within host capacity pass", True)
    except PackageError as exc:
        check("caps within host capacity pass", False, str(exc))
    check(
        "mem_limit parser reads docker sizes",
        package_installer._parse_mem_limit("3g") == 3 * 1024**3
        and package_installer._parse_mem_limit("512m") == 512 * 1024**2
        and package_installer._parse_mem_limit("1.5g") == int(1.5 * 1024**3)
        and package_installer._parse_mem_limit(2048) == 2048
        and package_installer._parse_mem_limit("bogus") is None
        and package_installer._parse_mem_limit(None) is None,
    )
    check(
        "malformed YAML stays with enforce_compose (no resource error)",
        package_installer._check_compose_resource_caps("services: [oops", PKG, host_cpus=1, host_mem_bytes=1) is None,
    )

    _orig_stage = package_installer._stage_package
    _orig_compose = package_installer._compose
    _orig_fetch = package_repo.fetch_manifest
    _orig_bytes = package_repo.get_bytes
    _orig_catalog = package_repo.get_catalog_entry
    try:
        package_installer._stage_package = _stage_stub()
        package_repo.fetch_manifest = _fetch_stub
        package_repo.get_bytes = _bytes_stub
        package_installer._compose = _compose_spy

        # --- 1. a busy extra published port fails BEFORE download/deploy -------
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))
            busy = sock.getsockname()[1]
            _busy_port_holder["port"] = busy

            _reset()
            calls.clear()
            stage_calls["n"] = 0
            job = _new_job()
            try:
                asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
                check("collision raises", False, "install completed despite a busy port")
            except PackageError as exc:
                check("collision raises", True)
                check(
                    "409 names the busy port",
                    exc.status == 409 and str(busy) in exc.detail,
                    f"{exc.status} {exc.detail}",
                )
                check(
                    "message is readable (not a raw docker bind error)",
                    "already used" in exc.detail and "docker-compose.yml" in exc.detail,
                    exc.detail,
                )
            check("nothing was staged/downloaded", stage_calls["n"] == 0, str(stage_calls))
            check("no compose command ran", calls == [], str(calls))
            check("no record left behind", packages_store.get_package(PKG) is None)

        # --- 2. freeing the port makes the retry succeed (idempotent) ----------
        _reset()
        calls.clear()
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("retry after freeing the port installs", packages_store.get_package(PKG) is not None)
        check("install pulls then starts", [c[0] for c in calls] == ["pull", "up"], str(calls))

        # --- 3. a busy ui/healthcheck port is remapped, not failed -------------
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))
            busy = sock.getsockname()[1]
            _busy_port_holder["port"] = busy  # compose now publishes the busy port too
            manifest = _manifest()
            manifest["ui"] = {"mode": "webview", "port": busy}
            try:
                asyncio.run(package_installer._preflight_compose_ports(manifest, PKG))
                check("busy ui port does not fail the preflight (remap handles it)", True)
            except PackageError as exc:
                check("busy ui port does not fail the preflight (remap handles it)", False, str(exc))

        # --- 4. a failed `up` removes the containers before the rollback -------
        _reset()
        calls.clear()
        up_failures = 99  # every `up` fails
        job = _new_job()
        try:
            asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
            check("failed up raises", False, "install completed despite failing up")
        except PackageError as exc:
            check("failed up raises", True)
            check("error says service failed to start", "Service failed to start" in exc.detail, exc.detail)
        check(
            "containers from the failed attempt are removed",
            ("down", "--remove-orphans") in calls and calls.index(("down", "--remove-orphans")) > 0,
            str(calls),
        )
        check("record removed after failed up", packages_store.get_package(PKG) is None)
        check("target dir removed after failed up", not packages_store.package_dir(PKG).exists())

        # --- 4b. a variable-based collision fails the install preflight (#361) --
        _compose_text["fn"] = _compose_yml_var
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", 0))
                busy = sock.getsockname()[1]
                _busy_port_holder["port"] = busy

                _reset()
                calls.clear()
                stage_calls["n"] = 0
                job = _new_job()
                try:
                    asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
                    check("variable-port collision raises", False, "install completed despite a busy port")
                except PackageError as exc:
                    check(
                        "variable-port collision raises",
                        exc.status == 409 and str(busy) in exc.detail and "already used" in exc.detail,
                        f"{exc.status} {exc.detail}",
                    )
                check("nothing was staged for the variable-port collision", stage_calls["n"] == 0, str(stage_calls))
        finally:
            _compose_text["fn"] = None

        # --- 4c. start/restart preflights ports and cleans up after a failed up (#361)
        _reset()
        calls.clear()
        up_failures = 0  # section 4 left every `up` failing
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("fixture installed for the start-path tests", packages_store.get_package(PKG) is not None)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))
            busy = sock.getsockname()[1]
            (packages_store.package_dir(PKG) / "docker-compose.yml").write_text(
                _compose_yml(busy), encoding="utf-8"
            )  # the published port is now taken
            calls.clear()
            try:
                asyncio.run(package_installer.compose_action(PKG, "start"))
                check("busy port blocks start", False, "start completed despite a busy published port")
            except PackageError as exc:
                check(
                    "busy port blocks start",
                    exc.status == 409 and str(busy) in exc.detail and "already used" in exc.detail,
                    f"{exc.status} {exc.detail}",
                )
            check("no up ran while the port was busy", not any(c[0] == "up" for c in calls), str(calls))

        _orig_status = package_installer._status

        async def _status_stub(_pkg_id, _record=None):
            return "running"

        package_installer._status = _status_stub  # no real docker probe in tests
        try:
            calls.clear()
            asyncio.run(package_installer.compose_action(PKG, "restart"))
            check("restart succeeds after freeing the port", [c[0] for c in calls] == ["up"], str(calls))
        finally:
            package_installer._status = _orig_status

        up_failures = 99  # every `up` fails — the start path must clean up too
        calls.clear()
        try:
            asyncio.run(package_installer.compose_action(PKG, "start"))
            check("failed up on start raises", False, "start completed despite failing up")
        except PackageError:
            check("failed up on start raises", True)
        check(
            "failed start removes the partial containers",
            ("down", "--remove-orphans") in calls
            and calls.index(("down", "--remove-orphans")) > calls.index(("up", "-d")),
            str(calls),
        )
        up_failures = 0

        # --- 5. a fetch failure stays best-effort (staging shows the real error) --
        _reset()
        calls.clear()
        up_failures = 0

        def _broken_bytes(url, max_bytes, **_kwargs):
            raise PackageError("Failed to fetch", 502)

        package_repo.get_bytes = _broken_bytes
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("compose fetch failure does not block the install path", packages_store.get_package(PKG) is not None)

        # --- 6. update preflights, cleans up on a failed `up` (#363) ------------
        package_repo.get_bytes = _bytes_stub  # section 5 left the fetch broken
        package_repo.get_catalog_entry = _catalog_stub
        _reset()
        calls.clear()
        stage_calls["n"] = 0
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check(
            "fixture installed at v1.0.0 for the update tests",
            (packages_store.get_package(PKG) or {}).get("version") == "1.0.0",
        )

        # 6a. a busy published port fails the update BEFORE download/deploy ----
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))
            busy = sock.getsockname()[1]
            _busy_port_holder["port"] = busy  # the new compose publishes it too
            calls.clear()
            stage_calls["n"] = 0
            job = _new_job()
            try:
                asyncio.run(package_installer.update(PKG, job["id"]))
                check("update collision raises", False, "update completed despite a busy port")
            except PackageError as exc:
                check(
                    "update collision raises",
                    exc.status == 409 and str(busy) in exc.detail and "already used" in exc.detail,
                    f"{exc.status} {exc.detail}",
                )
            check("nothing was staged for the colliding update", stage_calls["n"] == 0, str(stage_calls))
            check("no compose command ran for the colliding update", calls == [], str(calls))
            check(
                "the installed version survived the blocked update",
                (packages_store.get_package(PKG) or {}).get("version") == "1.0.0",
            )

        # 6b. a failed `up` cleans up before the backup goes back; retry works --
        _busy_port_holder["port"] = 0  # preflight passes; the failure is at `up`
        calls.clear()
        stage_calls["n"] = 0
        up_failures = 1  # only the new version's `up` fails — the rollback up succeeds
        job = _new_job()
        try:
            asyncio.run(package_installer.update(PKG, job["id"]))
            check("failed update raises", False, "update completed despite a failing up")
        except PackageError as exc:
            check("failed update raises", True)
            check(
                "successful rollback still says previous version restored",
                "previous version restored" in exc.detail and "did not start" not in exc.detail,
                exc.detail,
            )
        check(
            "containers from the failed attempt are removed before the rollback",
            ("down", "--remove-orphans") in calls
            and calls.index(("down", "--remove-orphans")) > calls.index(("up", "-d")),
            str(calls),
        )
        check(
            "record rolled back to the previous version",
            (packages_store.get_package(PKG) or {}).get("version") == "1.0.0",
        )

        # 6c. a rollback whose service never comes up is not reported as success
        calls.clear()
        up_failures = 99  # every `up` fails — the rollback start fails too
        job = _new_job()
        try:
            asyncio.run(package_installer.update(PKG, job["id"]))
            check("failed update with failed rollback raises", False, "update completed despite failing ups")
        except PackageError as exc:
            check(
                "rollback failure does not claim a plain restore",
                "did not start" in exc.detail and "previous version restored:" not in exc.detail,
                exc.detail,
            )
        up_failures = 0

        # --- 6d. own containers do not block update/restart (#414) -------------
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))
            busy = sock.getsockname()[1]
            _busy_port_holder["port"] = busy
            _orig_port_owner = package_ports.port_owner
            _orig_port_project = package_ports.port_owner_project
            package_ports.port_owner = lambda _port: "ethos-mail"
            package_ports.port_owner_project = lambda _port, _name="": PKG
            try:
                try:
                    asyncio.run(package_installer._preflight_compose_ports(_manifest(), PKG))
                    check("install still rejects a port held by an own-project leftover", False)
                except PackageError as exc:
                    check(
                        "install still rejects a port held by an own-project leftover",
                        exc.status == 409 and "ethos-mail" in exc.detail,
                        f"{exc.status} {exc.detail}",
                    )
                calls.clear()
                stage_calls["n"] = 0
                job = _new_job()
                asyncio.run(package_installer.update(PKG, job["id"]))
                check(
                    "update proceeds when its own container holds a published port",
                    any(c[0] == "up" for c in calls) and stage_calls["n"] == 1,
                    str(calls),
                )
                compose_path = packages_store.package_dir(PKG) / "docker-compose.yml"
                compose_path.write_text(_compose_yml(busy), encoding="utf-8")
                try:
                    package_installer._preflight_start_ports(PKG, compose_path)
                    check("start/restart preflight allows the package's own container", True)
                except PackageError as exc:
                    check("start/restart preflight allows the package's own container", False, str(exc))
                package_ports.port_owner_project = lambda _port, _name="": "some-other-project"
                try:
                    asyncio.run(package_installer._preflight_compose_ports(_manifest(), PKG, allow_own=True))
                    check("update still rejects a foreign container on the port", False)
                except PackageError as exc:
                    check(
                        "update still rejects a foreign container on the port",
                        exc.status == 409 and "ethos-mail" in exc.detail,
                        f"{exc.status} {exc.detail}",
                    )
                try:
                    package_installer._preflight_start_ports(PKG, compose_path)
                    check("restart still rejects a foreign container on the port", False)
                except PackageError as exc:
                    check(
                        "restart still rejects a foreign container on the port",
                        exc.status == 409 and "ethos-mail" in exc.detail,
                        f"{exc.status} {exc.detail}",
                    )
            finally:
                package_ports.port_owner = _orig_port_owner
                package_ports.port_owner_project = _orig_port_project
                _busy_port_holder["port"] = 0
    finally:
        package_installer._stage_package = _orig_stage
        package_installer._compose = _orig_compose
        package_repo.fetch_manifest = _orig_fetch
        package_repo.get_bytes = _orig_bytes
        package_repo.get_catalog_entry = _orig_catalog
        _reset()
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
