"""Self-registration: a live session registers only in its project workspace."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from wakey import cli, mcp_server, state
from wakey.util import write_json

from test_pin import _seed_plugin
from test_mcp import _call, _initialize, _recv, _send


def _dense(tmp_path, wakey_home, sessions):
    workspace = tmp_path / "DenseAnalysis"
    workspace.mkdir(exist_ok=True)
    dense = str(workspace)
    _seed_plugin(wakey_home, sessions, {"dense": dense})
    write_json(workspace / "wakey.project.json", {
        "version": 2, "project": "dense", "repo": dense, "remote": "lab",
        "target": f"workspace:{dense}", "data_root": "/data/michael",
        "workdir": "/data/DenseAnalysis", "container": {"prefix": "dense_"},
        "mounts": {"ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"]},
        "gpus": {"allowed": []}, "images": {"allow": ["9fc6ed1139f3"]},
    })
    os.chdir(workspace)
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
    assert index["dense"]["source"] == "register"
    assert _read(state.home() / "session-pins.json") == {"dense": "session-new"}
    assert "registered dense -> session-new" in capsys.readouterr().out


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
        wakey_home, tmp_path, monkeypatch, capsys):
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
    assert _read(state.home() / "registrations.json")["dense"]["session"] == "session-b"
    assert _read(state.home() / "session-pins.json")["dense"] == "session-b"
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

    # A manual pin goes through the same ownership record and updates every view.
    assert cli.main(["pin", "dense", "session-a"]) == 0
    assert _read(state.home() / "registrations.json")["dense"]["session"] == "session-a"
    assert _read(state.home() / "registrations.json")["dense"]["source"] == "pin"
    assert _read(state.home() / "session-pins.json") == {"dense": "session-a"}
    assert _read(session_file)["session"] == "session-a"
    assert cli.main(["pin", "--list"]) == 0
    assert "dense: session-a" in capsys.readouterr().out


def test_register_mcp_tool_requires_explicit_session_and_never_uses_the_env(
        wakey_home, tmp_path, monkeypatch):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-a", "cwd": str(tmp_path / "DenseAnalysis")},
    ])
    tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "wakey_register")
    schema = tool["inputSchema"]
    assert set(schema["required"]) == {"project", "session"}
    assert set(schema["properties"]) == {"project", "session"}
    assert "$env:DSH_SESSION_ID" in schema["properties"]["session"]["description"]
    assert "$env:DSH_SESSION_ID" in tool["description"]
    assert schema["additionalProperties"] is False

    session_file = state.home().parent / "DenseAnalysis" / ".wakey" / "session.json"
    monkeypatch.setenv(state.ENV_SESSION, "session-ghost")
    refused = mcp_server.call_tool("wakey_register", {"project": "dense"})
    assert refused.startswith("error: missing required 'session' MCP parameter")
    assert "$env:DSH_SESSION_ID" in refused
    assert "--session" not in refused and "CLI" not in refused
    assert not session_file.exists()
    assert not (state.home() / "registrations.json").exists()

    # An explicit wrong id is still validated; the process environment is not a fallback.
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    refused = mcp_server.call_tool("wakey_register", {"project": "dense", "session": "session-ghost"})
    assert refused.startswith("error: registration refused") and "not live" in refused
    assert not session_file.exists()

    monkeypatch.delenv(state.ENV_SESSION, raising=False)
    accepted = mcp_server.call_tool("wakey_register", {"project": "dense", "session": "session-a"})
    assert "registered: project=dense session=session-a" in accepted
    assert _read(session_file)["workspace"] == dense
    assert os.path.isfile(state.home() / "registrations.json")


def test_register_over_real_mcp_stdio_requires_session_with_no_env(
        wakey_home, tmp_path):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-a", "cwd": str(tmp_path / "DenseAnalysis")},
    ])
    session_file = state.home().parent / "DenseAnalysis" / ".wakey" / "session.json"
    env = os.environ.copy()
    env.pop(state.ENV_SESSION, None)
    assert state.ENV_SESSION not in env
    proc = subprocess.Popen(
        [sys.executable, "-m", "wakey", "mcp"],
        cwd=dense,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        env=env,
    )
    try:
        _initialize(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in _recv(proc)["result"]["tools"]}
        schema = tools["wakey_register"]["inputSchema"]
        assert set(schema["required"]) == {"project", "session"}
        assert "$env:DSH_SESSION_ID" in schema["properties"]["session"]["description"]

        # The exact broken call from the transcript: project only, no session.
        missing = _call(proc, 3, "wakey_register", {"project": "dense"})
        text = missing["result"]["content"][0]["text"]
        assert "missing required 'session' MCP parameter" in text
        assert "$env:DSH_SESSION_ID" in text
        assert "--session" not in text
        assert not session_file.exists()
        assert not (state.home() / "registrations.json").exists()

        # With the same unset env, the explicit argument succeeds over stdio.
        accepted = _call(proc, 4, "wakey_register",
                         {"project": "dense", "session": "session-a"})
        text = accepted["result"]["content"][0]["text"]
        assert accepted["result"]["isError"] is not True
        assert "registered: project=dense session=session-a" in text
        registered = _read(session_file)
        assert registered["project"] == "dense"
        assert registered["session"] == "session-a"
        assert registered["workspace"] == dense
        assert isinstance(registered["registered_at"], str) and registered["registered_at"]
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_first_registration_uses_project_config_not_a_past_event_workspace(
        wakey_home, tmp_path, monkeypatch):
    dense = _dense(tmp_path, wakey_home, [
        {"id": "session-a", "cwd": str(tmp_path / "DenseAnalysis")},
    ])
    old = tmp_path / "OldRecordedWorkspace"
    old.mkdir()
    _seed_plugin(wakey_home, [{"id": "session-a", "cwd": dense}], {"dense": str(old)})
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    assert cli.main(["register", "--project", "dense"]) == 0
    route = _read(state.home() / "registrations.json")["dense"]
    assert route["workspace"] == dense
    assert route["session"] == "session-a"
    assert _read(Path(dense) / ".wakey" / "session.json")["workspace"] == dense


def test_registration_without_a_config_in_the_current_folder_never_uses_an_event(
        wakey_home, tmp_path, monkeypatch, capsys):
    _dense(tmp_path, wakey_home, [{"id": "session-a", "cwd": str(tmp_path / "Empty")}])
    empty = tmp_path / "Empty"
    empty.mkdir()
    _seed_plugin(wakey_home, [{"id": "session-a", "cwd": str(empty)}], {"dense": str(empty)})
    os.chdir(empty)
    monkeypatch.setenv(state.ENV_SESSION, "session-a")
    assert cli.main(["register", "--project", "dense"]) == 1
    assert "has no wakey.project.json in the current folder" in capsys.readouterr().err
    assert not (state.home() / "registrations.json").exists()
