"""State home resolution: the install home, not the working directory."""
from __future__ import annotations

import json

from wakey import state


def test_install_home_is_the_checkout_of_the_executable(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    exe = repo / ".venv" / "Scripts" / "wakey.exe"
    exe.parent.mkdir(parents=True)
    monkeypatch.setattr(state.sys, "executable", str(exe))
    monkeypatch.delenv(state.ENV_INSTALL_HOME, raising=False)
    assert state.install_home() == (repo / ".wakey").resolve()


def test_install_home_override(tmp_path, monkeypatch):
    monkeypatch.setenv(state.ENV_INSTALL_HOME, str(tmp_path / "home"))
    assert state.install_home() == (tmp_path / "home").resolve()


def test_home_still_prefers_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path / "envhome"))
    monkeypatch.setattr(state.sys, "executable", str(tmp_path / "nowhere" / "python.exe"))
    assert state.home() == (tmp_path / "envhome").resolve()


def test_home_from_another_cwd_falls_back_to_the_install_home(tmp_path, monkeypatch):
    """The bug: `.wakey` resolved against the cwd of a DenseAnalysis session."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("WAKEY_HOME", raising=False)
    monkeypatch.delenv(state.ENV_INSTALL_HOME, raising=False)
    monkeypatch.setattr(state.sys, "executable",
                        str(repo / ".venv" / "Scripts" / "python.exe"))
    assert state.home() == (repo / ".wakey").resolve()


def test_read_daemons_carries_the_id_and_status():
    state.write_daemon_heartbeat("dense", pid=1, started_at=1_790_000_000.0,
                                 last_tick_at=1_790_000_010.0, poll_s=60.0,
                                 mode="shadow", shadow=True, status="stopped",
                                 id="d20261214-113013-8426")
    entry = state.read_daemons(now=1_790_000_020.0)[0]
    assert entry["id"] == "d20261214-113013-8426"
    assert entry["status"] == "stopped"
    assert entry["age_s"] == 10.0


def test_write_daemon_heartbeat_keeps_one_file_per_project():
    state.write_daemon_heartbeat("dense", pid=1, id="d1")
    state.write_daemon_heartbeat("dense", pid=2, id="d2")
    raw = json.loads((state.daemons_dir() / "dense.json").read_text(encoding="utf-8"))
    assert raw["id"] == "d2"
    assert len([path for path in state.daemons_dir().glob("*.json")]) == 1
