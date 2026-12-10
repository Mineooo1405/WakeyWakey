"""Reaper: jobs die with the Host on Windows, and must vanish visibly (`lost`)."""
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from helpers import wait_status
from wakey import cli, events, mcp_server, reap, state, supervisor, util

PY = sys.executable


def _fake_job(*, heartbeat_age: float = 300.0, supervisor_pid: int = 999999,
              pid: int = 999998, name: str = "case6", status: str = "running") -> Path:
    directory = state.make_job_dir()
    now = time.time()
    meta = {
        "id": directory.name,
        "name": name,
        "command": "python x.py",
        "cwd": os.getcwd(),
        "status": status,
        "started_at": now - heartbeat_age,
        "created_at": util.iso(now - heartbeat_age),
        "pid": pid,
        "supervisor_pid": supervisor_pid,
        "log": str(state.log_path(directory)),
        "mode": "spawn",
        "loop_key": name,
        "session": "session-test",
        "heartbeat_at": now - heartbeat_age,
    }
    state.save_meta(directory, meta)
    state.save_spec(directory, {"argv": ["python", "x.py"], "cwd": os.getcwd(),
                                "stall_min": 10.0, "timeout_s": 0.0, "loop_key": name,
                                "session": "session-test", "mode": "spawn"})
    state.log_path(directory).write_text(
        "loading dataset\nMemoryError: CUDA out of memory\n", encoding="utf-8")
    return directory


def _stream_events() -> list[dict]:
    path = state.stream_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_vanished_supervisor_becomes_one_lost_wake(wakey_home) -> None:
    directory = _fake_job()
    reaped = reap.reap_all()
    assert [meta["id"] for meta in reaped] == [directory.name]
    meta = state.load_meta(directory)
    assert meta["status"] == "lost"
    assert meta["label"] == "supervisor_lost"
    assert meta["exit_code"] is None
    assert [event["type"] for event in events.read_all(directory)].count("lost") == 1
    lost = [event for event in _stream_events() if event["type"] == "lost"]
    assert len(lost) == 1
    assert lost[0]["job"] == directory.name
    assert lost[0]["session"] == "session-test"
    assert lost[0]["loop_key"] == "case6"
    assert "lost" in lost[0]["digest"].lower()
    assert reap.reap_all() == []  # idempotent: never a second wake


def test_fresh_heartbeat_with_a_live_pid_is_not_reaped(wakey_home) -> None:
    directory = _fake_job(heartbeat_age=1.0, supervisor_pid=999999, pid=os.getpid())
    assert reap.reap_all() == []
    assert state.load_meta(directory)["status"] == "running"


def test_dead_supervisor_and_worker_are_reaped_immediately(wakey_home) -> None:
    # A quick app restart leaves the heartbeat only seconds old; both pids dead
    # must still reap at once instead of waiting for the 120 s rule.
    directory = _fake_job(heartbeat_age=0.5)
    reaped = reap.reap_all()
    assert [meta["id"] for meta in reaped] == [directory.name]
    assert state.load_meta(directory)["status"] == "lost"


def test_finished_job_is_not_reaped(wakey_home) -> None:
    directory = _fake_job(status="success")
    assert reap.reap_all() == []
    assert state.load_meta(directory)["status"] == "success"


def test_reap_loop_reaps_and_survives_errors(wakey_home, monkeypatch) -> None:
    directory = _fake_job(heartbeat_age=0.5)
    stop = threading.Event()
    thread = threading.Thread(target=mcp_server.reap_loop, args=(stop, 0.01), daemon=True)
    thread.start()
    deadline = time.time() + 5.0
    while time.time() < deadline and state.load_meta(directory)["status"] != "lost":
        time.sleep(0.05)
    stop.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert state.load_meta(directory)["status"] == "lost"

    def boom(*_args, **_kwargs):
        raise RuntimeError("reap failed")

    monkeypatch.setattr(mcp_server.reap, "reap_all", boom)
    stop2 = threading.Event()
    thread2 = threading.Thread(target=mcp_server.reap_loop, args=(stop2, 0.01), daemon=True)
    thread2.start()
    time.sleep(0.2)
    stop2.set()
    thread2.join(timeout=5.0)
    assert not thread2.is_alive()


def test_alive_but_silent_supervisor_is_reported(wakey_home) -> None:
    directory = _fake_job(supervisor_pid=os.getpid())
    reaped = reap.reap_all()
    assert [meta["id"] for meta in reaped] == [directory.name]
    assert state.load_meta(directory)["supervisor_state"] == "alive-but-silent"
    lost = [event for event in _stream_events() if event["type"] == "lost"]
    assert lost[0]["status"] == "lost" and lost[0]["label"] == "supervisor_lost"


def test_wait_for_event_returns_lost(wakey_home) -> None:
    directory = _fake_job()
    reap.reap_all()
    found = events.wait_for_event(consumer="t", timeout=0.2,
                                  types={"finished", "stall", "timeout", "lost"})
    assert found is not None and found[0] == directory


@pytest.mark.skipif(not util.IS_WINDOWS, reason="Windows creation flags only")
def test_spawn_detached_uses_a_hidden_console(monkeypatch) -> None:
    seen: list[dict] = []

    class FakeProc:
        pid = 777

    def fake_popen(argv, **kwargs):
        seen.append(kwargs)
        return FakeProc()

    monkeypatch.setattr(util.subprocess, "Popen", fake_popen)
    assert util.spawn_detached(["x"]) == 777
    flags = int(seen[0].get("creationflags") or 0)
    assert flags & util.CREATE_NO_WINDOW
    assert flags & util.CREATE_NEW_PROCESS_GROUP
    # DETACHED_PROCESS makes the uv trampoline console-less, and the real
    # interpreter then allocates a new visible console.
    assert not flags & 0x00000008
    assert seen[0]["stdin"] is util.subprocess.DEVNULL
    assert seen[0]["stdout"] is util.subprocess.DEVNULL
    assert seen[0]["stderr"] is util.subprocess.DEVNULL


@pytest.mark.skipif(not util.IS_WINDOWS, reason="Windows creation flags only")
def test_spawn_detached_log_file_still_uses_a_hidden_console(monkeypatch, tmp_path) -> None:
    seen: list[dict] = []

    class FakeProc:
        pid = 778

    def fake_popen(argv, **kwargs):
        seen.append(kwargs)
        return FakeProc()

    monkeypatch.setattr(util.subprocess, "Popen", fake_popen)
    log = tmp_path / "out.log"
    assert util.spawn_detached(["x"], out_path=log) == 778
    assert int(seen[0]["creationflags"]) & util.CREATE_NO_WINDOW
    assert not int(seen[0]["creationflags"]) & 0x00000008
    assert seen[0]["stdout"] is seen[0]["stderr"]
    assert seen[0]["stdout"] is not util.subprocess.DEVNULL


def test_lost_wake_falls_back_to_the_spec_session(wakey_home) -> None:
    directory = _fake_job()
    meta = state.load_meta(directory)
    meta.pop("session", None)
    state.save_meta(directory, meta)
    reaped = reap.reap(directory)
    assert reaped is not None
    streamed = [e for e in _stream_events() if e["type"] == "lost"]
    assert streamed and streamed[0]["session"] == "session-test"


def test_job_records_session_and_heartbeats(wakey_home, monkeypatch) -> None:
    monkeypatch.setenv(state.ENV_SESSION, "session-test-heartbeat")
    info = supervisor.start_job([PY, "-c", "import time; time.sleep(3)"], name="hb")
    directory = Path(info["dir"])
    meta = wait_status(directory, ("success",), timeout=40)
    assert meta["session"] == "session-test-heartbeat"
    assert meta["heartbeat_at"] >= meta["started_at"]
    assert meta["duration_s"] >= 2.0


def test_kill_stops_the_worker(wakey_home) -> None:
    info = supervisor.start_job([PY, "-c", "import time; time.sleep(60)"], name="killme")
    directory = Path(info["dir"])
    wait_status(directory, ("running",), timeout=20)
    assert cli.cmd_kill([directory.name]) == 0
    meta = wait_status(directory, ("failed", "success"), timeout=20)
    assert meta["status"] == "failed"
    assert not util.pid_state(int(meta["pid"]))[0]
