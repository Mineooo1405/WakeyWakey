"""End-to-end wake delivery: real emitters -> real stream -> real DSH bridge.

No lab, live session, Docker daemon or GPU is involved.  The fake Docker
drives the real daemon/monitor tick code; the real WakeyBridge in
plugin/wakey-bridge.js receives the resulting events through a fake DSH
session supplied by plugin/test/fixtures/e2e-fake-session.mjs.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path

from wakey import cli, daemon, monitor, project, remote

import test_daemon as td
import test_monitor as tm


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "plugin" / "test" / "fixtures" / "e2e-fake-session.mjs"
REAL_LAB_EVENTS = Path(__file__).parent / "fixtures" / "lab-events-683-684.jsonl"
SESSION = "e2e-fake-session-a"


def _fresh_home(tmp_path: Path, monkeypatch, name: str) -> Path:
    home = tmp_path / "rule-homes" / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WAKEY_HOME", str(home))
    return home


def _lines(home: Path) -> list[str]:
    path = home / "events.jsonl"
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run_bridge(home: Path, workspace: Path, session: str = SESSION) -> dict:
    env = os.environ.copy()
    env["WAKEY_HOME"] = str(home)
    completed = subprocess.run(
        ["node", str(HELPER), str(home), str(workspace), session],
        cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=30,
    )
    assert completed.returncode == 0, (
        f"fake-session bridge failed rc={completed.returncode}: {completed.stderr}")
    return json.loads(completed.stdout)


def _assert_exact_delivery(result: dict, expected: list[dict], session: str) -> None:
    ids = [event["id"] for event in expected]
    assert len(ids) == len(set(ids)), "test input ids must be unique"
    assert result["timedOut"] is False
    batches = result["batches"]
    assert all(batch["session"] == session for batch in batches)
    delivered_ids = [ident for batch in batches for ident in batch["ids"]]
    assert Counter(delivered_ids) == Counter(ids), (
        "every stream event must be acknowledged exactly once")
    assert all(len(rows) == 0 for rows in result["state"]["pending"].values())
    assert result["state"]["workspacePending"] == []
    assert result["state"]["undeliverable"] == []
    assert result["state"]["orphans"] == 0
    assert result["state"]["noId"] == 0
    assert Counter(result["state"]["delivered"]) == Counter(ids)
    # _ack runs only after the fake session's real followup/steer returned.
    # Check the delivered text too, not just the bridge's bookkeeping.
    assert len(result["messages"]) == len(batches)
    for received, batch in zip(result["messages"], batches):
        assert received["via"] in ("followup", "steer")
        assert received["text"] == batch["text"]
        assert received["text"].strip()
        assert f"to: {session}" in received["text"]


def _emit_monitor_matrix(tmp_path: Path, monkeypatch, target: str) -> tuple[list[str], list[dict]]:
    all_lines: list[str] = []
    all_events: list[dict] = []

    def run(name: str, rules: dict, drive) -> None:
        home = _fresh_home(tmp_path, monkeypatch, f"monitor-{name}")
        docker = tm.FakeDocker()
        clock = tm.Clock()
        clock.now = tm.BASE
        project = f"e2e_{name}"
        mon = monitor.Monitor(
            {"name_regex": "^e2e_", "exclude": [], "poll": 60.0, "project": project,
             "target": target, "container_to_job": "strip prefix: e2e_",
             "cap_per_rule_per_hour": 100, "rules": rules},
            f"e2e-monitor-{name}", runner=monitor.Runner(docker),
            clock=clock.call, sleep=lambda _seconds: None,
        )
        drive(docker, clock, mon, tmp_path)
        lines = _lines(home)
        assert lines, f"{name}: real Monitor.tick produced no stream event"
        all_lines.extend(lines)
        rows = [json.loads(line) for line in lines]
        assert all(row["project"] == project and row["target"] == target for row in rows)
        all_events.extend(rows)

    run("queue_empty", tm._quiet_rules(queue_empty={"enabled": True}),
        lambda docker, clock, mon, root: (
            setattr(clock, "now", tm.BASE), mon.tick(),
            setattr(clock, "now", tm.BASE + 600.0), mon.tick()))

    def drive_stall(docker, clock, mon, root):
        docker.names = ["e2e_run"]
        docker.inspect["e2e_run"] = tm.inspect_line(requests=[{"DeviceIDs": ["1"]}])
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "last")
        for now in (tm.BASE, tm.BASE + 600.0, tm.BASE + 1900.0):
            clock.now = now
            mon.tick()

    run("stall", tm._quiet_rules(stall={"enabled": True}), drive_stall)

    def drive_log_silent(docker, clock, mon, root):
        docker.names = ["e2e_cpu"]
        docker.inspect["e2e_cpu"] = tm.inspect_line(requests=[], env=[])
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "phase 1")
        for now in (tm.BASE, tm.BASE + 40 * 60.0, tm.BASE + 46 * 60.0):
            clock.now = now
            mon.tick()

    run("log_silent", tm._quiet_rules(log_silent={"enabled": True, "silent_min": 45}),
        drive_log_silent)

    pid_file = tmp_path / "rule-watcher.pid"
    pid_file.write_text("999999", encoding="utf-8")

    def drive_watcher(docker, clock, mon, root):
        original = monitor.pid_alive
        monitor.pid_alive = lambda *_args: False
        try:
            mon.tick()
        finally:
            monitor.pid_alive = original

    run("watcher_dead",
        tm._quiet_rules(watcher_dead={"enabled": True, "pid_file": str(pid_file),
                                      "max_age_min": 10}),
        drive_watcher)

    def drive_eta(docker, clock, mon, root):
        docker.names = ["e2e_eta"]
        docker.inspect["e2e_eta"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["0"]}], started=tm.started_at(tm.BASE - 60 * 60.0))
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step")
        for now in (tm.BASE, tm.BASE + 120 * 60.0, tm.BASE + 200 * 60.0):
            clock.now = now
            mon.tick()

    run("eta_exceeded",
        tm._quiet_rules(eta_exceeded={"enabled": True, "expected_min": 120, "factor": 1.5}),
        drive_eta)

    def drive_early_error(docker, clock, mon, root):
        docker.names = ["e2e_err"]
        docker.inspect["e2e_err"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["0"]}], started="2026-09-01T00:00:00.000000000Z",
            cid="cid-e2e-err")
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step ok")
        clock.now = tm.BASE
        mon.tick()
        docker.logs = lambda name, argv: tm.line_at(
            tm.BASE + 60.0, "Traceback (most recent call last):")
        clock.now = tm.BASE + 60.0
        mon.tick()

    run("early_error", tm._quiet_rules(early_error={"enabled": True}), drive_early_error)
    run("disk_low",
        tm._quiet_rules(disk_low={"enabled": True, "path": str(tmp_path),
                                  "min_free_gb": 10}),
        lambda docker, clock, mon, root: mon.tick())

    def drive_oom_restart(docker, clock, mon, root):
        docker.names = ["e2e_oom"]
        docker.inspect["e2e_oom"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["0"]}], oom=True, restarting=True)
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step")
        mon.tick()

    run("oom_restart",
        tm._quiet_rules(oom_killed={"enabled": True}, restarting={"enabled": True}),
        drive_oom_restart)

    def drive_monitor_exit(docker, clock, mon, root):
        docker.names = ["e2e_exit"]
        docker.inspect["e2e_exit"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["0"]}], env=[])
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step")
        clock.now = tm.BASE
        mon.tick()
        docker.names = []
        docker.inspect["e2e_exit"] = tm.inspect_line(
            running=False, status="exited", exit_code=1,
            finished=tm.started_at(tm.BASE + 60.0))
        clock.now = tm.BASE + 60.0
        mon.tick()

    run("container_exited", tm._quiet_rules(container_exited={"enabled": True}),
        drive_monitor_exit)

    results = tmp_path / "rule-results" / "out"
    result_glob = str(results / "*.json")

    def drive_results(docker, clock, mon, root):
        clock.now = tm.BASE
        mon.tick()
        results.mkdir(parents=True)
        (results / "results.json").write_text("{}", encoding="utf-8")
        clock.now = tm.BASE + 60.0
        mon.tick()

    run("results_ready",
        tm._quiet_rules(results_ready={"enabled": True, "globs": [result_glob]}),
        drive_results)
    return all_lines, all_events


def _emit_daemon_events(tmp_path: Path, monkeypatch, target: str) -> tuple[list[str], list[dict]]:
    all_lines: list[str] = []
    all_events: list[dict] = []

    def take(home: Path, count: int) -> list[dict]:
        lines = _lines(home)
        assert len(lines) == count, f"expected {count} daemon events, got {lines}"
        all_lines.extend(lines)
        rows = [json.loads(line) for line in lines]
        assert all(row["project"] == "dense" and row["target"] == target for row in rows)
        all_events.extend(rows)
        return rows

    def quiet_rules() -> dict:
        return {"rules": tm._quiet_rules(), "poll": 60, "target": target}

    # The real mid-job checkpoint path, including its second tick (no repeat).
    artifact = tmp_path / "daemon-progress"
    artifact.mkdir()
    home = _fresh_home(tmp_path, monkeypatch, "daemon-progress_check")
    td.running_row(expect_min=300.0)
    (artifact / "e_both_s0.log").write_text(
        "\n".join(td.step_line(step) for step in (10, 200, 400)) + "\n", encoding="utf-8")
    inst = daemon.Daemon(
        "dense", td.checkpoint_config(artifact), quiet_rules(),
        job_id="e2e-daemon-progress", mode="observe", runner=td.FakeDocker(),
        shell=td.free_cards(), read_text=lambda path: None, sleep=lambda seconds: None,
        log_tail=lambda path: ((artifact / path.rsplit("/", 1)[-1]).read_text(encoding="utf-8")
                               if (artifact / path.rsplit("/", 1)[-1]).is_file() else ""),
    )
    inst.tick()
    inst.tick()
    rows = take(home, 1)
    assert rows[0]["rule"] == "progress_check" and rows[0]["label"] == "progress_check"

    # Docker created a container but the command failed to start.
    home = _fresh_home(tmp_path, monkeypatch, "daemon-launch_failed")
    item = td.queue_row("smoke_missing", submitted_at="2026-12-28T08:00:00Z")
    shell = td.LaunchFailureShell("missing_command")
    inst = daemon.Daemon(
        "dense", td.config(), quiet_rules(), job_id="e2e-daemon-launch-failed",
        mode="smoke-only", runner=td.FakeDocker(), shell=shell,
        read_text=lambda path: None, sleep=lambda seconds: None,
    )
    assert inst._launch(item, 1_790_000_000.0) is None
    rows = take(home, 1)
    assert rows[0]["rule"] == "launch_failed" and rows[0]["label"] == "launch_failed"

    # The daemon's own launched-smoke exit path resolves to label completed.
    home = _fresh_home(tmp_path, monkeypatch, "daemon-completed")
    item = td.queue_row("smoke_c", submitted_at="2026-12-14T04:36:02Z")
    shell = td.SmokeShell()
    inst = daemon.Daemon(
        "dense", td.config(), quiet_rules(), job_id="e2e-daemon-completed",
        mode="smoke-only", runner=td.FakeDocker(), shell=shell,
        read_text=lambda path: None, sleep=lambda seconds: None,
    )
    inst._launch(item, 1_790_000_000.0)
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 0}
    inst._close_launched(1_790_000_060.0)
    rows = take(home, 1)
    assert rows[0]["rule"] == "container_exited" and rows[0]["label"] == "completed"
    return all_lines, all_events


def test_every_daemon_and_monitor_wake_rule_reaches_real_plugin_exactly_once(
        tmp_path, monkeypatch) -> None:
    workspace = tmp_path / "fake-workspace"
    workspace.mkdir()
    target = f"workspace:{workspace}"
    monitor_lines, monitor_events = _emit_monitor_matrix(tmp_path, monkeypatch, target)
    daemon_lines, daemon_events = _emit_daemon_events(tmp_path, monkeypatch, target)
    expected = monitor_events + daemon_events
    counts = Counter(event["rule"] for event in expected)
    assert counts == Counter({
        "queue_empty": 1, "stall": 1, "log_silent": 1, "watcher_dead": 1,
        "eta_exceeded": 1, "early_error": 1, "disk_low": 1, "oom_killed": 1,
        "restarting": 1, "container_exited": 2, "results_ready": 1,
        "progress_check": 1, "launch_failed": 1,
    })
    assert len(expected) == 14

    # The only thing copied is the stream produced by the real emitters; the
    # real plugin reads this combined file from its own temporary WAKEY_HOME.
    home = tmp_path / "plugin-home"
    home.mkdir()
    (home / "events.jsonl").write_text(
        "\n".join(monitor_lines + daemon_lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("WAKEY_HOME", str(home))
    result = _run_bridge(home, workspace)
    _assert_exact_delivery(result, expected, SESSION)
    assert all("undeliverable:" not in line for line in result["logs"])
    text = "\n".join(message["text"] for message in result["messages"])
    for label in ("queue_empty", "progress_check", "launch_failed",
                  "completed", "oom_killed", "restarting", "watcher_dead"):
        assert label in text


def test_real_observe_init_rules_wake_hung_containers_and_early_error_once_only(
        tmp_path, monkeypatch) -> None:
    """The init-generated config, real Monitor, and real plugin cover both kinds of hang."""
    workspace = tmp_path / "observe-project"
    workspace.mkdir()
    monkeypatch.setattr(remote, "load_remotes", lambda: {"lab": {"ssh": "lab"}})
    monkeypatch.setattr(remote, "get", lambda name: {"ssh": "lab"})
    assert cli.main([
        "project", "init", "--observe", "--project", "observe_e2e",
        "--repo", str(workspace), "--container-prefix", "obs_e2e_",
        "--workdir", "/mock",
    ]) == 0
    config = project.load(workspace / project.FILE_NAME)
    effective = project.monitor_rules(config)
    assert config["gpus"]["allowed"] == []
    assert [name for name, rule in effective["rules"].items() if rule["enabled"]] == [
        "stall", "log_silent", "early_error", "disk_low", "container_exited"]
    assert effective["rules"]["stall"]["stall_min"] == 30.0
    assert effective["rules"]["log_silent"]["silent_min"] == 40.0
    assert effective["rules"]["early_error"]["patterns"] == [
        "Traceback", "loss.*nan", "CUDA out of memory", "Killed"]
    assert effective["rules"]["disk_low"]["path"] == "/data/michael"
    assert effective["rules"]["disk_low"]["min_free_gb"] == 50.0
    assert effective["rules"]["queue_empty"]["enabled"] is False
    assert effective["rules"]["eta_exceeded"]["enabled"] is False

    all_lines: list[str] = []
    expected: list[dict] = []
    disk_above_floor = (
        "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
        "/dev/sda1 1000000000 100000000 900000000 10% /data/michael\n")

    def run(name: str, drive) -> list[dict]:
        home = _fresh_home(tmp_path, monkeypatch, f"observe-{name}")
        docker = tm.FakeDocker()
        docker.df = disk_above_floor
        clock = tm.Clock()
        clock.now = tm.BASE
        mon = monitor.Monitor(
            effective, f"e2e-observe-{name}", runner=monitor.Runner(docker),
            clock=clock.call, sleep=lambda _seconds: None,
        )
        drive(docker, clock, mon)
        lines = _lines(home)
        all_lines.extend(lines)
        rows = [json.loads(line) for line in lines]
        assert all(row["project"] == "observe_e2e"
                   and row["target"] == f"workspace:{workspace}" for row in rows)
        expected.extend(rows)
        return rows

    def drive_gpu_hang(docker, clock, mon) -> None:
        docker.names = ["obs_e2e_gpu_hang"]
        docker.inspect["obs_e2e_gpu_hang"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["2"]}], started=tm.started_at(tm.BASE),
            cid="cid-observe-gpu-hang")
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step 1")
        for now in (tm.BASE, tm.BASE + 29 * 60.0, tm.BASE + 31 * 60.0,
                    tm.BASE + 50 * 60.0):
            clock.now = now
            mon.tick()

    gpu_events = run("gpu-hang", drive_gpu_hang)
    assert [row["rule"] for row in gpu_events] == ["stall"]
    assert gpu_events[0]["gpus"] == {"obs_e2e_gpu_hang": [2]}
    assert gpu_events[0]["evidence"]["gpus"] == [2]

    def drive_cpu_hang(docker, clock, mon) -> None:
        docker.names = ["obs_e2e_cpu_hang"]
        docker.inspect["obs_e2e_cpu_hang"] = tm.inspect_line(
            requests=[], env=[], started=tm.started_at(tm.BASE),
            cid="cid-observe-cpu-hang")
        docker.logs = lambda name, argv: tm.line_at(tm.BASE, "step 1")
        for now in (tm.BASE, tm.BASE + 39 * 60.0, tm.BASE + 41 * 60.0,
                    tm.BASE + 60 * 60.0):
            clock.now = now
            mon.tick()

    cpu_events = run("cpu-hang", drive_cpu_hang)
    assert [row["rule"] for row in cpu_events] == ["log_silent"]
    assert cpu_events[0]["evidence"]["container"] == "obs_e2e_cpu_hang"

    def drive_early_error(docker, clock, mon) -> None:
        docker.names = ["obs_e2e_early_error"]
        docker.inspect["obs_e2e_early_error"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["3"]}], started=tm.started_at(tm.BASE),
            cid="cid-observe-early-error")

        def logs(name, argv):
            if clock.now == tm.BASE:
                return tm.line_at(tm.BASE, "step ok")
            return tm.line_at(tm.BASE + 60.0, "Traceback (most recent call last):")

        docker.logs = logs
        for now in (tm.BASE, tm.BASE + 60.0, tm.BASE + 120.0):
            clock.now = now
            mon.tick()

    error_events = run("early-error", drive_early_error)
    assert [row["rule"] for row in error_events] == ["early_error"]
    assert error_events[0]["evidence"]["container"] == "obs_e2e_early_error"

    def drive_healthy_slow(docker, clock, mon) -> None:
        docker.names = ["obs_e2e_healthy_gpu", "obs_e2e_healthy_cpu"]
        docker.inspect["obs_e2e_healthy_gpu"] = tm.inspect_line(
            requests=[{"DeviceIDs": ["1"]}], started=tm.started_at(tm.BASE),
            cid="cid-observe-healthy-gpu")
        docker.inspect["obs_e2e_healthy_cpu"] = tm.inspect_line(
            requests=[], env=[], started=tm.started_at(tm.BASE),
            cid="cid-observe-healthy-cpu")
        docker.logs = lambda name, argv: tm.line_at(clock.now, f"{name}: step ok")
        for minute in range(0, 81, 10):
            clock.now = tm.BASE + minute * 60.0
            mon.tick()

    assert run("healthy-slow", drive_healthy_slow) == []
    assert Counter(row["rule"] for row in expected) == Counter({
        "stall": 1, "log_silent": 1, "early_error": 1})

    home = tmp_path / "observe-plugin-home"
    home.mkdir()
    (home / "events.jsonl").write_text("\n".join(all_lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("WAKEY_HOME", str(home))
    result = _run_bridge(home, workspace)
    _assert_exact_delivery(result, expected, SESSION)
    assert all("undeliverable:" not in line for line in result["logs"])
    text = "\n".join(message["text"] for message in result["messages"])
    assert "stall" in text and "log_silent" in text and "early_error" in text
    assert "obs_e2e_gpu_hang" in text and "obs_e2e_cpu_hang" in text


def test_real_lab_events_683_and_684_replay_through_real_plugin(tmp_path, monkeypatch) -> None:
    raw = REAL_LAB_EVENTS.read_text(encoding="utf-8")
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert [event["seq"] for event in events] == [683, 684]
    empty_target, completed = events
    assert empty_target["id"] == "d20261230-135730-4761:683"
    assert empty_target["project"] == "mock" and empty_target["label"] == "progress_check"
    assert empty_target["target"] == "" and empty_target["session"] == ""
    assert completed["id"] == "d20261230-135730-4761:684"
    assert completed["project"] == "mock" and completed["label"] == "completed"
    assert completed["session"] == ""
    assert completed["target"] == "workspace:D:\\workspace\\wakey-mock"

    home = _fresh_home(tmp_path, monkeypatch, "lab-replay")
    shutil.copyfile(REAL_LAB_EVENTS, home / "events.jsonl")
    # This is the project's registration written by wakey register/pin. The
    # fake session below is the only live session at that workspace; no file
    # is written to or read from the real workspace itself.
    workspace = Path(completed["target"].removeprefix("workspace:"))
    (home / "registrations.json").write_text(json.dumps({
        "mock": {"session": SESSION, "workspace": str(workspace), "force": False},
    }), encoding="utf-8")
    result = _run_bridge(home, workspace)
    _assert_exact_delivery(result, events, SESSION)
    assert all("undeliverable:" not in line for line in result["logs"])
    text = "\n".join(message["text"] for message in result["messages"])
    assert "progress_check trace_progress" in text
    assert "container_exited mock_trace_progress exit=0 (completed)" in text
