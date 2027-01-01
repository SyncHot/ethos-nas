"""Unit tests for backend.services.compose_service.run_project_action.

Tests the bug fix for Docker Compose output handling: stderr contains
progress messages like \"Container … Recreated\" and must be included in
the returned output.
"""

import subprocess
from unittest.mock import MagicMock, patch

from backend.services.compose_service import run_project_action


def test_run_project_action_stderr_recreated():
    """stderr-only Recreated message must appear in output."""
    client = MagicMock()
    containers = []

    with patch("backend.services.compose_service.resolve_project_location", return_value=("/tmp", ["compose.yaml"])):
        with patch("backend.services.compose_service.location_problem", return_value=""):
            with patch("backend.services.compose_service.run_compose") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["docker", "compose"], returncode=0, stdout="", stderr="Container web_1 Recreated"
                )
                with patch("backend.services.compose_service.record_location"):
                    with patch("backend.services.compose_service.emit_event"):
                        result = run_project_action(client, "myproj", "up", containers)

    assert result["ok"] is True
    assert result["project"] == "myproj"
    assert result["action"] == "up"
    assert "Recreated" in result["output"], f"output missing Recreated: {result['output']!r}"


def test_run_project_action_combined_output_long():
    """Long output with Recreated at start must not be lost by truncation."""
    client = MagicMock()
    containers = []

    # Build a long stderr that starts with Recreated and is >400 chars
    recreated_line = "Container web_1 Recreated"
    filler = "x" * 500
    long_stderr = f"{recreated_line}\n{filler}\nContainer db_1 Recreated\n{filler}"

    with patch("backend.services.compose_service.resolve_project_location", return_value=("/tmp", ["compose.yaml"])):
        with patch("backend.services.compose_service.location_problem", return_value=""):
            with patch("backend.services.compose_service.run_compose") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["docker", "compose"], returncode=0, stdout="", stderr=long_stderr
                )
                with patch("backend.services.compose_service.record_location"):
                    with patch("backend.services.compose_service.emit_event"):
                        result = run_project_action(client, "myproj", "up", containers)

    assert result["ok"] is True
    # Output should contain Recreated even though total output is long
    assert "Recreated" in result["output"], f"output missing Recreated: {result['output']!r}"
    # Output should be from combined streams (stderr included)
    assert result["output"].strip().endswith("Recreated") or "Recreated" in result["output"]


def test_run_project_action_stdout_and_stderr_combined():
    """Both stdout and stderr are merged into output."""
    client = MagicMock()
    containers = []

    with patch("backend.services.compose_service.resolve_project_location", return_value=("/tmp", ["compose.yaml"])):
        with patch("backend.services.compose_service.location_problem", return_value=""):
            with patch("backend.services.compose_service.run_compose") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["docker", "compose"],
                    returncode=0,
                    stdout="Starting services",
                    stderr="Container api_1 Recreated",
                )
                with patch("backend.services.compose_service.record_location"):
                    with patch("backend.services.compose_service.emit_event"):
                        result = run_project_action(client, "myproj", "up", containers)

    assert result["ok"] is True
    output = result["output"]
    assert "Starting services" in output
    assert "Recreated" in output


if __name__ == "__main__":
    # Simple runner for local verification
    test_run_project_action_stderr_recreated()
    print("PASS: stderr Recreated")
    test_run_project_action_combined_output_long()
    print("PASS: long output Recreated preserved")
    test_run_project_action_stdout_and_stderr_combined()
    print("PASS: stdout+stderr combined")
