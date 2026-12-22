"""The real-workspace guard must prevent I/O and leave evidence of attempts."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from _workspace_guard import (
    GUARD,
    REPO_ROOT,
    WorkspaceAccessViolation,
    WorkspaceGuard,
    discover_forbidden_roots,
)


def test_guard_covers_repository_state_and_discovers_live_workspaces(tmp_path):
    assert GUARD.covers(REPO_ROOT / ".wakey")
    assert GUARD.covers(REPO_ROOT / ".wakey" / "wakey-plugin-state.json")
    assert GUARD.covers(REPO_ROOT / ".wakey" / "jobs" / "anything")
    assert not GUARD.covers(REPO_ROOT / "src" / "wakey" / "cli.py")

    home = tmp_path / "synthetic-home"
    home.mkdir()
    dense = r"D:\RealProjects\DenseAnalysis"
    other = r"D:\RealProjects\OtherProject"
    (home / "wakey-plugin-state.json").write_text(
        '{"workspaces":{"dense":"' + dense.replace("\\", "\\\\") + '"},"knownSessions":'
        '{"old":"' + other.replace("\\", "\\\\") + '"}}',
        encoding="utf-8",
    )
    roots = discover_forbidden_roots(home)
    guard = WorkspaceGuard(roots)
    assert guard.covers(Path(dense) / ".wakey" / "session.json")
    assert guard.covers(Path(other) / "script.py")
    assert guard.covers(home / "wakey-plugin-state.json")


def test_guard_blocks_read_write_listing_mutation_and_relative_aliases(tmp_path):
    real = tmp_path / "real-project"
    real.mkdir()
    secret = real / "result.txt"
    secret.write_text("original", encoding="utf-8")
    (real / "subdir").mkdir()

    guard = WorkspaceGuard([real])
    guard.install()
    guard.activate()
    try:
        for operation, forbidden_io in (
            ("read_text", lambda: secret.read_text(encoding="utf-8")),
            ("read_bytes", lambda: secret.read_bytes()),
            ("write_text", lambda: (real / "written.txt").write_text("new", encoding="utf-8")),
            ("listdir", lambda: os.listdir(real)),
            ("mkdir", lambda: os.mkdir(real / "created")),
            ("replace", lambda: os.replace(secret, real / "moved.txt")),
            ("relative read", lambda: Path(os.path.relpath(secret)).read_text(encoding="utf-8")),
            ("exists", lambda: secret.exists()),
            ("stat", lambda: os.stat(secret)),
            ("access", lambda: os.access(secret, os.F_OK)),
        ):
            try:
                forbidden_io()
            except WorkspaceAccessViolation as caught:
                assert "forbidden real project path" in str(caught)
            else:
                pytest.fail(f"{operation} was not blocked by the workspace guard")
        assert len(guard.violations) == 10
        assert all("forbidden real project path" in item for item in guard.violations)
        assert not issubclass(WorkspaceAccessViolation, Exception)
    finally:
        guard.deactivate()

    assert secret.read_text(encoding="utf-8") == "original"
    assert sorted(path.name for path in real.iterdir()) == ["result.txt", "subdir"]
