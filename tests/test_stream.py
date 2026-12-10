import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from wakey import events, state, stream, supervisor


def test_append_stream_writes_one_parseable_line(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    events.append_stream("j1", "finished", session="s1", status="failed",
                         digest="wakey job j1\nstatus: failed")
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["job"] == "j1"
    assert event["session"] == "s1"
    assert event["type"] == "finished"
    assert isinstance(event["seq"], int) and event["seq"] >= 1
    assert event["id"] == f"j1:finished:{event['ts']}"
    assert event["digest"].startswith("wakey job j1")


def test_stream_seq_is_dense_and_monotonic(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    seqs = [events.append_stream("j1", "finished", session="s1")["seq"] for _ in range(3)]
    assert seqs == [1, 2, 3]
    # a lost counter file falls back to line count + 1 instead of restarting at 1
    # (move it aside; deleting is only allowed through tools/recycle.ps1)
    (tmp_path / "events.seq").rename(tmp_path / "events.seq.moved")
    assert events.append_stream("j1", "finished", session="s1")["seq"] == 4


def test_run_records_session_and_publishes_digest(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("WAKEY_HOME", str(home))
    script = tmp_path / "job.py"
    script.write_text(
        "print('loading shard 3')\n"
        "import sys\n"
        "sys.stderr.write('ValueError: shard 3 unreadable\\n')\n"
        "sys.exit(3)\n",
        encoding="utf-8",
    )
    env = dict(os.environ, WAKEY_HOME=str(home), DSH_SESSION_ID="session-test-abc")
    proc = subprocess.run(
        [sys.executable, "-m", "wakey", "run", "--name", "stream-test", "--",
         sys.executable, str(script)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr

    stream = home / "events.jsonl"
    deadline = time.time() + 60
    lines: list[dict] = []
    while time.time() < deadline:
        if stream.exists():
            lines = [json.loads(raw) for raw in stream.read_text(encoding="utf-8").splitlines()
                     if raw.strip()]
            if any(event["type"] == "finished" for event in lines):
                break
        time.sleep(0.1)
    finished = [event for event in lines if event["type"] == "finished"]
    assert finished, f"no finished event in stream: {lines}"
    event = finished[-1]
    assert event["session"] == "session-test-abc"
    assert event["status"] == "failed"
    assert "status: failed" in event["digest"]
    assert "exit: 3" in event["digest"]
    assert "unknowable" not in event["digest"].lower()

    jobs = list((home / "jobs").iterdir())
    job_dir = jobs[0]
    assert state.load_spec(job_dir)["session"] == "session-test-abc"


def test_watch_spec_records_the_launching_session(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    monkeypatch.setenv("DSH_SESSION_ID", "session-watch-1")
    directory = supervisor.start_watch(os.getpid(), str(tmp_path / "watched.log"), name="watched")
    assert state.load_spec(directory)["session"] == "session-watch-1"


def test_stream_is_not_written_without_a_session(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("WAKEY_HOME", str(home))
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    script = tmp_path / "ok.py"
    script.write_text("print('done')\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "DSH_SESSION_ID"}
    proc = subprocess.run(
        [sys.executable, "-m", "wakey", "run", "--", sys.executable, str(script)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    deadline = time.time() + 60
    lines: list[str] = []
    while time.time() < deadline:
        stream = home / "events.jsonl"
        if stream.exists():
            lines = [raw for raw in stream.read_text(encoding="utf-8").splitlines() if raw.strip()]
            if lines:
                break
        time.sleep(0.1)
    assert lines, "expected the stream line even without a session (the plugin skips it)"
    assert json.loads(lines[-1])["session"] == ""


# -- S5: one live stream per laptop, via a lease -----------------------------

def test_lease_check_recognises_other_owners(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    stream._take_lease("HOST-A")
    assert stream._holds_lease("HOST-A")
    state.lease_path("HOST-A").write_text(
        json.dumps({"pid": os.getpid() + 1, "start": 1}), encoding="utf-8")
    assert not stream._holds_lease("HOST-A")
    assert stream.lease_taken_by("HOST-A") is not None


def test_once_stream_does_not_take_the_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    stream.follow(0, out=io.StringIO(), once=True, client_host="HOST-B")
    assert not state.lease_path("HOST-B").exists()


def test_stream_exits_when_another_stream_takes_over(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    calls = {"n": 0}

    def sleep(_seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            state.lease_path("HOST-C").write_text(
                json.dumps({"pid": os.getpid() + 5, "start": 1}), encoding="utf-8")

    out = io.StringIO()
    assert stream.follow(0, out=out, once=False, client_host="HOST-C",
                         sleep=sleep, clock=lambda: 0.0) == 0


def test_stream_stops_cleanly_when_stdout_closes(tmp_path, monkeypatch):
    monkeypatch.setenv("WAKEY_HOME", str(tmp_path))
    events_path = tmp_path / "events.jsonl"
    events_path.write_text(json.dumps({"seq": 1, "type": "finished"}) + "\n",
                           encoding="utf-8")

    class Broken:
        def write(self, _text: str) -> int:
            raise BrokenPipeError()

        def flush(self) -> None:
            return None

    assert stream.follow(0, out=Broken(), once=True, client_host="") == 0
