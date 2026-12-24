#!/usr/bin/env python3
"""Port ownership detection for package preflight (#428).

`docker ps` prints published port ranges (VMM: 18190-18194) without expanding
them; `port_owner()` must still name the container so update/start preflight
recognizes its own compose project instead of blocking the package by itself.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-package-ports-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "package-ports-test"
sys.path.insert(0, str(ROOT))

from backend.services import package_installer, package_ports, package_repo  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


PS_OUT = (
    "ethos-vmm\t127.0.0.1:8095->8095/tcp, 0.0.0.0:18190-18194->18190-18194/tcp, "
    "[::]:18190-18194->18190-18194/tcp, 0.0.0.0:33343->8094/tcp\n"
    "other-app\t0.0.0.0:18200-18202->18200-18202/udp\n"
)


class Proc:
    def __init__(self, stdout="", returncode=0):
        self.returncode = returncode
        self.stdout = stdout


def fake_docker(cmd, **_kwargs):
    if cmd[:2] == ["docker", "ps"]:
        return Proc(PS_OUT)
    if cmd[:2] == ["docker", "inspect"]:
        owner = cmd[-1]
        project = {"ethos-vmm": "vmm", "other-app": "other"}.get(owner, "")
        return Proc(json.dumps({"com.docker.compose.project": project} if project else {}))
    return Proc("", 1)


COMPOSE = (
    "services:\n"
    "  vmm:\n"
    "    image: example.test/vmm:1.2.12\n"
    "    ports:\n"
    '      - "18190-18194:18190-18194"\n'
    '      - "127.0.0.1:8095:8095"\n'
)


def main() -> int:
    (TMP / "data").mkdir(parents=True, exist_ok=True)
    with mock.patch.object(package_ports.subprocess, "run", fake_docker):
        check("exact host port maps to its container", package_ports.port_owner(8095) == "ethos-vmm")
        check("range start maps to its container", package_ports.port_owner(18190) == "ethos-vmm")
        check("range middle maps to its container", package_ports.port_owner(18192) == "ethos-vmm")
        check("range end maps to its container", package_ports.port_owner(18194) == "ethos-vmm")
        check("port before range does not match", package_ports.port_owner(18189) == "")
        check("port after range does not match", package_ports.port_owner(18195) == "")
        check("host port (not container target) is matched", package_ports.port_owner(33343) == "ethos-vmm")
        check("container-only target is not a host match", package_ports.port_owner(8094) == "")
        check("udp range still parses", package_ports.port_owner(18201) == "other-app")
        check(
            "project label lookup uses the container's compose project",
            package_ports.port_owner_project(18190, "ethos-vmm") == "vmm",
        )

        manifest = {
            "schema": 2,
            "id": "vmm",
            "name": "EthOS VM Manager",
            "version": "1.2.12",
            "description": "VMM preflight fixture",
            "icon": "🖥️",
            "category": "tools",
            "compose": {"url": "https://example.test/vmm.yml", "sha256": "a" * 64},
            "ui": {"mode": "window", "port": 8095},
            "files": [],
        }
        compose_bytes = COMPOSE.encode("utf-8")

        def fake_bytes(url, *_args, **_kwargs):
            if url == manifest["compose"]["url"]:
                return compose_bytes
            raise AssertionError(f"unexpected url {url}")

        with mock.patch.object(package_ports.subprocess, "run", fake_docker), \
                mock.patch.object(package_ports, "port_free", lambda _port: False), \
                mock.patch.object(package_repo, "get_bytes", fake_bytes):
            try:
                asyncio.run(package_installer._preflight_compose_ports(manifest, "vmm", allow_own=True))
                check("update preflight allows own container publishing a range", True)
            except PackageError as exc:
                check("update preflight allows own container publishing a range", False, str(exc))
            try:
                asyncio.run(package_installer._preflight_compose_ports(manifest, "vmm"))
                check("install preflight still rejects own-project leftover range", False)
            except PackageError as exc:
                check(
                    "install preflight still rejects own-project leftover range",
                    exc.status == 409 and "18190" in exc.detail and "ethos-vmm" in exc.detail,
                    f"{exc.status} {exc.detail}",
                )
            try:
                asyncio.run(package_installer._preflight_compose_ports(manifest, "demo", allow_own=True))
                check("update preflight rejects foreign container on a range", False)
            except PackageError as exc:
                check(
                    "update preflight rejects foreign container on a range",
                    exc.status == 409 and "18190" in exc.detail and "ethos-vmm" in exc.detail,
                    f"{exc.status} {exc.detail}",
                )

            compose_path = TMP / "docker-compose.yml"
            compose_path.write_text(COMPOSE, encoding="utf-8")
            try:
                package_installer._preflight_start_ports("vmm", compose_path)
                check("start preflight allows own container publishing a range", True)
            except PackageError as exc:
                check("start preflight allows own container publishing a range", False, str(exc))
            try:
                package_installer._preflight_start_ports("demo", compose_path)
                check("start preflight rejects foreign container on a range", False)
            except PackageError as exc:
                check(
                    "start preflight rejects foreign container on a range",
                    exc.status == 409 and "18190" in exc.detail and "ethos-vmm" in exc.detail,
                    f"{exc.status} {exc.detail}",
                )

    shutil.rmtree(TMP, ignore_errors=True)
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
