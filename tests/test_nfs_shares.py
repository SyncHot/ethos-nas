#!/usr/bin/env python3
"""Tests for EthOS-managed NFS exports (#355).

Covers:
- service validation (client specs, export paths — the testparm-equivalent gate)
- /etc/exports rendering: sentinel block, foreign-line preservation, disabled omission
- API authZ (anonymous 401, non-admin 403, admin CRUD) and error mapping
  (ValueError → 400/404, NfsUnavailable → 503)

Run:  .venv/bin/python tests/test_nfs_shares.py   (no server needed)
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-nfs-shares-"))
SECRET = "nfs-shares-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import nfs as nfs_router  # noqa: E402
from backend.services import nfs_service  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": "1",
                "username": "nfs-test",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def test_validation():
    """The service refuses anything that could corrupt /etc/exports."""
    for bad in [
        "192.168.1.0/24\n/mboot",
        "host rm -rf /",
        "host;id",
        "host$(x)",
        "host with space",
        "",
        "a" * 300,
        "host(opts)extra",
    ]:
        try:
            nfs_service._validate_clients([bad])
            check(f"invalid client refused: {bad!r}", False, "no error raised")
        except ValueError:
            check(f"invalid client refused: {bad!r}", True)
    for good in [
        "192.168.1.0/24",
        "10.0.0.5(ro,sync,no_subtree_check)",
        "*",
        "@netgroup(rw)",
        "host-1.example.com:rwdisk",
    ]:
        try:
            nfs_service._validate_clients([good])
            check(f"valid client accepted: {good!r}", True)
        except ValueError as exc:
            check(f"valid client accepted: {good!r}", False, str(exc))
    try:
        nfs_service._validate_clients([])
        check("empty client list refused", False)
    except ValueError:
        check("empty client list refused", True)
    # Paths: absolute, existing, no whitespace.
    for bad in ["relative/path", "/nonexistent-dir-xyz", "/tmp/with space", "/tmp\n/tmp"]:
        try:
            nfs_service._validate_export_path(bad)
            check(f"invalid path refused: {bad!r}", False, "no error raised")
        except ValueError:
            check(f"invalid path refused: {bad!r}", True)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            nfs_service._validate_export_path(tmp)
            check("existing absolute directory accepted", True)
        except ValueError as exc:
            check("existing absolute directory accepted", False, str(exc))


def test_rendering():
    """Sentinel block rendering preserves foreign lines and omits disabled exports."""
    existing = "/mnt/foreign 10.0.0.1(ro)\n# hand-written comment\n"
    exports = [
        {"id": "a", "path": "/mnt/data", "clients": ["192.168.1.0/24(rw,sync)"], "enabled": True},
        {"id": "b", "path": "/mnt/off", "clients": ["10.0.0.9"], "enabled": False},
    ]
    content = nfs_service.render_exports_content(exports, existing=existing)
    check("foreign line preserved", "/mnt/foreign 10.0.0.1(ro)" in content)
    check("hand-written comment preserved", "# hand-written comment" in content)
    check("enabled export rendered", "/mnt/data 192.168.1.0/24(rw,sync)" in content)
    check("disabled export omitted", "/mnt/off" not in content)
    check("sentinels present", nfs_service.BLOCK_BEGIN in content and nfs_service.BLOCK_END in content)

    # Re-rendering over a file that already contains the block must not duplicate it.
    again = nfs_service.render_exports_content(exports, existing=content)
    check("re-render does not duplicate the block", again.count(nfs_service.BLOCK_BEGIN) == 1)
    check("re-render keeps foreign content", "/mnt/foreign" in again)

    # Removing every export leaves an empty (but valid) block.
    empty = nfs_service.render_exports_content([], existing=again)
    check("empty render keeps sentinels", nfs_service.BLOCK_BEGIN in empty and nfs_service.BLOCK_END in empty)
    check("empty render drops exports", "/mnt/data" not in empty)


def test_api():
    """AuthZ + error mapping through the real router with a stubbed service."""
    original = {
        "get_exports": nfs_router.get_exports,
        "add_export": nfs_router.add_export,
        "update_export": nfs_router.update_export,
        "delete_export": nfs_router.delete_export,
        "get_status": nfs_router.get_status,
        "install_server": nfs_router.install_server,
    }
    calls = []
    stub_export = {"id": "exp1", "path": "/mnt/data", "clients": ["10.0.0.1"], "enabled": True}
    nfs_router.get_exports = lambda: [stub_export]
    nfs_router.get_status = lambda: {
        "nfs_installed": True,
        "kernel_ready": True,
        "missing_tools": [],
        "install_hint": "",
        "active": True,
        "config_path": "/etc/exports",
    }

    def _add(path, clients, enabled=True, sec="sys", v4_enabled=False, v4_fsid=None):
        calls.append(("add", path, tuple(clients), enabled))
        return {"path": path, "status": "added"}

    def _update(export_id, clients=None, enabled=None, sec=None, v4_enabled=None, v4_fsid=None):
        calls.append(("update", export_id, clients, enabled))
        return {"id": export_id, "status": "updated"}

    def _delete(export_id):
        calls.append(("delete", export_id))
        return {"id": export_id, "status": "deleted"}

    nfs_router.add_export = _add
    nfs_router.update_export = _update
    nfs_router.delete_export = _delete

    client = TestClient(app, raise_server_exceptions=False)
    admin = {"Authorization": f"Bearer {_token('admin')}"}
    user = {"Authorization": f"Bearer {_token('user')}"}
    try:
        # AuthZ on every verb.
        check("anonymous listing rejected", client.get("/api/shares/nfs").status_code == 401)
        check("non-admin listing rejected", client.get("/api/shares/nfs", headers=user).status_code == 403)
        response = client.post("/api/shares/nfs", headers=user, json={"path": "/mnt/data", "clients": ["10.0.0.1"]})
        check("non-admin add rejected", response.status_code == 403)
        response = client.put("/api/shares/nfs/exp1", headers=user, json={"enabled": False})
        check("non-admin update rejected", response.status_code == 403)
        response = client.delete("/api/shares/nfs/exp1", headers=user)
        check("non-admin delete rejected", response.status_code == 403)

        # Admin happy paths.
        response = client.get("/api/shares/nfs", headers=admin)
        check(
            "admin can list exports",
            response.status_code == 200
            and response.json()["total"] == 1
            and response.json()["exports"][0]["path"] == "/mnt/data",
        )
        check("admin listing includes host status", response.json()["status"]["nfs_installed"] is True)

        # The path reaches the service scope-sanitized (admin scope = unchanged abs path).
        response = client.post(
            "/api/shares/nfs", headers=admin, json={"path": "/mnt/data", "clients": ["10.0.0.1(ro,sync)"]}
        )
        check("admin can add an export", response.status_code == 201 and response.json().get("status") == "added")
        check(
            "add call reached the service", calls and calls[-1][0] == "add" and calls[-1][2] == ("10.0.0.1(ro,sync)",)
        )

        # Body validation at the API boundary.
        response = client.post("/api/shares/nfs", headers=admin, json={"path": "/mnt/data", "clients": []})
        check("empty client list rejected with 422", response.status_code == 422)
        response = client.post(
            "/api/shares/nfs", headers=admin, json={"path": "/mnt/data", "clients": ["10.0.0.1"], "bogus": 1}
        )
        check("extra fields rejected with 422", response.status_code == 422)

        response = client.put("/api/shares/nfs/exp1", headers=admin, json={"enabled": False})
        check(
            "admin can disable an export", response.status_code == 200 and calls[-1] == ("update", "exp1", None, False)
        )
        response = client.delete("/api/shares/nfs/exp1", headers=admin)
        check("admin can delete an export", response.status_code == 200 and calls[-1] == ("delete", "exp1"))

        # Service error mapping.
        def _not_found(*args, **kwargs):
            raise ValueError("NFS export 'nope' not found")

        nfs_router.delete_export = _not_found
        response = client.delete("/api/shares/nfs/nope", headers=admin)
        check("missing export maps to 404", response.status_code == 404)

        def _unavailable(*args, **kwargs):
            raise nfs_service.NfsUnavailable("NFS server is not installed on this host")

        nfs_router.add_export = _unavailable
        response = client.post("/api/shares/nfs", headers=admin, json={"path": "/mnt/data", "clients": ["10.0.0.1"]})
        check(
            "missing NFS server maps to actionable 503",
            response.status_code == 503 and "not installed" in response.json().get("detail", ""),
        )

        def _bad_path(*args, **kwargs):
            raise ValueError("Export path must not contain whitespace")

        nfs_router.add_export = _bad_path
        response = client.post("/api/shares/nfs", headers=admin, json={"path": "/mnt/data", "clients": ["10.0.0.1"]})
        check("invalid path maps to 400", response.status_code == 400)

        # #357 — install-server endpoint: authZ on every tier + error mapping.
        response = client.post("/api/shares/nfs/install-server")
        check("anonymous install rejected", response.status_code == 401)
        response = client.post("/api/shares/nfs/install-server", headers=user)
        check("non-admin install rejected", response.status_code == 403)

        install_calls = []

        def _install_stub():
            install_calls.append(1)
            return {"ok": True, "already_installed": False, "exports_reloaded": True, "status": {"nfs_installed": True}}

        nfs_router.install_server = _install_stub
        response = client.post("/api/shares/nfs/install-server", headers=admin)
        check(
            "admin can install the NFS server",
            response.status_code == 200 and response.json().get("ok") is True and install_calls,
        )

        def _refuse_install():
            from backend.services.package_schema import PackageError

            raise PackageError("helper unavailable — run setup_service.sh", 503)

        nfs_router.install_server = _refuse_install
        response = client.post("/api/shares/nfs/install-server", headers=admin)
        check(
            "install failure maps to its status with the detail",
            response.status_code == 503 and "setup_service" in response.json().get("detail", ""),
        )

        # Route precedence: /api/shares/nfs must not be captured by /api/shares/{name}.
        nfs_router.get_exports = original["get_exports"]
        nfs_router.add_export = _add
        response = client.get("/api/shares/nfs", headers=admin)
        check("nfs listing is not shadowed by the shares router", response.status_code == 200)
    finally:
        for name, fn in original.items():
            setattr(nfs_router, name, fn)


def test_install_server():
    """install_server() (#357): idempotent, reloads exports, propagates PackageError."""
    from backend.services import system_deps
    from backend.services.package_schema import PackageError

    calls = []
    orig = {
        "install": system_deps.install,
        "apply": nfs_service._apply_exports,
        "probe": nfs_service._nfs_status,
        "status": nfs_service.get_status,
    }
    missing_probe = {
        "installed": False,
        "kernel_ready": False,
        "missing_tools": ["exportfs", "rpc.nfsd"],
        "install_hint": "sudo apt install nfs-kernel-server",
    }
    installed_probe = {"installed": True, "kernel_ready": True, "missing_tools": [], "install_hint": ""}

    def _fake_install(requirement, job_id=None, package_id=None):
        calls.append(("install", requirement))

    nfs_service._nfs_status = lambda: dict(missing_probe)
    nfs_service.get_status = lambda: {"nfs_installed": True, "active": True}
    nfs_service._apply_exports = lambda: calls.append("reload")
    system_deps.install = _fake_install
    try:
        result = nfs_service.install_server()
        check(
            "install_server installs the registry id then reloads",
            calls == [("install", "nfs-kernel-server"), "reload"],
            str(calls),
        )
        check(
            "fresh install reports ok with reloaded exports",
            result["ok"] and result["already_installed"] is False and result["exports_reloaded"] is True,
        )

        # Idempotent: server present → nothing runs at all (no apt, no restart).
        calls.clear()
        nfs_service._nfs_status = lambda: dict(installed_probe)
        result = nfs_service.install_server()
        check("second install is a no-op", calls == [] and result["already_installed"] is True)

        # A failed exportfs reload does not fail the install.
        calls.clear()
        nfs_service._nfs_status = lambda: dict(missing_probe)

        def _boom():
            raise RuntimeError("exportfs -r failed")

        nfs_service._apply_exports = _boom
        result = nfs_service.install_server()
        check(
            "reload failure is reported but the install stays ok",
            calls == [("install", "nfs-kernel-server")] and result["ok"] and result["exports_reloaded"] is False,
        )

        # Helper unavailable → PackageError propagates (the router maps it to HTTP).
        def _refuse(requirement, job_id=None, package_id=None):
            raise PackageError("helper missing — run setup_service.sh", 503)

        system_deps.install = _refuse
        try:
            nfs_service.install_server()
            check("PackageError propagates from install_server", False, "no exception")
        except PackageError:
            check("PackageError propagates from install_server", True)
    finally:
        system_deps.install = orig["install"]
        nfs_service._apply_exports = orig["apply"]
        nfs_service._nfs_status = orig["probe"]
        nfs_service.get_status = orig["status"]


def main() -> int:
    test_validation()
    test_rendering()
    test_api()
    test_install_server()
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
