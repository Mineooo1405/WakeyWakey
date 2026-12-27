"""The offline CPU scenario worker, including the PID-1-safe exit 137 path."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mock_scenarios.py"
SPEC = importlib.util.spec_from_file_location("mock_scenarios", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
mock_scenarios = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mock_scenarios)


class FakeChild:
    def __init__(self):
        self.pid = 4321
        self.calls: list[str] = []
        self.returncode = None

    def kill(self):
        self.calls.append("kill")
        if self.returncode is None:
            self.returncode = -9

    def wait(self):
        self.calls.append("wait")
        return self.returncode

    def poll(self):
        self.calls.append("poll")
        return self.returncode


def test_exit137_kills_a_child_then_exits_with_137(monkeypatch, capsys):
    child = FakeChild()
    seen: list[list[str]] = []

    def fake_popen(argv):
        seen.append(argv)
        return child

    monkeypatch.setattr(mock_scenarios.subprocess, "Popen", fake_popen)
    assert mock_scenarios.kill_child_then_exit_137() == 137
    assert child.calls[:3] == ["kill", "wait", "poll"]
    assert child.calls.count("kill") == 1
    assert child.returncode == -9
    assert seen and seen[0][0] == sys.executable
    output = capsys.readouterr().out
    assert "child pid 4321" in output
    assert "exiting parent with 137" in output


@pytest.mark.skipif(os.name != "posix", reason="the real child SIGKILL test runs on POSIX/Linux")
def test_exit137_script_really_kills_its_child_on_posix():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "exit137"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 137, result.stderr
    assert "killed by SIGKILL" in result.stdout
    assert "exiting parent with 137" in result.stdout
