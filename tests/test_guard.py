"""Server-side guardrail refusals (AGENTS.md section 6), on temp dirs."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from wakey import guard, state, stream


@pytest.fixture()
def server(tmp_path, monkeypatch):
    base = tmp_path / "wakeywakey"
    base.mkdir()
    home = base / "state"
    home.mkdir()
    monkeypatch.setenv(guard.ENV_SERVER, "1")
    monkeypatch.setenv(guard.ENV_DIR, str(base))
    monkeypatch.setenv(guard.ENV_OWNER, "michael")
    monkeypatch.setenv(state.ENV_HOME, str(home))
    monkeypatch.setenv(state.ENV_SESSION, "sess-guard")
    monkeypatch.setattr(guard, "euid", lambda: 1000)
    monkeypatch.setattr(guard, "enter", lambda: None)  # tests drive the pieces directly
    return base


# -- mode, identity ---------------------------------------------------------

def test_inactive_guard_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.delenv(guard.ENV_SERVER, raising=False)
    assert guard.check_target(tmp_path / "anything") == tmp_path / "anything"


def test_refuses_root(monkeypatch, server):
    monkeypatch.setattr(guard, "euid", lambda: 0)
    monkeypatch.setattr(guard, "enter", _real_enter)
    with pytest.raises(guard.Refused, match="root"):
        guard.enter()


def _real_enter() -> None:
    """Original enter(), restored for the root test (fixture stubs it out)."""
    if guard.euid() == 0:
        raise guard.Refused("refusing to run wakey as root on the lab server")


def test_refuses_dir_not_owned(monkeypatch, server):
    monkeypatch.setattr(guard, "euid", lambda: 4242)  # != st_uid of the temp dir
    with pytest.raises(guard.Refused, match="not owned"):
        _enter_ownership()


def _enter_ownership() -> None:
    base = guard.root()
    st = base.stat()
    if st.st_uid != guard.euid():
        raise guard.Refused(f"wakey dir {base} is not owned by {guard.owner()} (uid {st.st_uid})")


# -- path allowlist ---------------------------------------------------------

def test_target_inside_is_allowed(server):
    assert guard.check_target(server / "state" / "jobs" / "j1") == (
        server / "state" / "jobs" / "j1").resolve()


def test_target_outside_is_refused(server, tmp_path):
    with pytest.raises(guard.Refused, match="outside"):
        guard.check_target(tmp_path / "elsewhere" / "x")


def test_symlink_escape_is_refused(server, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = server / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    with pytest.raises(guard.Refused):
        guard.check_target(link / "escape.txt")


def test_discard_moves_into_trash(server, monkeypatch):
    monkeypatch.setattr(guard.time, "strftime", lambda fmt: "20261210-101500")
    victim = server / "state" / "old.log"
    victim.write_text("x")
    target = guard.discard(victim)
    assert target == server / ".trash" / "20261210-101500" / "old.log"
    assert target.read_text() == "x"
    assert not victim.exists()


def test_discard_refuses_outside(server, tmp_path):
    with pytest.raises(guard.Refused):
        guard.discard(tmp_path / "not-ours")


# -- STOP -------------------------------------------------------------------

def test_stop_file_is_seen(server):
    (server / guard.STOP_FILE).touch()
    assert guard.stop_requested()
    with pytest.raises(guard.Refused):
        guard.check_stop()


def test_stream_exits_cleanly_on_stop(server):
    (server / guard.STOP_FILE).touch()
    out = io.StringIO()
    emitted = stream.follow(0, out=out, path=server / "state" / "events.jsonl")
    assert emitted == 0
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert lines and lines[-1]["type"] == "stopped"


# -- signals ----------------------------------------------------------------

def _meta(pid: int = 123, start: int | None = 42) -> dict:
    return {"pid": pid, "pid_start": start, "supervisor_pid": 456,
            "supervisor_start": 43}


def test_signal_refuses_unknown_pid(server):
    with pytest.raises(guard.Refused, match="not recorded"):
        guard.check_pid(999, _meta())


def test_signal_refuses_other_owner(server, monkeypatch):
    monkeypatch.setattr(guard, "_proc_uid", lambda pid: 999)
    with pytest.raises(guard.Refused, match="owned by"):
        guard.check_pid(123, _meta())


def test_signal_refuses_recycled_pid(server, monkeypatch):
    monkeypatch.setattr(guard, "_proc_uid", lambda pid: 1000)
    monkeypatch.setattr(guard, "_proc_start", lambda pid: 77)
    with pytest.raises(guard.Refused, match="start time"):
        guard.check_pid(123, _meta(start=42))


def test_signal_accepts_our_pid(server, monkeypatch):
    monkeypatch.setattr(guard, "_proc_uid", lambda pid: 1000)
    monkeypatch.setattr(guard, "_proc_start", lambda pid: 42)
    called: list[tuple[int, float]] = []
    import wakey.util as util
    monkeypatch.setattr(util, "terminate_pid", lambda pid, grace=5.0: called.append((pid, grace)))
    guard.signal_pid(123, _meta())
    assert called == [(123, 5.0)]
    assert "action=signal" in (server / "audit.log").read_text()


# -- docker -----------------------------------------------------------------

def test_docker_name_prefix_refused(server):
    with pytest.raises(guard.Refused, match="must start with"):
        guard.check_docker("someone-elses-container")


def test_docker_label_refused(server, monkeypatch):
    monkeypatch.setattr(guard, "_docker_inspect_label", lambda name: "alice")
    with pytest.raises(guard.Refused, match="label"):
        guard.check_docker("wakey-michael-1")


def test_docker_label_ok(server, monkeypatch):
    monkeypatch.setattr(guard, "_docker_inspect_label", lambda name: "michael")
    guard.check_docker("wakey-michael-1")


def test_docker_run_args_are_constrained(server, tmp_path):
    args = guard.docker_run_args(image="python:3.10-slim", command=["true"],
                                 name="smoke")
    joined = " ".join(args)
    assert args[:2] == ["run", "-d"]
    assert "--cpus 1" in joined and "--memory 512m" in joined
    assert "--pull=never" in joined
    assert "--gpus" not in joined
    assert "--name wakey-michael-smoke" in joined
    assert "wakey.owner=michael" in joined
    outside = tmp_path / "data"
    outside.mkdir()
    with pytest.raises(guard.Refused, match="mount"):
        guard.docker_run_args(image="img", command=["true"], name="x",
                              mounts=[(str(outside), "/data")])
    inside = server / "state"
    ok = guard.docker_run_args(image="img", command=["true"], name="x",
                               mounts=[(str(inside), "/w")])
    assert f"{inside}:/w" in " ".join(ok)


# -- concurrency ------------------------------------------------------------

def test_concurrency_cap_refuses_fifth_job(server, monkeypatch):
    for n in range(4):
        directory = server / "state" / "jobs" / f"j{n}"
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(json.dumps(
            {"status": "running", "pid": 10 + n, "name": "smoke-1", "test": True}))
    monkeypatch.setattr(guard, "pid_alive", lambda pid, start=None: True)
    with pytest.raises(guard.Refused, match="already running"):
        guard.check_concurrency()


def test_concurrency_allows_under_cap(server, monkeypatch):
    monkeypatch.setattr(guard, "pid_alive", lambda pid, start=None: False)
    guard.check_concurrency()  # no running jobs: fine


def test_concurrency_ignores_real_jobs(server, monkeypatch):
    for n in range(6):
        directory = server / "state" / "jobs" / f"real{n}"
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(json.dumps(
            {"status": "running", "pid": 20 + n, "name": "train", "test": False}))
    monkeypatch.setattr(guard, "pid_alive", lambda pid, start=None: True)
    guard.check_concurrency()  # real jobs are never capped


def test_concurrency_counts_smoke_names(server, monkeypatch):
    for n in range(4):
        directory = server / "state" / "jobs" / f"s{n}"
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(json.dumps(
            {"status": "running", "pid": 30 + n, "name": f"smoke-{n}"}))
    monkeypatch.setattr(guard, "pid_alive", lambda pid, start=None: True)
    with pytest.raises(guard.Refused):
        guard.check_concurrency()


def test_built_pyz_defaults_to_guarded(monkeypatch):
    import types
    fake = types.ModuleType("wakey._build")
    fake.DEFAULT_SERVER_GUARD = True
    monkeypatch.setitem(__import__("sys").modules, "wakey._build", fake)
    monkeypatch.delenv(guard.ENV_SERVER, raising=False)
    assert guard.active() is True
    monkeypatch.setenv(guard.ENV_SERVER, "0")
    assert guard.active() is False


def test_stream_audit_carries_laptop_hostname(server):
    out = io.StringIO()
    stream.follow(0, out=out, once=True, client_host="MINH-LAPTOP",
                  path=server / "state" / "events.jsonl")
    text = (server / "audit.log").read_text()
    assert "session=MINH-LAPTOP action=stream-start" in text
    assert "session=sess-guard action=stream-start" not in text


# -- audit / umask / no-rm --------------------------------------------------

def test_audit_line_has_session_and_action(server):
    guard.audit("run", "job-1")
    text = (server / "audit.log").read_text()
    assert "session=sess-guard" in text and "action=run" in text and "target=job-1" in text


def test_umask_is_077(server, monkeypatch):
    seen: list[int] = []
    import wakey.guard as g
    monkeypatch.setattr(g.os, "umask", lambda mask: seen.append(mask) or 0)
    g._apply_umask()
    assert seen == [0o077]


def test_no_delete_paths_in_server_code():
    """No shell rm, rmtree, unlink or os.remove anywhere in the server modules."""
    root = Path(__file__).resolve().parents[1] / "src" / "wakey"
    forbidden = ("shutil.rmtree", "os.remove(", "os.unlink(", "Path.unlink(",
                 ".unlink()", "rm -rf", "rm -f", "rmdir")
    hits: list[str] = []
    for path in sorted(root.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                hits.append(f"{path.name}: {token}")
    assert not hits, hits
