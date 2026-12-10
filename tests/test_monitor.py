"""Project monitor: read-only docker/nvidia-smi polling, queue-empty and stall."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from wakey import monitor

BASE = 1_790_000_000.0  # synthetic wall clock (2026-09); log stamps derive from it


def ok(out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, out, "")


def line_at(epoch: float, text: str = "step") -> str:
    stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{stamp} {text}\n"


class FakeDocker:
    """Fake docker/nvidia-smi: records every argv, returns scripted output."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.names: list[str] = []
        self.inspect: dict[str, str] = {}
        self.logs = lambda name, argv: ""
        self.util = "0, 0\n1, 0\n2, 0\n3, 0\n"

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return ok("\n".join(self.names))
        if argv[:2] == ["docker", "inspect"]:
            return ok(self.inspect[argv[-1]])
        if argv[:2] == ["docker", "logs"]:
            if "--tail" in argv:
                return ok("tail line\n")
            return ok(self.logs(argv[-1], argv))
        if argv[:1] == ["nvidia-smi"]:
            return ok(self.util)
        raise AssertionError(f"unexpected command: {argv}")

    def inspected(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[:2] == ["docker", "inspect"]]

    def logged(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[:2] == ["docker", "logs"]]


def inspect_line(requests: list[dict] | None = None, env: list[str] | None = None,
                 running: bool = True, log_path: str = "/var/log/x.log") -> str:
    return "|".join([log_path, "true" if running else "false",
                     json.dumps(requests or []), json.dumps(env or [])])


class Clock:
    def __init__(self) -> None:
        self.now = BASE

    def __call__(self) -> float:
        return self.now


def make_monitor(docker: FakeDocker, clock: Clock, emitted: list, *,
                 job_id: str = "m-test-0001", exclude: list[str] | None = None,
                 empty_min: float = 10.0, stall_min: float = 30.0) -> monitor.Monitor:
    config = {"name_regex": "^da_", "exclude": exclude or ["ejpark_cl"],
              "empty_min": empty_min, "stall_min": stall_min, "poll": 60.0,
              "target": "da_orchestrator", "project": "dense"}
    return monitor.Monitor(config, job_id, runner=monitor.Runner(docker),
                           emit=emitted.append, clock=clock, sleep=lambda _s: None)


def test_colbert_cpu_phase_makes_no_stall() -> None:
    """GPU pinned at 0% but the log grows: activity, no stall event."""
    docker = FakeDocker()
    docker.names = ["da_colbert"]
    docker.inspect["da_colbert"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    clock = Clock()
    emitted: list = []
    mon = make_monitor(docker, clock, emitted)
    docker.logs = lambda name, argv: line_at(clock.now, "loss 1.9")
    for tick in range(0, 6):
        clock.now = BASE + tick * 600.0
        docker.logs = lambda name, argv: line_at(clock.now, f"loss {tick}")  # noqa: B023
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
    # one line at BASE, then silence: 31+ minutes -> exactly one stall
    docker.logs = lambda name, argv: line_at(BASE, "last")
    clock.now = BASE
    mon.tick()
    clock.now = BASE + 600.0
    mon.tick()
    assert emitted == []
    clock.now = BASE + 1900.0
    mon.tick()
    assert len(emitted) == 1 and emitted[0]["label"] == "stall"
    assert emitted[0]["containers"] == ["da_run"]
    assert emitted[0]["gpus"] == {"da_run": [1]}
    assert emitted[0]["target"] == "da_orchestrator"
    # still silent: no second stall for the same episode
    clock.now = BASE + 2500.0
    mon.tick()
    assert len(emitted) == 1
    # a new log line re-arms; silence for another 30 min -> second stall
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
    assert len(emitted) == 1 and emitted[0]["label"] == "queue_empty"
    assert emitted[0]["containers"] == []
    clock.now = BASE + 1200.0
    mon.tick()
    assert len(emitted) == 1, "no repeat while the queue stays empty"
    # a matching container appears: re-arm
    docker.names = ["da_new"]
    docker.inspect["da_new"] = inspect_line(requests=[{"DeviceIDs": ["0"]}])
    docker.logs = lambda name, argv: line_at(clock.now, "step")
    clock.now = BASE + 1300.0
    mon.tick()
    # and drains again: one new event after the tolerance
    docker.names = []
    clock.now = BASE + 1400.0
    mon.tick()
    clock.now = BASE + 2000.0
    mon.tick()
    assert len(emitted) == 2 and emitted[1]["label"] == "queue_empty"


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
    assert "gpu mapping unknown" in monitor.monitor_status()


def test_gpu_utilization_read_only_for_matching_containers() -> None:
    docker = FakeDocker()
    docker.names = ["da_a", "da_b"]
    docker.inspect["da_a"] = inspect_line(requests=[{"DeviceIDs": ["2"]}])
    docker.inspect["da_b"] = inspect_line(requests=[{"DeviceIDs": ["3"]}])
    clock = Clock()
    mon = make_monitor(docker, clock, [])
    mon.tick()
    smi = [argv for argv in docker.calls if argv[:1] == ["nvidia-smi"]]
    assert len(smi) == 1
    # no container matched this time: no nvidia-smi call at all
    docker.names = []
    docker.calls.clear()
    mon.tick()
    assert [argv for argv in docker.calls if argv[:1] == ["nvidia-smi"]] == []


def test_run_refuses_a_second_monitor_for_the_same_project(monkeypatch, capsys) -> None:
    existing = {"id": "m-old", "status": "running", "target": "da",
                "params": {"name_regex": "^da_"}}
    monkeypatch.setattr(monitor, "find_running_monitor", lambda target, regex: existing)
    code = monitor.run("m-new", name_regex="^da_", target="da")
    assert code == 3
    err = capsys.readouterr().err
    assert "already runs as m-old" in err
    assert "one monitor per project" in err
