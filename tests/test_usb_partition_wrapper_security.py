"""Guard test for ethos-usb-partition wrapper security.

Verifies that the wrapper installed by setup_scripts/setup_service.sh
does not allow arbitrary command execution via exec "$@" and that
command whitelisting is enforced.
"""

import re
from pathlib import Path

import pytest

SETUP_SCRIPT = Path(__file__).resolve().parents[1] / "setup_scripts" / "setup_service.sh"


def _read_setup_script() -> str:
    return SETUP_SCRIPT.read_text(encoding="utf-8")


def test_wrapper_has_no_unrestricted_exec():
    """The wrapper must not contain a bare exec \"$@\" after validation."""
    src = _read_setup_script()
    m = re.search(r'cat >"\$\{WRAPPER_TMP\}" <<' + r"'EOF'\n(.*?)\nEOF", src, re.S)
    assert m is not None, "Wrapper heredoc not found in setup_service.sh"
    wrapper_src = m.group(1)

    assert "allowed_cmds" in wrapper_src, "Wrapper does not define allowed_cmds whitelist"
    assert "command not allowed" in wrapper_src, "Wrapper does not reject non-whitelisted commands"

    exec_pos = wrapper_src.find('exec "$@"')
    whitelist_pos = wrapper_src.find('allowed_cmds')
    assert exec_pos > whitelist_pos, "exec \"$@\" appears before whitelist validation"


def test_wrapper_validates_device_path():
    """Wrapper must validate device arguments against the USB device."""
    src = _read_setup_script()
    m = re.search(r'cat >"\$\{WRAPPER_TMP\}" <<' + r"'EOF'\n(.*?)\nEOF", src, re.S)
    assert m is not None
    wrapper_src = m.group(1)
    assert "device argument" in wrapper_src or "device paths in arguments" in wrapper_src, \
        "Wrapper does not validate device path arguments"


def test_sudoers_rule_is_argument_free():
    """Sudoers rule for the wrapper must be argument-free (no wildcards)."""
    src = _read_setup_script()
    assert 'WRAPPER_BIN' in src, "Wrapper bin variable not defined"
    # Find the rule line
    assert '"${TARGET_USER} ALL=(root) NOPASSWD: ${WRAPPER_BIN}"' in src, \
        "Wrapper sudoers rule should be argument-free"


def test_wrapper_rejects_shell():
    """The wrapper must reject /bin/sh as a command."""
    src = _read_setup_script()
    m = re.search(r'cat >"\$\{WRAPPER_TMP\}" <<' + r"'EOF'\n(.*?)\nEOF", src, re.S)
    assert m is not None
    wrapper_src = m.group(1)
    allowed = re.findall(r'allowed_cmds=\(\s*(.*?)\s*\)', wrapper_src, re.S)
    assert allowed, "allowed_cmds not found"
    allowed_text = "\n".join(allowed)
    assert "/bin/sh" not in allowed_text, "Wrapper whitelist should not include /bin/sh"


if __name__ == "__main__":
    pytest.main([__file__])