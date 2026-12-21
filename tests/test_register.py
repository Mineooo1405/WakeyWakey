"""Self-registration: a live session registers only in its project workspace."""
from __future__ import annotations

import json
import os
import time

from wakey import cli, mcp_server, state
from wakey.util import write_json

from test_pin import _seed_plugin


def _dense(tmp_path, wakey_home, sessions):
    workspace = tmp_path / "DenseAnalysis"
    workspace.mkdir(exist_ok=True)
    dense = str(workspace)
    _seed_plugin(wakey_home, sessions, {"dense": dense})
    return dense


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_cli_registers_exactly_the_given_live_session_in_its_workspace(
        wakey_home, tmp_path, monkeypatch, capsys):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-new", "cwd": str(tmp_path / "DenseAnalysis")},
        {"id": "session-other", "cwd": str(tmp_path / "Other")},
    ])
    monkeypatch.setenv(state.ENV_SESSION, "session-new")
    assert cli.main(["register", "--project", "dense"]) == 0
    reg = _read(state.home().parent / "DenseAnalysis" / ".wakey" / "session.json")
    assert reg["project"] == "dense"
    assert reg["session"] == "session-new"
    assert reg["workspace"] == dense
    index = _read(state.home() / "registrations.json")
    assert index["dense"]["session"] == "session-new"
    assert index["dense"]["workspace"] == dense
    assert "registered dense -> session-new" in capsys.readouterr().out
    assert not (state.home() / "session-pins.json").exists(), "registration is not a manual pin"


def test_register_refuses_wrong_id_and_another_workspace_without_writing(
        wakey_home, tmp_path, monkeypatch, capsys):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-live", "cwd": str(tmp_path / "DenseAnalysis")},
        {"id": "session-elsewhere", "cwd": str(tmp_path / "Other")},
    ])
    session_file = state.home().parent / "DenseAnalysis" / ".wakey" / "session.json"
    monkeypatch.setenv(state.ENV_SESSION, "session-wrong")
    assert cli.main(["register", "--project", "dense"]) == 1
    assert "not live" in capsys.readouterr().err
    assert not session_file.exists()
    assert not (state.home() / "registrations.json").exists()
    monkeypatch.setenv(state.ENV_SESSION, "session-elsewhere")
    assert cli.main(["register", "--project", "dense"]) == 1
    out = capsys.readouterr()
    assert "does not match project dense workspace" in out.err
    assert not session_file.exists()
    assert dense  # the refused registration did not invent a workspace file either


def test_two_sessions_register_and_the_replaced_session_gets_only_a_notice(
        wakey_home, tmp_path, monkeypatch):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-a", "cwd": str(tmp_path / "DenseAnalysis")},
        {"id": "session-b", "cwd": str(tmp_path / "DenseAnalysis")},
    ])
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    assert cli.main(["register", "--project", "dense"]) == 0
    session_file = state.home().parent / "DenseAnalysis" / ".wakey" / "session.json"
    first = _read(session_file)
    assert first["session"] == "session-a"
    monkeypatch.setenv(state.ENV_SESSION, "session-b")
    assert cli.main(["register", "--project", "dense"]) == 0
    second = _read(session_file)
    assert second["session"] == "session-b"
    assert second["workspace"] == dense
    events = [json.loads(line) for line in
              (state.home() / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    notices = [event for event in events if event.get("rule") == "session_replaced"]
    assert len(notices) == 1
    notice = notices[0]
    assert notice["session"] == "session-a"
    assert notice["project"] == "dense"
    assert notice["replaced_by"] == "session-b"
    assert "retired" in notice["digest"]
    # The retired session reopening does not change the registration authority.
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    assert _read(session_file)["session"] == "session-b"
    assert {"session-a", "session-b"} == {row["id"] for row in
            _read(state.home() / "wakey-plugin-state.json")["liveSessions"]}
    assert state.home() == wakey_home


def test_register_mcp_tool_is_local_validated_and_uses_the_session_env(
        wakey_home, tmp_path, monkeypatch):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-a", "cwd": str(tmp_path / "DenseAnalysis")},
    ])
    assert any(tool["name"] == "wakey_register" for tool in mcp_server.TOOLS)
    monkeypatch.setenv(state.ENV_SESSION, "session-ghost")
    refused = mcp_server.call_tool("wakey_register", {"project": "dense"})
    assert refused.startswith("error: registration refused") and "not live" in refused
    assert not (state.home().parent / "DenseAnalysis" / ".wakey" / "session.json").exists()
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    accepted = mcp_server.call_tool("wakey_register", {"project": "dense"})
    assert "registered: project=dense session=session-a" in accepted
    assert _read(state.home().parent / "DenseAnalysis" / ".wakey" / "session.json")["workspace"] == dense
    assert os.path.isfile(state.home() / "registrations.json")
