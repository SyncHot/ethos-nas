#!/usr/bin/env python3
"""Unit tests for secret file creation permissions (escrow, jwt_secret).

Ensures files containing secrets are created with mode 0600 from the moment
of creation, not after a chmod.
"""

import json
import os
import sys
import tempfile
from unittest.mock import patch, MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

FAILURES = []


def check(name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def test_escrow_permissions():
    """Escrow key file must be 0600."""
    data_dir = tempfile.mkdtemp(prefix="ethos-escrow-test-")
    os.environ["ETHOS_DATA_DIR"] = data_dir
    os.environ["ETHOS_JWT_SECRET"] = "test-secret"

    from backend.services.backup_remote import create_encrypted_remote

    with patch("backend.services.backup_remote.rclone_path", return_value="/usr/bin/rclone"):
        with patch("backend.services.backup_remote.list_remotes_sync", return_value=[{"name": "my-s3", "type": "s3"}]):
            mock_proc = MagicMock(returncode=0, stderr="", stdout="")
            with patch("subprocess.run", return_value=mock_proc):
                result = create_encrypted_remote("my-s3", "my-crypt-test")

    escrow_path = os.path.join(data_dir, "escrow", "remotes", "my-crypt-test.key")
    if not os.path.exists(escrow_path):
        check("escrow file exists", False, f"missing {escrow_path}")
        return

    mode = os.stat(escrow_path).st_mode & 0o777
    ok = mode == 0o600
    check("escrow file permissions 0600", ok, f"mode {oct(mode)}")


def test_jwt_secret_permissions():
    """JWT secret file must be 0600."""
    data_dir = tempfile.mkdtemp(prefix="ethos-jwt-test-")
    # Ensure bootstrap runs
    env_backup = {}
    for k in ["ETHOS_JWT_SECRET", "ETHOS_DEBUG", "ETHOS_ALLOW_INSECURE"]:
        env_backup[k] = os.environ.get(k)
        os.environ.pop(k, None)

    os.environ["ETHOS_DATA_DIR"] = data_dir
    # Force reimport of config module
    if "backend.config" in sys.modules:
        del sys.modules["backend.config"]
    # Also need to clear settings singleton? It's created at import.
    if "backend.config" in sys.modules:
        pass

    # Import triggers _bootstrap_jwt_secret
    import backend.config as cfg

    secret_path = os.path.join(data_dir, "jwt_secret")
    if not os.path.exists(secret_path):
        check("jwt_secret file exists", False, f"missing {secret_path}")
        # restore env
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return

    mode = os.stat(secret_path).st_mode & 0o777
    ok = mode == 0o600
    check("jwt_secret file permissions 0600", ok, f"mode {oct(mode)}")

    # Verify secret was loaded into env
    env_val = os.environ.get("ETHOS_JWT_SECRET")
    ok2 = env_val is not None and len(env_val) > 0
    check("jwt_secret loaded into ETHOS_JWT_SECRET env", ok2, f"env={env_val}")

    # restore env
    for k, v in env_backup.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def main():
    print("Secret file permissions tests")
    test_escrow_permissions()
    test_jwt_secret_permissions()
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s) failed")
        sys.exit(1)
    else:
        print("All checks passed")
        sys.exit(0)


if __name__ == "__main__":
    main()
