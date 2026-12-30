"""Project monitor: read-only probes, per-rule episodes and wake caps."""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone

import pytest

from wakey import digest, events, monitor, state

BASE = 1_790_000_000.0  # synthetic wall clock (2026-09); log stamps derive from it
STARTED = "2026-09-01T00:00:00.000000000Z"


def ok(out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, out, "")


def line_at(epoch: float, text: str = "step") -> str:
    stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{stamp} {text}\n"


def started_at(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class FakeDocker:
    """Fake docker/nvidia-smi/df/ps: records every argv, returns scripted output."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.names: list[str] = []
        self.inspect: dict[str, str] = {}
        self.gone: set[str] = set()
        self.logs = lambda name, argv: ""
        self.tail = "tail line\n"
        self.util = "0, 0\n1, 0\n2, 0\n3, 0\n"
        self.df = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 1000000 500000 500000 50% /\n"
        self.ps = ""

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return ok("\n".join(self.names))
        if argv[:2] == ["docker", "inspect"]:
            name = argv[-1]
            if name in self.gone:
                return subprocess.CompletedProcess(argv, 1, "",
                                                   f"Error: No such object: {name}")
            line = self.inspect[name]
            if isinstance(line, str) and line.endswith("|cid-1"):
                # Default fixtures get a stable id per name; explicit ids stay.
                line = line[:-len("cid-1")] + "cid-" + name
            return ok(line)
        if argv[:2] == ["docker", "logs"]:
            if "--tail" in argv:
                return ok(self.tail)
            return ok(self.logs(argv[-1], argv))
        if argv[:1] == ["nvidia-smi"]:
            return ok(self.util)
        if argv[:1] == ["df"]:
            return ok(self.df)
        if argv[:1] == ["ps"]:
            return ok(self.ps)
        raise AssertionError(f"unexpected command: {argv}")

    def inspected(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[:2] == ["docker", "inspect"]]

    def logged(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[:2] == ["docker", "logs"]]


def inspect_line(requests: list[dict] | None = None, env: list[str] | None = None,
                 running: bool = True, log_path: str = "/var/log/x.log",
                 oom: bool = False, restarting: bool = False,
                 started: str | None = STARTED, status: str | None = None,
                 exit_code: int = 0, finished: str = "0001-01-01T00:00:00Z",
                 cid: str = "cid-1") -> str:
    if status is None:
        status = "running" if running else "exited"
    return "|".join([log_path, "true" if running else "false", json.dumps(status),
                     "true" if oom else "false", "true" if restarting else "false",
                     started if started is not None else "0001-01-01T00:00:00Z",
                     json.dumps(exit_code), finished,
                     json.dumps(requests or []), json.dumps(env or []), cid])


class Clock:
    def __init__(self) -> None:
        self.now = BASE

    def call(self) -> float:
        return self.now


def make_monitor(docker: FakeDocker, clock: Clock, emitted: list, *,
                 job_id: str = "m-test-0001", exclude: list[str] | None = None,
                 rules: dict | None = None, extra: dict | None = None,
                 die=None) -> monitor.Monitor:
    config = {"name_regex": "^da_", "exclude": exclude or ["ejpark_cl"],
              "empty_min": 10.0, "stall_min": 30.0, "poll": 60.0,
              "target": "da_orchestrator", "project": "dense"}
    if rules is not None:
        config["rules"] = rules
    if extra:
        config.update(extra)
    return monitor.Monitor(config, job_id, runner=monitor.Runner(docker),
                           emit=emitted.append, clock=clock.call, sleep=lambda _s: None,
                           die=die)


def only(rule: str, **opts) -> dict:
    return {rule: {"enabled": True, **opts}}


def test_default_digest_is_attached_to_emitted_events() -> None:
    """dsh delivery uses the digest text, so every emitted monitor event carries one."""
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted)
    mon._emit({"rule": "queue_empty", "label": "queue_empty", "idle_min": 10.0,
               "containers": [], "gpus": {}, "util": {}})
    assert len(emitted) == 1
    text = emitted[0]["digest"]
    assert "queue_empty" in text
    assert "da_orchestrator" in text


def test_colbert_cpu_phase_makes_no_stall_and_no_log_silent() -> None:
    """GPU pinned at 0% but the log grows: activity, no stall, no log_silent."""
    docker = FakeDocker()
    docker.names = ["da_colbert"]
    docker.inspect["da_colbert"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    for tick in range(0, 6):
        clock.now = BASE + tick * 600.0
        docker.logs = lambda name, argv, t=tick: line_at(BASE + t * 600.0, f"loss {t}")
        mon.tick()
    assert emitted == [], "growing log must re-arm the stall timer"
    assert set(docker.inspected()) == {"da_colbert"}
    assert set(docker.logged()) == {"da_colbert"}


def test_silent_hang_emits_one_stall_and_rearms_on_new_log_line() -> None:
    docker = FakeDocker()
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line(requests=[{"DeviceIDs": ["1"]}])
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.logs = lambda name, argv: line_at(BASE, "last")
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert emitted == []
    clock.now = BASE + 1900.0
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "stall"
    assert emitted[0]["containers"] == ["da_run"]
    assert emitted[0]["gpus"] == {"da_run": [1]}
    assert emitted[0]["target"] == "da_orchestrator"
    assert emitted[0]["evidence"]["container"] == "da_run"
    clock.now = BASE + 2500.0
    mon.tick()
    assert len(emitted) == 1
    clock.now = BASE + 2590.0
    docker.logs = lambda name, argv: line_at(BASE + 2590.0, "new")
    mon.tick()
    assert len(emitted) == 1, "new line is activity"
    clock.now = BASE + 4400.0
    docker.logs = lambda name, argv: line_at(BASE + 2590.0, "new")
    mon.tick()
    assert len(emitted) == 2, "after re-arming, a new silence is a new episode"


def test_queue_empty_once_after_tolerance_then_rearms_on_new_container() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "queue_empty"
    assert emitted[0]["containers"] == []
    clock.now = BASE + 1200.0
    mon.tick()
    assert len(emitted) == 1, "no repeat while the queue stays empty"
    docker.names = ["da_new"]
    docker.inspect["da_new"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    docker.logs = lambda name, argv: line_at(clock.now, "step")
    clock.now = BASE + 1300.0
    mon.tick()
    docker.names = []
    clock.now = BASE + 1400.0
    mon.tick()
    clock.now = BASE + 2000.0
    mon.tick()
    assert len(emitted) == 2 and emitted[1]["rule"] == "queue_empty"


def _watcher_extra(tmp_path, lines: list[str]) -> dict:
    queue_log = tmp_path / "queue.log"
    queue_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"container_to_job": "strip prefix: da_",
            "watchers": [{"name": "main", "queue_log_file": str(queue_log)}]}


def _quiet_rules(**on) -> dict:
    names = ("queue_empty", "stall", "log_silent", "watcher_dead", "eta_exceeded",
             "early_error", "disk_low", "oom_killed", "restarting", "container_exited",
             "results_ready")
    out = {name: {"enabled": False} for name in names}
    out.update(on)
    return out


def test_queue_empty_ignores_a_hand_run_container(tmp_path) -> None:
    """The lab #285/#287 case: a smoke started outside the watcher is not a queue transition."""
    extra = _watcher_extra(tmp_path, [
        "2026-12-16T02:20:24Z launched job1 on device 0 (timeout 12400s)",
        "2026-12-16T02:20:24Z queue complete"])
    rules = _quiet_rules(queue_empty={"enabled": True, "empty_min": 10})
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=rules, extra=extra)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"]
    docker.names = ["da_title_anchor_wa_smoke"]
    docker.inspect["da_title_anchor_wa_smoke"] = inspect_line(
        requests=[{"DeviceIDs": ["0"]}], cid="cid-smoke")
    clock.now = BASE + 700.0
    mon.tick()
    docker.names = []
    clock.now = BASE + 800.0
    mon.tick()
    clock.now = BASE + 1500.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"], (
        "a container the watcher did not launch must not re-arm queue_empty")
    assert docker.inspected() == ["da_title_anchor_wa_smoke"]


def test_queue_empty_refires_after_a_watcher_launched_container(tmp_path) -> None:
    extra = _watcher_extra(tmp_path, [
        "2026-12-16T02:20:24Z launched job2 on device 0 (timeout 12400s)",
        "2026-12-16T02:20:24Z queue complete"])
    rules = _quiet_rules(queue_empty={"enabled": True, "empty_min": 10})
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=rules, extra=extra)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"]
    docker.names = ["da_job2"]
    docker.inspect["da_job2"] = inspect_line(requests=[{"DeviceIDs": ["1"]}], cid="cid-2")
    clock.now = BASE + 700.0
    mon.tick()
    docker.names = []
    clock.now = BASE + 800.0
    mon.tick()
    clock.now = BASE + 1400.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty", "queue_empty"]
    assert emitted[1]["idle_min"] >= 10.0


def test_queue_empty_without_external_watcher_counts_all_project_containers() -> None:
    """Mock has no external watcher: its own daemon-launched containers are the queue."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    rules = _quiet_rules(queue_empty={"enabled": True, "empty_min": 10})
    mon = make_monitor(docker, clock, emitted, rules=rules)
    docker.logs = lambda name, argv: line_at(BASE, "running")

    clock.now = BASE
    mon.tick()
    docker.names = ["da_any_job"]
    docker.inspect["da_any_job"] = inspect_line(cid="cid-any")
    clock.now = BASE + 60
    mon.tick()
    clock.now = BASE + 3600
    mon.tick()
    assert [event["rule"] for event in emitted] == [], (
        "the empty timer must stay reset while any matching container runs")

    docker.names = []
    clock.now = BASE + 3610
    mon.tick()
    clock.now = BASE + 4209.9
    mon.tick()
    assert emitted == [], "ten empty minutes start when the last container ended"
    clock.now = BASE + 4210
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"]
    assert emitted[0]["idle_min"] == pytest.approx(10.0, abs=0.1)

    docker.names = ["da_next_job"]
    docker.inspect["da_next_job"] = inspect_line(cid="cid-next")
    clock.now = BASE + 4220
    mon.tick()
    clock.now = BASE + 4500
    mon.tick()
    assert len(emitted) == 1, "a new matching container ends the empty episode"

    docker.names = []
    clock.now = BASE + 4510
    mon.tick()
    clock.now = BASE + 5109.9
    mon.tick()
    assert len(emitted) == 1
    clock.now = BASE + 5110
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty", "queue_empty"]


def test_queue_empty_refire_gate_uses_the_drained_marker_mtime(tmp_path) -> None:
    marker = tmp_path / "watcher.drained"
    _write_at(marker, BASE)
    extra = _watcher_extra(tmp_path, ["2026-12-16T02:20:24Z launched job1 on device 0"])
    extra["watchers"][0]["drained_file"] = str(marker)
    rules = _quiet_rules(queue_empty={"enabled": True, "empty_min": 10})
    mon = make_monitor(FakeDocker(), Clock(), [], rules=rules, extra=extra)
    mon._remember_queue_empty_history(fired_at=BASE + 10.0)
    _write_at(marker, BASE + 20.0)
    assert mon._queue_empty_allowed() is True
    _write_at(marker, BASE + 5.0)
    assert mon._queue_empty_allowed() is False
    mon._remember_queue_empty_history(watcher_job=True)
    assert mon._queue_empty_allowed() is True


def test_non_matching_containers_are_never_inspected_or_read() -> None:
    docker = FakeDocker()
    docker.names = ["da_main", "ejpark_cl", "someone_else", "da_ejpark_cl_run"]
    for name in ["da_main", "da_ejpark_cl_run"]:
        docker.inspect[name] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    clock = Clock()
    mon = make_monitor(docker, clock, [])
    mon.tick()
    assert docker.inspected() == ["da_main"]
    assert docker.logged() == ["da_main"]


def test_unknown_gpu_mapping_disables_stall_events() -> None:
    docker = FakeDocker()
    docker.names = ["da_mystery"]
    docker.inspect["da_mystery"] = inspect_line(requests=[], env=[])
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    mon._start_meta()
    docker.logs = lambda name, argv: line_at(BASE, "stuck")
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 1900.0
    mon.tick()
    assert emitted == [], "no GPU mapping means no stall judgement"
    assert mon.state.unknown_gpus == ["da_mystery"]


def test_gpu_utilization_read_only_for_matching_containers() -> None:
    docker = FakeDocker()
    docker.names = ["da_a", "da_b"]
    docker.inspect["da_a"] = inspect_line(requests=[{"DeviceIDs": ["2"]}])
    docker.inspect["da_b"] = inspect_line(requests=[{"DeviceIDs": ["3"]}])
    clock = Clock()
    mon = make_monitor(docker, clock, [])
    mon.tick()
    assert len([argv for argv in docker.calls if argv[:1] == ["nvidia-smi"]]) == 1
    docker.names = []
    docker.calls.clear()
    mon.tick()
    assert [argv for argv in docker.calls if argv[:1] == ["nvidia-smi"]] == []


def test_log_silent_is_cpu_only_and_rearms_on_new_line() -> None:
    docker = FakeDocker()
    docker.names = ["da_cpu"]
    docker.inspect["da_cpu"] = inspect_line(requests=[], env=[])
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=only("log_silent", silent_min=45),
                       extra={"container_to_job": "strip prefix: da_"})
    docker.logs = lambda name, argv: line_at(BASE, "phase 1")
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 40 * 60.0
    mon.tick()
    assert emitted == [], "40 min < 45 min threshold"
    clock.now = BASE + 46 * 60.0
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "log_silent"
    assert emitted[0]["evidence"]["container"] == "da_cpu"
    assert emitted[0]["job"] == "cpu" and emitted[0]["job_name"] == "cpu"
    assert "\njob: cpu\n" in emitted[0]["digest"]
    clock.now = BASE + 60 * 60.0
    mon.tick()
    assert len(emitted) == 1, "one event per silent episode"
    docker.logs = lambda name, argv: line_at(BASE + 61 * 60.0, "phase 2")
    clock.now = BASE + 61 * 60.0
    mon.tick()
    assert len(emitted) == 1, "new line re-arms"
    docker.logs = lambda name, argv: line_at(BASE + 61 * 60.0, "phase 2")
    clock.now = BASE + 110 * 60.0
    mon.tick()
    assert len(emitted) == 2


def test_early_error_matches_new_lines_once_per_run() -> None:
    docker = FakeDocker()
    docker.names = ["da_err"]
    docker.inspect["da_err"] = inspect_line(requests=[{"DeviceIDs": ["0"]}],
                                            started="2026-09-01T00:00:00.000000000Z",
                                            cid="cid-a")
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=only("early_error"))
    docker.logs = lambda name, argv: line_at(BASE, "step ok")
    clock.now = BASE
    mon.tick()
    assert emitted == []
    docker.logs = lambda name, argv: line_at(BASE + 60.0, "Traceback (most recent call last):")
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    assert emitted[0]["rule"] == "early_error"
    assert "Traceback" in emitted[0]["evidence"]["pattern"]
    assert any("Traceback" in line for line in emitted[0]["evidence"]["matches"])
    # later matches in the same container count, but do not wake again
    docker.logs = lambda name, argv: line_at(BASE + 120.0, "Traceback again")
    clock.now = BASE + 120.0
    mon.tick()
    assert len(emitted) == 1, "one early_error per container lifetime"
    assert mon.state.early_armed["cid-a"]["count"] == 2
    # a new container (new Id, same name) re-arms
    docker.inspect["da_err"] = inspect_line(requests=[{"DeviceIDs": ["0"]}],
                                            started="2026-09-01T00:10:00.000000000Z",
                                            cid="cid-b")
    docker.logs = lambda name, argv: line_at(BASE + 700.0, "loss = nan")
    clock.now = BASE + 700.0
    mon.tick()
    early = [e for e in emitted if e["rule"] == "early_error"]
    assert len(early) == 2 and "nan" in early[1]["evidence"]["pattern"]
    exits = [e for e in emitted if e["rule"] == "container_exited"]
    assert len(exits) == 1 and exits[0]["evidence"]["container_id"] == "cid-a"


def test_container_exited_digest_reports_early_error_count() -> None:
    from wakey.digest import render_monitor_event

    docker = FakeDocker()
    docker.names = ["da_err"]
    docker.inspect["da_err"] = inspect_line(requests=[{"DeviceIDs": ["0"]}],
                                            started="2026-09-01T00:00:00.000000000Z",
                                            cid="cid-a")
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       rules={"early_error": {"enabled": True},
                              "container_exited": {"enabled": True}})
    docker.logs = lambda name, argv: line_at(BASE + 60.0, "Traceback (most recent call last):")
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1, "early_error fires once"
    docker.logs = lambda name, argv: line_at(BASE + 90.0, "Traceback in worker")
    clock.now = BASE + 90.0
    mon.tick()
    assert len(emitted) == 1, "later match only counts"
    docker.logs = lambda name, argv: line_at(BASE + 240.0, "RuntimeError: boom")
    docker.names = []
    docker.inspect["da_err"] = inspect_line(running=False, status="exited", exit_code=1,
                                            started="2026-09-01T00:00:00.000000000Z",
                                            finished=started_at(BASE + 200.0), cid="cid-a")
    clock.now = BASE + 240.0
    mon.tick()
    assert [e["rule"] for e in emitted] == ["early_error", "container_exited"]
    gone = emitted[-1]
    assert gone["evidence"]["early_error_matches"] == 2
    text = render_monitor_event(gone)
    assert "early_error matched 2 times" in text


def test_eta_exceeded_uses_started_at_and_factor() -> None:
    docker = FakeDocker()
    docker.names = ["da_eta"]
    docker.inspect["da_eta"] = inspect_line(requests=[{"DeviceIDs": ["0"]}],
                                            started=started_at(BASE - 60 * 60.0))
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       rules=only("eta_exceeded", expected_min=120, factor=1.5))
    docker.logs = lambda name, argv: line_at(BASE, "step")
    clock.now = BASE
    mon.tick()
    assert emitted == [], "60 min < 120*1.5 min"
    clock.now = BASE + 120 * 60.0
    mon.tick()
    assert emitted == [], "180 min is not *over* the limit yet"
    clock.now = BASE + 200 * 60.0
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "eta_exceeded"
    assert emitted[0]["evidence"]["limit_min"] == 180.0


def test_watcher_dead_reads_pid_file_and_heartbeat(tmp_path, monkeypatch) -> None:
    pid_file = tmp_path / "watcher.pid"
    pid_file.write_text(str(999_999), encoding="utf-8")
    clock = Clock()
    emitted: list = []
    rules = only("watcher_dead", pid_file=str(pid_file), max_age_min=10)
    mon = make_monitor(FakeDocker(), clock, emitted, rules=rules)
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: False)
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "watcher_dead"
    assert emitted[0]["evidence"]["pid"] == 999_999
    mon.tick()
    assert len(emitted) == 1, "one event while the watcher stays dead"
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: True)
    mon.tick()
    assert len(emitted) == 1
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: False)
    mon.tick()
    assert len(emitted) == 2, "re-armed after the watcher came back and died again"


def test_disk_low_fires_once_then_rearms_when_space_returns(tmp_path) -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       rules=only("disk_low", path=str(tmp_path), min_free_gb=10))
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "disk_low"
    mon.tick()
    assert len(emitted) == 1
    docker.df = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 100000000 1 99999999 1% /\n"
    mon.tick()
    assert len(emitted) == 1
    docker.df = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 1000000 999999 1 100% /\n"
    mon.tick()
    assert len(emitted) == 2, "re-armed after space returned"


def test_results_ready_globs_once_then_rearms(tmp_path) -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    pattern = str(tmp_path / "out" / "*.json")
    mon = make_monitor(docker, clock, emitted,
                       rules=only("results_ready", globs=[pattern]))
    mon.tick()
    assert emitted == []
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.json").write_text("{}", encoding="utf-8")
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "results_ready"
    assert emitted[0]["evidence"]["count"] == 1
    mon.tick()
    assert len(emitted) == 1


def test_oom_and_restarting_fire_once_from_inspect() -> None:
    docker = FakeDocker()
    docker.names = ["da_oom"]
    docker.inspect["da_oom"] = inspect_line(requests=[{"DeviceIDs": ["0"]}],
                                            oom=True, restarting=True)
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       rules={**only("oom_killed"), **only("restarting")})
    docker.logs = lambda name, argv: line_at(BASE, "step")
    mon.tick()
    assert {event["rule"] for event in emitted} == {"oom_killed", "restarting"}
    mon.tick()
    assert len(emitted) == 2, "one event each per episode"


def test_container_exited_reports_exit_code_and_log_tail() -> None:
    """A matching container that stops running yields one exit event with evidence."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line(requests=[{"DeviceIDs": ["0"]}], env=[])
    docker.logs = lambda name, argv: line_at(BASE, "step")
    clock.now = BASE
    mon.tick()
    assert emitted == []
    docker.names = []
    docker.inspect["da_run"] = inspect_line(running=False, status="exited", exit_code=0,
                                            finished=started_at(BASE + 60.0))
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    event = emitted[0]
    assert event["rule"] == "container_exited"
    assert event["evidence"]["container"] == "da_run"
    assert event["evidence"]["exit_code"] == 0
    assert event["evidence"]["status"] == "exited"
    assert event["log_tail"] == ["tail line"]
    assert "container_exited" in event["digest"]
    mon.tick()
    assert len(emitted) == 1, "one event per exit"


def test_exit_duration_uses_docker_timestamps_not_the_poll_tick() -> None:
    """A one-second job seen by a slow poll lasted one second, not eleven."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    run_start = BASE + 10.0
    docker.names = ["da_fast"]
    docker.inspect["da_fast"] = inspect_line(started=started_at(run_start))
    clock.now = run_start
    mon.tick()
    docker.names = []
    docker.inspect["da_fast"] = inspect_line(
        running=False, status="exited", exit_code=0, started=started_at(run_start),
        finished=started_at(run_start + 1.0))
    clock.now = run_start + 11.33
    emitted.clear()
    mon.tick()
    assert emitted[0]["evidence"]["duration_s"] == pytest.approx(1.0)


def test_removed_exit_duration_uses_the_die_event_time_not_the_tick() -> None:
    """--rm loses StartedAt/FinishedAt; the remembered start and die time remain."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    run_start = BASE + 10.0
    died = run_start + 1.25
    mon = make_monitor(
        docker, clock, emitted,
        die=lambda name: {"exit": 0, "at": died} if name == "da_run" else None)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line(started=started_at(run_start))
    clock.now = run_start
    mon.tick()
    docker.names = []
    docker.gone.add("da_run")
    clock.now = run_start + 11.33
    emitted.clear()
    mon.tick()
    assert emitted[0]["evidence"]["duration_s"] == pytest.approx(1.25)
    assert emitted[0]["source"].startswith("docker events die")


def test_status_table_duration_reaches_the_exit_event_and_pace_note() -> None:
    """The TSV's authoritative duration survives reconciliation into the wake."""
    docker = FakeDocker()
    emitted: list = []
    mon = make_monitor(
        docker, Clock(), emitted,
        extra={"families": {"default": {"expect_min": 30.0}},
               "default_family": "default", "family_match": []})
    event = mon.emit_status_exit(
        1_790_000_060.0, "da_fast", "fast",
        status={"exit_code": 0, "state": "done", "duration_s": "60"},
        source="status_file")
    assert event is not None
    assert event["evidence"]["duration_s"] == pytest.approx(60.0)
    assert "[wakey] finished in 1 min, expected ~30 min" in event["digest"]


def _crash_monitor(docker, clock, job_id: str, emit) -> monitor.Monitor:
    """A Monitor with a chosen writer, without touching a live wakey home."""
    config = {"name_regex": "^da_", "exclude": [], "empty_min": 10.0,
              "stall_min": 30.0, "poll": 60.0, "target": "da_orchestrator",
              "project": "dense"}
    return monitor.Monitor(config, job_id, runner=monitor.Runner(docker),
                           emit=emit, clock=clock.call, sleep=lambda _s: None)


def _journal_lines() -> list[dict]:
    path = state.stream_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _exit_claim_entry(mon: monitor.Monitor, key: str) -> dict:
    raw = json.loads(mon.episodes.path.read_text(encoding="utf-8"))
    return raw["container_exits"][key]


def test_pending_exit_crash_after_claim_is_replayed_once_at_start() -> None:
    """Saved pending payload, no journal line: the next start appends it."""
    docker, clock = FakeDocker(), Clock()
    job_id = "m-claim-before-append"
    cid = "1" * 64
    calls: list = []

    def crash_before_append(event):
        calls.append(event)
        raise RuntimeError("simulated power loss after the claim was saved")

    first = _crash_monitor(docker, clock, job_id, crash_before_append)
    with pytest.raises(RuntimeError, match="power loss"):
        first.emit_container_exit(
            BASE + 60.0, "da_before", "before",
            info={"id": cid, "running": False, "status": "exited", "exit_code": 0,
                  "started_at": started_at(BASE), "finished_at": started_at(BASE + 5.0)})
    assert len(calls) == 1 and _journal_lines() == []
    saved = _exit_claim_entry(first, cid)
    token = saved["claim_id"]
    assert saved["status"] == "pending" and saved["pending_event"]["exit_claim"] == token
    assert saved["pending_event"]["evidence"]["container"] == "da_before"
    assert "seq" not in saved

    # Restart: the pending claim has no matching journal line, so it is emitted
    # from its saved payload, durably appended, then marked done.
    resent: list = []

    def durable_emit(event):
        stored = events.append_stream(job_id, "monitor", **event)
        event.setdefault("seq", stored["seq"])
        event.setdefault("id", stored["id"])
        resent.append(event)

    second = _crash_monitor(docker, clock, job_id, durable_emit)
    assert len(resent) == 1
    assert resent[0]["exit_claim"] == token
    lines = _journal_lines()
    assert len(lines) == 1 and lines[0]["exit_claim"] == token
    done = _exit_claim_entry(second, cid)
    assert done["status"] == "done" and done["seq"] == lines[0]["seq"]
    assert "pending_event" not in done

    # A subsequent start has nothing pending and must not append it again.
    restarted: list = []
    third = _crash_monitor(docker, clock, job_id, restarted.append)
    assert restarted == [] and len(_journal_lines()) == 1
    assert _exit_claim_entry(third, cid)["status"] == "done"


def test_pending_exit_crash_after_emit_is_marked_done_without_repeat() -> None:
    """Durable line with the claim marker: recovery must only mark it done."""
    docker, clock = FakeDocker(), Clock()
    job_id = "m-claim-after-append"
    cid = "2" * 64
    calls: list = []

    def append_then_crash(event):
        calls.append(event)
        stored = events.append_stream(job_id, "monitor", **event)
        event.setdefault("seq", stored["seq"])
        event.setdefault("id", stored["id"])
        raise RuntimeError("simulated power loss after the journal append")

    first = _crash_monitor(docker, clock, job_id, append_then_crash)
    with pytest.raises(RuntimeError, match="power loss"):
        first.emit_container_exit(
            BASE + 70.0, "da_after", "after",
            info={"id": cid, "running": False, "status": "exited", "exit_code": 2,
                  "started_at": started_at(BASE), "finished_at": started_at(BASE + 3.0)})
    lines = _journal_lines()
    assert len(calls) == 1 and len(lines) == 1
    token = lines[0]["exit_claim"]
    saved = _exit_claim_entry(first, cid)
    assert saved["status"] == "pending" and saved["claim_id"] == token
    assert "seq" not in saved and saved["pending_event"]["exit_claim"] == token

    # Restart sees the matching line and must not call the writer again.
    resent: list = []
    second = _crash_monitor(docker, clock, job_id, resent.append)
    assert resent == [] and len(_journal_lines()) == 1
    done = _exit_claim_entry(second, cid)
    assert done["status"] == "done" and done["seq"] == lines[0]["seq"]
    assert "pending_event" not in done


def test_finished_duration_precedence_is_docker_then_die_then_tick() -> None:
    assert monitor.finished_duration(
        started_at=100.0, finished_at=101.2, die_at=104.0, tick=111.33) == 1.2
    assert monitor.finished_duration(
        started_at=100.0, finished_at="0001-01-01T00:00:00Z",
        die_at=104.0, tick=111.33) == 4.0
    assert monitor.finished_duration(started_at=100.0, tick=111.333) == 11.333
    assert monitor.finished_duration(finished_at=101.2, die_at=104.0, tick=111.33) is None


def test_a_clean_exit_is_labelled_completed_not_classified() -> None:
    """Exit 0 never gets a failure label, even if the log still holds a traceback.

    On 2026-12-12 eight successful containers woke the user with
    ``label: unknown_failure`` in the event while the digest read
    ``exit=0 (completed)``; the label is what playbooks and the plugin read.
    """
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    mon.tick()
    docker.names = []
    docker.inspect["da_run"] = inspect_line(running=False, status="exited", exit_code=0,
                                            finished=started_at(BASE + 60.0))
    docker.logs = lambda name, argv: line_at(BASE, "Traceback (most recent call last):")
    clock.now = BASE + 60.0
    mon.tick()
    event = emitted[0]
    assert event["label"] == "completed"
    assert "exit=0 (completed)" in event["digest"]
    assert "unknown_failure" not in event["digest"]


def test_queue_empty_headline_shows_the_prefix_as_a_glob() -> None:
    """The wake reads ``da_*``, not the derived regex."""
    event = {"rule": "queue_empty", "label": "queue_empty",
             "name_regex": "^(?:da_[A-Za-z0-9_.-]+)$", "idle_min": 11.0}
    headline = digest.render_monitor_event(event).splitlines()[0]
    assert headline == "[wakey] queue_empty: no da_* container for 11 min"


def test_container_exited_reports_nonzero_exit_code() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.inspect["da_run"] = inspect_line(running=False, status="exited", exit_code=137,
                                            finished=started_at(BASE + 60.0))
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    assert emitted[0]["evidence"]["exit_code"] == 137
    assert emitted[0]["label"] == "killed"
    assert "[killed]:" in emitted[0]["digest"].splitlines()[0]


def test_container_exited_uses_docker_oomkilled_flag() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.inspect["da_run"] = inspect_line(
        running=False, status="exited", exit_code=137, oom=True,
        finished=started_at(BASE + 60.0))
    clock.now = BASE + 60.0
    mon.tick()
    exited = [event for event in emitted if event.get("rule") == "container_exited"]
    assert len(exited) == 1
    assert exited[0]["label"] == "oom_killed"
    assert exited[0]["evidence"]["oom_killed"] is True
    assert "[oom_killed]:" in exited[0]["digest"].splitlines()[0]


def test_container_exited_classifies_the_failure_from_the_scan() -> None:
    """The label on the event is digest.classify_failure(scan): a playbook is keyed
    by ``shape_mismatch``, not by the ``container_exited`` rule."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_dim"]
    docker.inspect["da_dim"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.inspect["da_dim"] = inspect_line(running=False, status="exited", exit_code=1,
                                            finished=started_at(BASE + 60.0))
    docker.tail = ("config: dim=768 hidden=1024\n"
                   "AssertionError: size mismatch: expected 1024, got 768\n")
    clock.now = BASE + 60.0
    mon.tick()
    event = emitted[0]
    assert event["label"] == "shape_mismatch"
    assert event["job_name"] == "da_dim"
    assert event["digest"].splitlines()[0].startswith(
        "[wakey] container_exited da_dim exit=1 [shape_mismatch]: ")


def test_container_exited_reports_removed_container() -> None:
    """--rm: the container is gone before inspect, so the exit code is unknown."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.gone.add("da_run")
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    evidence = emitted[0]["evidence"]
    assert evidence["container"] == "da_run"
    assert evidence["exit_code"] is None
    assert evidence["status"] == "removed"
    assert "exit code unknown (container removed)" in evidence["note"]
    assert emitted[0]["log_tail"] == []


def test_a_vanished_container_is_completed_when_docker_events_records_exit_zero() -> None:
    """es750c_s0/s2 (2026-12-14): --rm hid the container, the die event had exit 0."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       die=lambda name: {"exit": 0} if name == "da_run" else None)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.gone.add("da_run")
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    event = emitted[0]
    assert event["label"] == "completed", event["label"]
    assert event["evidence"]["exit_code"] == 0
    assert event["evidence"]["status"] == "exited"
    assert event["source"].startswith("docker events die")
    assert "exit=0 (completed)" in event["digest"]


def test_a_vanished_container_without_any_source_is_labelled_unknown_not_failure() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.gone.add("da_run")
    clock.now = BASE + 60.0
    mon.tick()
    event = emitted[0]
    assert event["label"] == "unknown", event["label"]
    assert "unknown_failure" not in event["digest"]


def test_container_exited_carries_a_wide_scan_and_a_short_tail() -> None:
    """The digest gets 500 lines to find the cause; the tail stays 20."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line()
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.inspect["da_run"] = inspect_line(running=False, status="exited", exit_code=1,
                                            finished=started_at(BASE + 60.0))
    docker.tail = "\n".join("step %d" % index for index in range(300)) + "\n"
    clock.now = BASE + 60.0
    mon.tick()
    event = emitted[0]
    assert len(event["log_scan"]) == 300
    assert event["log_tail"] == ["step %d" % index for index in range(280, 300)]


def test_job_name_for_strips_a_prefix() -> None:
    assert monitor.job_name_for("da_grid_1e4_005", "strip prefix da_") == "grid_1e4_005"
    assert monitor.job_name_for("da_grid", "strip_prefix:da_") == "grid"
    assert monitor.job_name_for("other_x", "strip prefix da_") == "other_x"
    assert monitor.job_name_for("da_x", "") == "da_x"


def test_status_row_reads_the_last_match() -> None:
    text = ("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
            "2026-12-10T18:46:09Z\tgrid_1e4_002\t3\t1\t34483\tfailed\n"
            "2026-12-10T18:48:10Z\td_qf_s0\t1\t0\t363\tdone\n"
            "2026-12-11T00:38:19Z\tgrid_1e4_005\t0\t137\t29385\tfailed\n")
    rows = monitor.parse_status_rows(text)
    assert monitor.status_row(rows, "grid_1e4_005") == {
        "job": "grid_1e4_005", "exit_code": 137, "state": "failed",
        "time_utc": "2026-12-11T00:38:19Z"}
    assert monitor.status_row(rows, "d_qf_s0")["exit_code"] == 0
    assert monitor.status_row(rows, "nope") is None


def test_container_exited_removed_uses_status_file_and_job_log(tmp_path) -> None:
    """--rm from dogfood night 1: exit/state from queue_status.tsv, lines from the
    job log, and the digest names both sources."""
    status = tmp_path / "queue_status.tsv"
    status.write_text("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
                      "2026-12-11T00:38:19Z\tgrid_1e4_005\t0\t137\t29385\tfailed\n",
                      encoding="utf-8")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "grid_1e4_005.log").write_text(
        "\n".join(["step 1", "step 2", "RuntimeError: boom"]) + "\n", encoding="utf-8")
    docker = FakeDocker()
    docker.names = ["da_grid_1e4_005"]
    docker.inspect["da_grid_1e4_005"] = inspect_line()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       extra={"status_file": str(status),
                              "job_log_glob": str(jobs / "{job}.log"),
                              "container_to_job": "strip prefix da_"})
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.gone.add("da_grid_1e4_005")
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    event = emitted[0]
    assert event["evidence"]["exit_code"] == 137
    assert event["evidence"]["status"] == "failed"
    assert event["job"] == "grid_1e4_005"
    # {job} for a playbook is the project job, never the monitor id, and {log} is
    # the resolved job_log_glob path
    assert event["job_name"] == "grid_1e4_005"
    assert event["log"] == str(jobs / "grid_1e4_005.log")
    assert "status_file" in event["source"] and "job log" in event["source"]
    assert event["log_scan"] == ["step 1", "step 2", "RuntimeError: boom"]
    assert event["label"] == "exception", "the event carries the failure classifier"
    assert "exit=137" in event["digest"].splitlines()[0]
    assert "RuntimeError: boom" in event["digest"].splitlines()[0]
    assert "job: grid_1e4_005" in event["digest"]
    assert "log: " + str(jobs / "grid_1e4_005.log") in event["digest"]
    assert "failure: exception" in event["digest"]
    assert "source: status_file" in event["digest"]


def test_container_exited_unknown_exit_code_takes_the_status_row(tmp_path) -> None:
    """A container that still exists but reports no exit code (crashed/restarted):
    the status file supplies the exit code, the job log the lines."""
    status = tmp_path / "queue_status.tsv"
    status.write_text("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
                      "2026-12-11T00:38:19Z\tgrid_1e4_005\t0\t2\t10\tfailed\n",
                      encoding="utf-8")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "grid_1e4_005.log").write_text("RuntimeError: boom\n", encoding="utf-8")
    docker = FakeDocker()
    docker.names = ["da_grid_1e4_005"]
    docker.inspect["da_grid_1e4_005"] = inspect_line()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted,
                       extra={"status_file": str(status),
                              "job_log_glob": str(jobs / "{job}.log"),
                              "container_to_job": "strip prefix da_"})
    clock.now = BASE
    mon.tick()
    docker.names = []
    docker.inspect["da_grid_1e4_005"] = inspect_line(running=False, status="exited",
                                                     exit_code=None)
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1
    assert emitted[0]["evidence"]["exit_code"] == 2
    assert emitted[0]["evidence"]["status"] == "failed"


def test_job_scoped_stop_file_ends_the_monitor() -> None:
    """A monitor can be stopped alone with a STOP file in its own job dir."""
    docker = FakeDocker()
    clock = Clock()
    mon = make_monitor(docker, clock, [])
    mon._start_meta()
    (mon.directory / "STOP").write_text("1", encoding="utf-8")
    with pytest.raises(monitor.MonitorStopped):
        mon.tick()
    assert mon.run() == 0
    assert json.loads((mon.directory / "meta.json").read_text(encoding="utf-8"))["status"] == "stopped"


def test_per_rule_hourly_cap() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    config = {"name_regex": "^da_", "exclude": [], "poll": 60.0,
              "target": "da", "project": "dense", "cap_per_rule_per_hour": 1,
              "rules": only("queue_empty", empty_min=10)}
    mon = monitor.Monitor(config, "m-cap", runner=monitor.Runner(docker),
                          emit=emitted.append, clock=clock.call, sleep=lambda _s: None)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert len(emitted) == 1
    # re-arm, then episode 2 within the hour: suppressed by the cap
    docker.names = ["da_x"]
    docker.inspect["da_x"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    docker.logs = lambda name, argv: line_at(clock.now, "step")
    clock.now = BASE + 700.0
    mon.tick()
    docker.names = []
    clock.now = BASE + 800.0
    mon.tick()
    clock.now = BASE + 1400.0
    mon.tick()
    assert len(emitted) == 1, "cap_per_rule_per_hour blocks the second event"


def test_disabled_rule_never_fires() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    rules = {"queue_empty": {"enabled": False, "empty_min": 10},
             "stall": {"enabled": False}}
    mon = make_monitor(docker, clock, emitted, rules=rules)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert emitted == []


def test_run_refuses_a_second_monitor_for_the_same_project(monkeypatch, capsys) -> None:
    existing = {"id": "m-old", "status": "running", "target": "da",
                "params": {"name_regex": "^da_"}}
    monkeypatch.setattr(monitor, "find_running_monitor", lambda target, regex: existing)
    code = monitor.run("m-new", name_regex="^da_", target="da")
    assert code == 3
    err = capsys.readouterr().err
    assert "already runs as m-old" in err
    assert "one monitor per project" in err


def _write_at(path, epoch: float, text: str = "1") -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (epoch, epoch))


def _drained_rules(tmp_path, *, drained: bool = True, marker_age_s: float = 5.0,
                   heartbeat_age_s: float = 5.0, queue_tail: str = "QUEUE_EMPTY",
                   now: float = BASE) -> dict:
    pid_file = tmp_path / "watcher.pid"
    pid_file.write_text("489331", encoding="utf-8")
    heartbeat = tmp_path / "watcher_heartbeat"
    _write_at(heartbeat, now - heartbeat_age_s)
    drained_file = tmp_path / "watcher.drained"
    if drained:
        _write_at(drained_file, now - marker_age_s)
    queue_log = tmp_path / "queue.log"
    lines = ["2026-12-10T04:40:00Z starting job 12",
             "2026-12-10T04:44:00Z job 12 done",
             "2026-12-10T04:49:51Z queue complete", queue_tail]
    queue_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"queue_empty": {"enabled": True, "empty_min": 10},
            "watcher_dead": {"enabled": True, "pid_file": str(pid_file),
                             "heartbeat_file": str(heartbeat),
                             "drained_file": str(drained_file),
                             "queue_log_file": str(queue_log),
                             "max_age_min": 30.0}}


def test_watcher_dead_drained_exit_does_not_fire(tmp_path, monkeypatch) -> None:
    """Lab state D-232: dead watcher + consistent drained marker -> no watcher_dead."""
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted, rules=_drained_rules(tmp_path))
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    clock.now = BASE
    mon.tick()
    assert emitted == [], "a drained exit is not watcher_dead"
    clock.now = BASE + 60.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"]
    clock.now = BASE + 120.0
    mon.tick()
    assert len(emitted) == 1, "queue_empty fires once per drained transition"


def test_watcher_dead_without_drained_marker(tmp_path, monkeypatch) -> None:
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted,
                       rules=_drained_rules(tmp_path, drained=False,
                                            heartbeat_age_s=2400.0,
                                            queue_tail="starting job 13"))
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    clock.now = BASE
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "watcher_dead"
    evidence = emitted[0]["evidence"]
    assert evidence["drained_marker"]["present"] is False
    assert evidence["queue_log_tail"][-1] == "starting job 13"
    assert evidence["heartbeat_age_min"] is not None


def test_watcher_dead_inconsistent_marker_shows_marker_and_log(tmp_path, monkeypatch) -> None:
    """Marker present but old and the queue log does not say QUEUE_EMPTY: real death."""
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted,
                       rules=_drained_rules(tmp_path, marker_age_s=7200.0,
                                            heartbeat_age_s=2400.0,
                                            queue_tail="starting job 13"))
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    clock.now = BASE
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["rule"] == "watcher_dead"
    marker = emitted[0]["evidence"]["drained_marker"]
    assert marker["present"] is True
    assert marker["consistent"] is False
    assert marker["mtime"]
    assert emitted[0]["evidence"]["queue_log_tail"][-1] == "starting job 13"


def test_drained_by_queue_log_alone(tmp_path, monkeypatch) -> None:
    """No marker file but the queue log ends with QUEUE_EMPTY: a drained exit."""
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted,
                       rules=_drained_rules(tmp_path, drained=False))
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    clock.now = BASE
    mon.tick()
    assert emitted == [], "QUEUE_EMPTY in the queue log feeds queue_empty instead"


def test_watcher_pid_gone_with_a_fresh_heartbeat_is_a_restart(
        tmp_path, monkeypatch, capsys) -> None:
    """A kill-first restart leaves the old pid in the file while the new watcher
    already beats: that is a restart, not a death (seq 36/42 on the lab)."""
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted,
                       rules=_drained_rules(tmp_path, drained=False,
                                            heartbeat_age_s=5.0,
                                            queue_tail="free: [0, 1, 2, 3]"))
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    clock.now = BASE
    assert mon.tick() == []
    assert emitted == [], "pid gone but the heartbeat is 5 min fresh: no wake"
    err = capsys.readouterr().err
    assert "watcher main restarted" in err and "fresh" in err
    clock.now = BASE + 60.0
    assert mon.tick() == []
    assert capsys.readouterr().err == "", "the restart is logged once per episode"
    # Same stale pid, but now the heartbeat has gone quiet: that is a death.
    os.utime(tmp_path / "watcher_heartbeat", (BASE - 2400.0, BASE - 2400.0))
    clock.now = BASE + 120.0
    events = mon.tick()
    assert [event["rule"] for event in events] == ["watcher_dead"]
    assert events[0]["evidence"]["heartbeat_age_min"] == pytest.approx(42.0, abs=0.2)


def test_sigterm_handler_raises_monitor_stopped() -> None:
    with pytest.raises(monitor.MonitorStopped):
        monitor._handle_sigterm(15, None)


def test_finalize_marks_stale_monitor_stopped(monkeypatch) -> None:
    directory = state.job_dir("m-stale-0001")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "m-stale-0001", "kind": "monitor",
                                "status": "running", "pid": 12345, "pid_start": 1.0})
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: False)
    meta = monitor.finalize("m-stale-0001", reason="test")
    assert meta["status"] == "stopped"
    assert meta["ended_at"]
    assert state.load_meta(directory)["status"] == "stopped"


def test_finalize_refuses_a_live_monitor(monkeypatch) -> None:
    directory = state.job_dir("m-live-0001")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "m-live-0001", "kind": "monitor",
                                "status": "running", "pid": 4321, "pid_start": 1.0})
    monkeypatch.setattr(monitor, "pid_alive", lambda *_a: True)
    with pytest.raises(monitor.MonitorError):
        monitor.finalize("m-live-0001")

def test_cap_is_per_rule_and_per_container() -> None:
    """One noisy container must not silence the same rule for other containers,
    and different rules for one container must not share a bucket."""
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted)
    mon.config["cap_per_rule_per_hour"] = 3
    for index in range(3):
        assert mon._emit_rule("early_error", 1000.0 + index,
                              evidence={"container": "da_a"}) is not None
    assert mon._emit_rule("early_error", 1010.0, evidence={"container": "da_a"}) is None
    assert mon._emit_rule("early_error", 1010.0, evidence={"container": "da_b"}) is not None
    assert mon._emit_rule("container_exited", 1010.0,
                          evidence={"container": "da_a", "exit_code": 1}) is not None
    assert mon._emit_rule("queue_empty", 1010.0, evidence={"empty_min": 10}) is not None
    assert "early_error|da_a" in mon.state.rule_wakes
    assert "early_error|da_b" in mon.state.rule_wakes
    assert "container_exited|da_a" in mon.state.rule_wakes
    assert len(emitted) == 6


# -- episode state survives an engine restart --------------------------------


def test_restart_during_an_empty_queue_that_fired_stays_quiet() -> None:
    """A new engine must not re-announce an emptiness the old one reported."""
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    first = make_monitor(docker, clock, emitted)
    clock.now = BASE
    first.tick()
    clock.now = BASE + 600.0
    first.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"]
    assert state.episodes_path("dense").is_file()

    clock.now = BASE + 660.0
    second = make_monitor(docker, clock, emitted, job_id="m-restart-0002")
    second.tick()
    clock.now = BASE + 720.0
    second.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"], \
        "the restart repeated a queue_empty the previous engine already sent"


def test_restart_after_the_queue_refilled_fires_once_for_the_new_episode() -> None:
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert len(emitted) == 1
    # A container appears: that ends the emptiness episode.
    docker.names = ["da_new"]
    docker.inspect["da_new"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    docker.logs = lambda name, argv: line_at(clock.now, "step")
    clock.now = BASE + 700.0
    mon.tick()
    # Empty again: a new episode starts now, so it fires only 10 min later.
    docker.names = []
    clock.now = BASE + 800.0
    mon.tick()
    clock.now = BASE + 1400.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty", "queue_empty"]
    # A restart right after the second event must not add a third.
    restart = make_monitor(docker, clock, emitted, job_id="m-restart-0003")
    clock.now = BASE + 1460.0
    restart.tick()
    clock.now = BASE + 1520.0
    restart.tick()
    assert len(emitted) == 2


def test_the_first_start_after_the_upgrade_adopts_the_previous_engine_episode() -> None:
    """Old engines had no episode file; their own job dir is the migration source."""
    previous = state.job_dir("d-old-0001")
    previous.mkdir(parents=True, exist_ok=True)
    state.save_meta(previous, {"id": "d-old-0001", "kind": "daemon", "status": "running",
                               "project": "dense", "heartbeat_at": BASE - 30.0})
    (previous / "monitor.json").write_text(json.dumps({
        "empty_since": BASE - 900.0, "armed_empty": False, "containers": [],
    }), encoding="utf-8")
    docker = FakeDocker()
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, job_id="d-new-0001")
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 60.0
    mon.tick()
    assert emitted == [], "the migrated episode must not be announced again"
    assert mon.episodes.get("queue_empty")["reason"] == "migrated"


def test_migration_continues_an_unfired_timer_from_the_previous_engine() -> None:
    """The previous engine had not reached the threshold yet: keep its start time."""
    previous = state.job_dir("d-old-0002")
    previous.mkdir(parents=True, exist_ok=True)
    state.save_meta(previous, {"id": "d-old-0002", "kind": "daemon", "status": "running",
                               "project": "dense", "heartbeat_at": BASE - 30.0})
    (previous / "monitor.json").write_text(json.dumps({
        "empty_since": BASE - 300.0, "armed_empty": True, "containers": [],
    }), encoding="utf-8")
    clock = Clock()
    emitted: list = []
    mon = make_monitor(FakeDocker(), clock, emitted, job_id="d-new-0002")
    clock.now = BASE
    mon.tick()
    assert emitted == [], "5 min idle is below the 10 min threshold"
    clock.now = BASE + 320.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["queue_empty"], \
        "the timer must continue from the previous engine's start time"


def test_restart_does_not_repeat_a_reported_stall() -> None:
    docker = FakeDocker()
    docker.names = ["da_run"]
    docker.inspect["da_run"] = inspect_line(requests=[{"DeviceIDs": ["1"]}])
    docker.logs = lambda name, argv: line_at(BASE, "step 1")
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=only("stall"))
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 31 * 60.0
    mon.tick()
    assert [event["rule"] for event in emitted] == ["stall"]

    clock.now = BASE + 90 * 60.0
    second = make_monitor(docker, clock, emitted, job_id="m-restart-0004",
                          rules=only("stall"))
    second.tick()
    assert len(emitted) == 1, "the same silence was reported twice"
    # A new log line ends the episode and re-arms the rule.
    docker.logs = lambda name, argv: line_at(BASE + 91 * 60.0, "step 2")
    clock.now = BASE + 91 * 60.0
    second.tick()
    clock.now = BASE + 125 * 60.0
    second.tick()
    assert len(emitted) == 2 and emitted[1]["rule"] == "stall"


def test_restart_does_not_repeat_an_early_error_for_the_same_container() -> None:
    docker = FakeDocker()
    docker.names = ["da_err"]
    docker.inspect["da_err"] = inspect_line(requests=[{"DeviceIDs": ["0"]}], cid="cid-a")
    docker.logs = lambda name, argv: line_at(BASE + 60.0, "Traceback (most recent call last):")
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted, rules=only("early_error"))
    clock.now = BASE + 60.0
    mon.tick()
    assert len(emitted) == 1

    clock.now = BASE + 120.0
    second = make_monitor(docker, clock, emitted, job_id="m-restart-0005",
                          rules=only("early_error"))
    second.tick()
    assert len(emitted) == 1, "one early_error per container lifetime"
    assert second.episodes.get("early_error", "cid-a")["count"] == 2
    # A new container id is a new lifetime and fires again.
    docker.inspect["da_err"] = inspect_line(requests=[{"DeviceIDs": ["0"]}], cid="cid-b")
    docker.logs = lambda name, argv: line_at(BASE + 180.0, "Traceback (most recent call last):")
    clock.now = BASE + 180.0
    second.tick()
    early = [e for e in emitted if e["rule"] == "early_error"]
    exits = [e for e in emitted if e["rule"] == "container_exited"]
    assert len(early) == 2 and len(exits) == 1
    assert exits[0]["evidence"]["container_id"] == "cid-a"


def test_restart_does_not_repeat_a_dead_watcher(tmp_path, monkeypatch) -> None:
    pid_file = tmp_path / "watcher.pid"
    pid_file.write_text("999999", encoding="utf-8")
    clock = Clock()
    emitted: list = []
    rules = only("watcher_dead", pid_file=str(pid_file), max_age_min=10)
    mon = make_monitor(FakeDocker(), clock, emitted, rules=rules)
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: False)
    mon.tick()
    assert [event["rule"] for event in emitted] == ["watcher_dead"]

    clock.now = BASE + 60.0
    second = make_monitor(FakeDocker(), clock, emitted, job_id="m-restart-0006",
                          rules=rules)
    second.tick()
    assert len(emitted) == 1, "the same dead watcher was reported twice"
    # The watcher coming back ends the episode; a new death is a new episode.
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: True)
    second.tick()
    monkeypatch.setattr(monitor, "pid_alive", lambda *_args: False)
    clock.now = BASE + 120.0
    second.tick()
    assert len(emitted) == 2


# -- v8: one watcher_dead episode per watcher -------------------------------

def test_two_watchers_report_only_the_dead_one(tmp_path, monkeypatch) -> None:
    """main beats, es750c is gone with no drain evidence: one wake, named."""
    alive_pid = tmp_path / "watcher.pid"
    alive_pid.write_text("4242", encoding="utf-8")
    alive_beat = tmp_path / "watcher_heartbeat"
    _write_at(alive_beat, BASE - 30)
    dead_pid = tmp_path / "es750c.pid"
    dead_pid.write_text("999999", encoding="utf-8")
    dead_beat = tmp_path / "es750c_heartbeat"
    _write_at(dead_beat, BASE - 3600)
    queue_log = tmp_path / "es750c.log"
    queue_log.write_text("2026-12-14T06:00:00Z starting job es750c_s0\n",
                         encoding="utf-8")
    rules = {"watcher_dead": {"enabled": True, "max_age_min": 30},
             "watchers": [
                 {"name": "main", "watcher_pid_file": str(alive_pid),
                  "heartbeat_file": str(alive_beat), "process_pattern": ""},
                 {"name": "es750c", "watcher_pid_file": str(dead_pid),
                  "heartbeat_file": str(dead_beat),
                  "queue_log_file": str(queue_log), "process_pattern": ""},
             ]}
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=rules)
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    assert dead[0]["evidence"]["watcher"] == "es750c"
    assert dead[0]["evidence"]["pid"] == 999999


def test_a_restart_log_line_is_written_once_per_watcher(tmp_path, monkeypatch,
                                                        capsys) -> None:
    """main is pid-gone but its heartbeat is fresh: one line, not one per tick."""
    main_pid = tmp_path / "watcher.pid"
    main_pid.write_text("777", encoding="utf-8")
    main_beat = tmp_path / "watcher_heartbeat"
    _write_at(main_beat, BASE - 30)
    es_pid = tmp_path / "es750c.pid"
    es_pid.write_text("4242", encoding="utf-8")
    es_beat = tmp_path / "es750c_heartbeat"
    _write_at(es_beat, BASE - 30)
    rules = {"watcher_dead": {"enabled": True, "max_age_min": 30},
             "watchers": [
                 {"name": "main", "watcher_pid_file": str(main_pid),
                  "heartbeat_file": str(main_beat), "process_pattern": ""},
                 {"name": "es750c", "watcher_pid_file": str(es_pid),
                  "heartbeat_file": str(es_beat), "process_pattern": ""},
             ]}
    mon = make_monitor(FakeDocker(), Clock(), [], rules=rules)
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    mon.tick()
    err = capsys.readouterr().err
    assert err.count("watcher main restarted") == 1, err


def _watcher_dir(root, name: str, pid: str, *, heartbeat_age_s: float = 30.0,
                 drained: bool = False, plan: str = "") -> "object":
    """One runlogs dir as a watcher: pid file, fresh heartbeat, optional drain."""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "watcher.pid").write_text(pid, encoding="utf-8")
    _write_at(directory / "watcher_heartbeat", BASE - heartbeat_age_s)
    if drained:
        (directory / "watcher.drained").write_text("drained\n", encoding="utf-8")
        _write_at(directory / "watcher.drained", BASE - heartbeat_age_s)
    if plan:
        (directory / "watcher.plan").write_text(plan, encoding="utf-8")
    return directory


def _discovery_rules(root, *, max_age_min: float = 1440.0) -> dict:
    return {"watcher_dead": {"enabled": True, "max_age_min": 30},
            "watcher_glob": str(root / "runlogs*" / "watcher.pid"),
            "watcher_max_age_min": max_age_min}


def test_watcher_discovery_reports_a_dead_watcher_and_ignores_stale_dirs(
        tmp_path, monkeypatch) -> None:
    """A new runlogs dir is covered without a config edit; old test dirs are not."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs", "777", plan="j1\n")
    _watcher_dir(root, "runlogs_new", "888", plan="j2\n")
    stale = _watcher_dir(root, "runlogs_old", "999", heartbeat_age_s=86400 * 7)
    _watcher_dir(root, "runlogs_drained", "555", drained=True)
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 777)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert [event["evidence"]["watcher"] for event in dead] == ["runlogs_new"], emitted
    assert dead[0]["evidence"]["pid"] == 888
    assert str(stale) not in json.dumps(emitted)


def test_watcher_discovery_picks_up_a_dir_that_appears_between_ticks(
        tmp_path, monkeypatch) -> None:
    """DenseAnalysis starts another watcher: the next tick covers it."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs", "777")
    emitted: list = []
    clock = Clock()
    mon = make_monitor(FakeDocker(), clock, emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 777)
    mon.tick()
    assert not [event for event in emitted if event["rule"] == "watcher_dead"]
    _watcher_dir(root, "runlogs_wa3", "1234")
    clock.now += 60
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    assert dead[0]["evidence"]["watcher"] == "runlogs_wa3"


def test_watcher_discovery_drained_dir_is_queue_empty_not_dead(
        tmp_path, monkeypatch) -> None:
    """A discovered watcher that drained the queue is a normal exit."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs", "777")
    discovered = _watcher_dir(root, "runlogs_drained", "555", drained=True)
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 777)
    mon.tick()
    assert not [event for event in emitted if event["rule"] == "watcher_dead"], emitted
    assert mon.state.watcher_alive["runlogs_drained"] is True
    assert mon.state.drained_by.get("runlogs_drained") is True


def test_an_explicit_watcher_entry_wins_over_discovery(tmp_path, monkeypatch) -> None:
    """The migration entry keeps its name and paths; the same dir is not added twice."""
    root = tmp_path / "data"
    root.mkdir()
    directory = _watcher_dir(root, "runlogs", "888")
    rules = {"watcher_dead": {"enabled": True, "max_age_min": 30,
                              "pid_file": str(directory / "watcher.pid"),
                              "heartbeat_file": str(directory / "watcher_heartbeat")},
             "watchers": [{"name": "main",
                           "watcher_pid_file": str(directory / "watcher.pid"),
                           "heartbeat_file": str(directory / "watcher_heartbeat")}],
             "watcher_glob": str(root / "runlogs*" / "watcher.pid")}
    mon = make_monitor(FakeDocker(), Clock(), [], rules=rules)
    configs = mon._watcher_configs(mon._rule("watcher_dead") or {})
    assert [cfg["name"] for cfg in configs] == ["main"], configs


def test_a_discovered_watcher_supplies_its_status_row_and_job_log(
        tmp_path, monkeypatch) -> None:
    """Exits of a watcher-owned job are read from that watcher's TSV and jobs dir."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs", "777")
    directory = _watcher_dir(root, "runlogs_wa2", "1234")
    (directory / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T08:14:08Z\twa_e5b_s1\t3\t1\t120\tfailed\n", encoding="utf-8")
    (directory / "jobs").mkdir()
    (directory / "jobs" / "wa_e5b_s1.log").write_text("Traceback: boom\n",
                                                       encoding="utf-8")
    mon = make_monitor(FakeDocker(), Clock(), [], rules=_discovery_rules(root))
    row = mon._status_lookup("wa_e5b_s1")
    assert row and row["exit_code"] == 1, row
    assert mon._job_log("wa_e5b_s1").endswith("wa_e5b_s1.log")


def test_a_flat_project_status_file_is_tried_before_the_watcher_dirs(
        tmp_path) -> None:
    """The project-wide TSV stays authoritative when it has the row."""
    root = tmp_path / "data"
    root.mkdir()
    project_tsv = tmp_path / "queue_status.tsv"
    project_tsv.write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T07:58:24Z\tpn_k8_s2\t3\t0\t361\tdone\n", encoding="utf-8")
    directory = _watcher_dir(root, "runlogs", "777")
    (directory / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T08:14:08Z\tpn_k8_s2\t3\t9\t120\tfailed\n", encoding="utf-8")
    rules = {**_discovery_rules(root), "status_file": str(project_tsv)}
    mon = make_monitor(FakeDocker(), Clock(), [], rules=rules)
    row = mon._status_lookup("pn_k8_s2")
    assert row and row["exit_code"] == 0, row


def test_a_dead_watcher_with_a_live_watchers_plan_is_superseded(
        tmp_path, monkeypatch, capsys) -> None:
    """runlogs_e5l vs runlogs_wa2: same plan, one live: log it, no wake."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs_wa2", "4242", plan="tmp/plan_e5l.txt\n")
    dead = _watcher_dir(root, "runlogs_e5l", "999", plan="tmp/plan_e5l.txt\n")
    (dead / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n", encoding="utf-8")
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    assert not [event for event in emitted if event["rule"] == "watcher_dead"], emitted
    err = capsys.readouterr().err
    assert "watcher runlogs_e5l superseded" in err, err
    mon.tick()
    assert capsys.readouterr().err.count("superseded") == 0


def test_a_dead_watcher_with_its_own_plan_lists_only_pending_jobs(
        tmp_path, monkeypatch) -> None:
    """runlogs_wa: dead, not drained, the failed plan job is not pending."""
    root = tmp_path / "data"
    root.mkdir()
    _watcher_dir(root, "runlogs_wa2", "4242", plan="tmp/plan_e5l.txt\n")
    wa = _watcher_dir(root, "runlogs_wa", "777",
                      plan="wa_e5b_s1_a0p25 wa_e5b_s1_a0p75\n")
    (wa / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T08:14:08Z\twa_e5b_s1_a0p25\t3\t1\t120\tfailed\n", encoding="utf-8")
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    evidence = dead[0]["evidence"]
    assert evidence["plan_jobs"] == ["wa_e5b_s1_a0p25", "wa_e5b_s1_a0p75"]
    assert evidence["pending_jobs"] == ["wa_e5b_s1_a0p75"]
    assert evidence["pending_count"] == 1
    assert evidence["last_job"]["job"] == "wa_e5b_s1_a0p25"
    assert evidence["last_job"]["exit_code"] == 1, evidence["last_job"]
    head = digest._monitor_headline(dead[0])
    assert "watcher_dead: runlogs_wa" in head, head
    assert "1 pending: wa_e5b_s1_a0p75" in head, head
    assert "plan still lists" not in head, head
    assert "last job wa_e5b_s1_a0p25 exit 1" in head, head
    assert "dead since " in head, head


def test_pending_plan_jobs_skip_recorded_terminal_states(
        tmp_path, monkeypatch) -> None:
    """Every terminal state is excluded; absent or non-terminal states stay pending."""
    root = tmp_path / "data"
    root.mkdir()
    jobs = ["done_1", "waiting_1", "failed_1", "timed_out_1", "running_1",
            "cancelled_1", "skipped_1", "unknown_1", "waiting_2"]
    wa = _watcher_dir(root, "runlogs_wa", "777",
                      plan=" ".join(jobs) + " QUEUE_EMPTY #marker\n")
    states = {"done_1": "done", "failed_1": "failed", "timed_out_1": "timed_out",
              "running_1": "running", "cancelled_1": "CANCELLED",
              "skipped_1": "skipped", "unknown_1": "unknown"}
    rows = "".join(
        f"2026-12-14T08:14:08Z\t{job}\t3\t1\t120\t{states[job]}\n"
        for job in jobs if job in states)
    (wa / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n" + rows, encoding="utf-8")
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    evidence = dead[0]["evidence"]
    assert evidence["plan_jobs"] == jobs
    assert evidence["pending_jobs"] == ["waiting_1", "running_1", "waiting_2"]
    assert evidence["pending_count"] == 3
    head = digest._monitor_headline(dead[0])
    assert "3 pending: waiting_1 running_1 waiting_2" in head, head
    for finished in ("done_1", "failed_1", "timed_out_1", "cancelled_1",
                     "skipped_1", "unknown_1"):
        assert finished not in head.split("pending:", 1)[1].split(";", 1)[0], head


def test_watcher_dead_lists_first_ten_pending_with_the_full_count(
        tmp_path, monkeypatch) -> None:
    """18 planned, 3 finished -> 15 pending; the digest shows 10 and (+5 more)."""
    root = tmp_path / "data"
    root.mkdir()
    jobs = [f"wa_job_{index:02d}" for index in range(1, 19)]
    wa = _watcher_dir(root, "runlogs_wa", "777", plan=" ".join(jobs) + "\n")
    (wa / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T08:14:08Z\twa_job_01\t3\t0\t120\tdone\n"
        "2026-12-14T08:15:08Z\twa_job_02\t3\t1\t120\tfailed\n"
        "2026-12-14T08:16:08Z\twa_job_03\t3\t1\t120\ttimed_out\n", encoding="utf-8")
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    evidence = dead[0]["evidence"]
    assert evidence["plan_jobs"] == jobs
    assert evidence["pending_jobs"] == jobs[3:13]
    assert evidence["pending_count"] == 15
    head = digest._monitor_headline(dead[0])
    assert ("10 of 15 pending: " + " ".join(jobs[3:13]) + " (+5 more)") in head, head
    pending_part = head.split("; 10 of 15 pending: ", 1)[1].split("; last job", 1)[0]
    for hidden in jobs[13:] + jobs[:3]:
        assert hidden not in pending_part, head
    assert "last job wa_job_03 exit" in head, head


def test_watcher_dead_with_no_pending_jobs_says_so(tmp_path, monkeypatch) -> None:
    """A finished plan still reports the death, but lists no finished job as pending."""
    root = tmp_path / "data"
    root.mkdir()
    wa = _watcher_dir(root, "runlogs_wa", "777", plan="done_a done_b\n")
    (wa / "queue_status.tsv").write_text(
        "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
        "2026-12-14T08:14:08Z\tdone_a\t3\t0\t120\tdone\n"
        "2026-12-14T08:15:08Z\tdone_b\t3\t0\t120\tdone\n", encoding="utf-8")
    emitted: list = []
    mon = make_monitor(FakeDocker(), Clock(), emitted, rules=_discovery_rules(root))
    monkeypatch.setattr(monitor, "pid_alive", lambda pid, *_a: pid == 4242)
    mon.tick()
    dead = [event for event in emitted if event["rule"] == "watcher_dead"]
    assert len(dead) == 1, emitted
    assert dead[0]["evidence"]["pending_jobs"] == []
    assert dead[0]["evidence"]["pending_count"] == 0
    head = digest._monitor_headline(dead[0])
    assert "no pending jobs (2 in plan)" in head, head
    assert "pending:" not in head, head
