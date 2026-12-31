"""Tests for SFTP management service."""

import pytest
from backend.services import sftp_service


def test_create_and_list():
    # clean store
    sftp_service._STORE.load()

    def reset(s):
        s["version"] = 1
        s["users"] = []
        return s

    sftp_service._STORE.update(reset)
    sftp_service.create_user("alice", "/home/alice")
    data = sftp_service.list_users()
    assert data["total"] == 1
    assert data["users"][0]["username"] == "alice"


def test_add_key():
    def reset(s):
        s["version"] = 1
        s["users"] = []
        return s

    sftp_service._STORE.update(reset)
    sftp_service.create_user("bob", "/home/bob")
    sftp_service.add_key("bob", "ssh-ed25519 AAA...")
    user = sftp_service.get_user("bob")
    if user is None:
        raise AssertionError("user not found")
    assert "ssh-ed25519 AAA..." in user["keys"]
