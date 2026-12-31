#!/usr/bin/env python3
"""Tests for rclone crypt creator with escrow keys.

Run: .venv/bin/python tests/test_backup_encryption.py
"""

import json
import os
import sys
import tempfile
from unittest.mock import patch, MagicMock

_DATA = tempfile.mkdtemp(prefix="ethos-backup-encryption-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": _DATA,
        "ETHOS_JWT_SECRET": "backup-encryption-test",
    }
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.services.backup_remote import create_encrypted_remote

FAILURES = []


def check(name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main():
    # Successful creation
    with patch("backend.services.backup_remote.rclone_path", return_value="/usr/bin/rclone"):
        with patch("backend.services.backup_remote.list_remotes_sync", return_value=[{"name": "my-s3", "type": "s3"}]):
            mock_proc = MagicMock(returncode=0, stderr="", stdout="")
            with patch("subprocess.run", return_value=mock_proc):
                try:
                    result = create_encrypted_remote("my-s3", "my-crypt")
                    ok = result["remote_name"] == "my-crypt"
                    check("create_encrypted_remote returns correct name", ok, f"got {result.get('remote_name')}")
                    ok2 = result["password_masked"] == "***"
                    check("password is masked in return", ok2, f"got {result.get('password_masked')}")
                    ok3 = result["base_remote"] == "my-s3"
                    check("base remote echoed", ok3)
                except Exception as exc:
                    check("create_encrypted_remote succeeds", False, str(exc))
                    return

    escrow_path = os.path.join(_DATA, "escrow", "remotes", "my-crypt.key")
    exists = os.path.exists(escrow_path)
    check("escrow file created", exists, f"missing {escrow_path}")

    if exists:
        mode = oct(os.stat(escrow_path).st_mode & 0o777)
        check("escrow file permissions 0600", mode == "0o600", f"mode {mode}")

        try:
            with open(escrow_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            ok = meta.get("remote_name") == "my-crypt" and meta.get("base_remote") == "my-s3"
            check("escrow metadata contains remote names", ok)
            ok2 = "password" in meta and "salt" in meta and len(meta["password"]) > 0
            check("escrow metadata contains password and salt", ok2)
        except Exception as exc:
            check("escrow file is valid JSON", False, str(exc))

    # Test invalid remote name
    with patch("backend.services.backup_remote.rclone_path", return_value="/usr/bin/rclone"):
        with patch("backend.services.backup_remote.list_remotes_sync", return_value=[{"name": "my-s3", "type": "s3"}]):
            mock_proc = MagicMock(returncode=0, stderr="", stdout="")
            with patch("subprocess.run", return_value=mock_proc):
                try:
                    create_encrypted_remote("invalid!", "my-crypt")
                    check("invalid base remote raises ValueError", False, "no exception")
                except ValueError:
                    check("invalid base remote raises ValueError", True)
                except Exception as exc:
                    check("invalid base remote raises ValueError", False, f"wrong exception {exc}")

    # Test duplicate remote
    with patch("backend.services.backup_remote.rclone_path", return_value="/usr/bin/rclone"):
        with patch(
            "backend.services.backup_remote.list_remotes_sync",
            return_value=[{"name": "my-s3", "type": "s3"}, {"name": "my-crypt", "type": "crypt"}],
        ):
            try:
                create_encrypted_remote("my-s3", "my-crypt")
                check("duplicate remote raises ValueError", False, "no exception")
            except ValueError:
                check("duplicate remote raises ValueError", True)
            except Exception as exc:
                check("duplicate remote raises ValueError", False, f"wrong exception {exc}")

    # Test secrets masking in error path
    with patch("backend.services.backup_remote.rclone_path", return_value="/usr/bin/rclone"):
        with patch("backend.services.backup_remote.list_remotes_sync", return_value=[{"name": "my-s3", "type": "s3"}]):
            mock_proc = MagicMock(returncode=1, stderr="password=secret123 failed", stdout="")
            with patch("subprocess.run", return_value=mock_proc):
                try:
                    create_encrypted_remote("my-s3", "my-crypt2", password="secret123")
                    check("rclone failure raises RuntimeError", False, "no exception")
                except RuntimeError as exc:
                    ok = "secret123" not in str(exc)
                    check("password masked in RuntimeError message", ok, f"message contains secret: {exc}")
                except Exception as exc:
                    check("rclone failure raises RuntimeError", False, f"wrong exception {exc}")

    if FAILURES:
        print(f"\nFAILED: {len(FAILURES)} checks")
        sys.exit(1)
    else:
        print("\nAll checks passed")
        sys.exit(0)


if __name__ == "__main__":
    sys.exit(main())
