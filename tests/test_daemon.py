"""Phase 3a shadow daemon: decisions, adoption, mirroring, heartbeat."""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from wakey import cli, daemon, events, guard, monitor, preflight, project, queue, state, stream
from wakey import remote as remote_mod

DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "da_"},
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    },
    "gpus": {"allowed": [0, 1, 2, 3], "min_free_mib": 23000, "max_concurrent": 4},
    "families": {"default": {"timeout_min": 60, "output_gb": 5},
                 "smoke": {"timeout_min": 20, "output_gb": 2}},
    "images": {"allow": ["9fc6ed1139f3"]},
    "migration": {"plan_file": "/runlogs/watcher.plan",
                  "status_file": "/runlogs/queue_status.tsv"},
}

STARTED = "2026-12-11T00:00:00.000000000Z"


def config(**patch):
    raw = {key: value for key, value in DENSE.items()}
    raw.update(patch)
    return project.normalize(raw)


def ok(out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, out, "")


def inspect_line(running: bool = True, *, status: str | None = None,
                 exit_code: int = 0, devices: list[str] | None = None,
                 started: str = STARTED, finished: str = "0001-01-01T00:00:00Z",
                 oom: bool = False) -> str:
    if status is None:
        status = "running" if running else "exited"
    requests = json.dumps([{"DeviceIDs": list(devices)}]) if devices else "[]"
    return "|".join([
        "/var/log/x.log", "true" if running else "false", json.dumps(status),
        "true" if oom else "false", "false", started, json.dumps(exit_code),
        finished, requests, "[]", "cid-1",
    ])


class FakeDocker:
    def __init__(self) -> None:
        self.names: list[str] = []
        self.inspect: dict[str, str] = {}
        # ``docker events … die`` answers: "<epoch>|<container>|<exit code>" lines
        self.die_events: list[str] = []
        # container stdout, keyed by container name (``docker logs``)
        self.logs: dict[str, str] = {}

    def run(self, argv: list[str]) -> subprocess.CompletedProcess:
        if argv[:2] == ["docker", "ps"]:
            return ok("\n".join(self.names))
        if argv[:2] == ["docker", "inspect"]:
            if argv[-1] not in self.inspect:  # removed container: docker exits 1
                return subprocess.CompletedProcess(argv, 1, "", "Error: No such object")
            line = self.inspect[argv[-1]]
            if isinstance(line, str) and line.endswith("|cid-1"):
                # Docker ids are unique per container.  Keep the helper's
                # early-error tests working while giving each name its own id
                # to the project-level exit ledger.
                line = line[:-len("cid-1")] + "cid-" + argv[-1]
            return ok(line)
        if argv[:2] == ["docker", "logs"]:
            ref = argv[-1]
            if ref not in self.logs:
                # Real docker accepts the immutable id as well as the display
                # name.  FakeDocker's default inspect lines are normalised to
                # cid-<name>; use that same mapping for logs.
                for name, line in self.inspect.items():
                    cid = line.rsplit("|", 1)[-1]
                    if cid == "cid-1":
                        cid = "cid-" + name
                    if cid == ref:
                        ref = name
                        break
            return ok(self.logs.get(ref, ""))
        if argv[:2] == ["docker", "events"]:
            return ok("\n".join(self.die_events))
        if argv[:1] == ["nvidia-smi"]:
            return ok("")
        raise AssertionError(f"unexpected: {argv}")


class FakeShell:
    """nvidia-smi answers; every other script is refused loudly."""

    def __init__(self, cards: list[tuple[int, int, int]], procs: dict[int, list[str]]):
        self.cards = cards
        self.procs = procs
        self.calls: list[str] = []

    def __call__(self, script: str) -> tuple[int, str, str]:
        self.calls.append(script)
        if "--query-gpu=index,uuid,memory.used,memory.total" in script:
            lines = [f"{index},GPU-{index},{used},{total}"
                     for index, used, total in self.cards]
            return 0, "\n".join(lines) + "\n", ""
        if "--query-compute-apps" in script:
            lines = [f"GPU-{index}, {pid}, python, 1000"
                     for index, pids in self.procs.items() for pid in pids]
            return 0, "\n".join(lines) + "\n", ""
        raise AssertionError(f"unexpected shell script: {script}")


def free_cards(count: int = 4, *, used: int = 0) -> FakeShell:
    cards = [(index, used, 24576) for index in range(count)]
    return FakeShell(cards, {})


class SmokeShell(FakeShell):
    """nvidia-smi answers plus the docker run/inspect/rm the dispatch path uses."""

    def __init__(self, cards: list[tuple[int, int, int]] | None = None) -> None:
        super().__init__(cards or [(index, 0, 24576) for index in range(4)], {})
        self.containers: dict[str, dict] = {}
        self.owner: dict[str, str] = {}
        self.labels: dict[str, dict[str, str]] = {}
        self.removed: list[str] = []
        self.logs: dict[str, str] = {}
        self.log_errors: dict[str, str] = {}
        self.log_failures: set[str] = set()
        self.ids: dict[str, str] = {}
        self._next_id: dict[str, int] = {}

    def _name_for(self, ref: str) -> str | None:
        if ref in self.containers:
            return ref
        for name, cid in self.ids.items():
            if cid == ref and name in self.containers:
                return name
        return None

    def __call__(self, script: str) -> tuple[int, str, str]:
        if script.startswith("docker "):
            self.calls.append(script)
            return self._docker(script)
        return super().__call__(script)

    def _docker(self, script: str) -> tuple[int, str, str]:
        parts = shlex.split(script)
        if parts[:2] == ["docker", "run"]:
            name = parts[parts.index("--name") + 1]
            self.containers[name] = {"Running": True, "ExitCode": 0}
            labels = {}
            for index, token in enumerate(parts):
                if token == "--label" and index + 1 < len(parts):
                    key, _sep, value = parts[index + 1].partition("=")
                    labels[key] = value
            self.labels[name] = labels
            self.owner[name] = labels.get("wakey.owner", "michael")
            number = self._next_id.get(name, 0) + 1
            self._next_id[name] = number
            # First generation matches FakeDocker's legacy ``cid-<name>``;
            # later generations under the same name get a fresh immutable id.
            cid = f"cid-{name}" if number == 1 else f"cid-{name}-{number}"
            self.ids[name] = cid
            return 0, cid + "\n", ""
        if parts[:2] == ["docker", "inspect"]:
            template = parts[3] if len(parts) > 3 else ""
            ref = parts[-1]
            name = self._name_for(ref)
            if name is None:
                return 1, "", f"Error: No such object: {ref}"
            if ".State" in template:
                return 0, json.dumps(self.containers[name]), ""
            if template == "{{.Id}}":
                return 0, self.ids[name] + "\n", ""
            if "wakey.owner" in template:
                return 0, "%s\n" % self.owner.get(name, ""), ""
            if "Config.Labels" in template:
                labels = dict(self.labels.get(name, {}))
                labels["wakey.owner"] = self.owner.get(name, labels.get("wakey.owner", ""))
                return 0, json.dumps(labels), ""
            return 0, "true", ""
        if parts[:2] == ["docker", "logs"]:
            ref = parts[-1]
            name = self._name_for(ref)
            if name is None:
                return 1, "", f"Error: No such container: {ref}"
            if name in self.log_failures:
                return 1, "", "Error: log driver unavailable"
            return (0, self.logs.get(name, "smoke line one\nsmoke line two\n"),
                    self.log_errors.get(name, ""))
        if parts[:2] == ["docker", "rm"]:
            ref = parts[2]
            name = self._name_for(ref)
            if name is None:
                return 1, "", f"Error: No such container: {ref}"
            self.removed.append(name)
            self.containers.pop(name, None)
            self.ids.pop(name, None)
            return 0, name + "\n", ""
        raise AssertionError(f"unexpected docker script: {script}")


class LaunchFailureShell(SmokeShell):
    """Docker CLI behaviour when a container is created but cannot start."""

    def __init__(self, failure: str) -> None:
        super().__init__()
        self.failure = failure

    def _docker(self, script: str) -> tuple[int, str, str]:
        parts = shlex.split(script)
        if parts[:2] == ["docker", "run"]:
            name = parts[parts.index("--name") + 1]
            if self.failure == "name_conflict":
                return 125, "", (
                    "docker: Error response from daemon: Conflict. The container name "
                    f'"/{name}" is already in use by container "old".')
            if self.failure == "missing_image":
                return 125, "", (
                    "Unable to find image 'missing:latest' locally\n"
                    "docker: Error response from daemon: pull access denied for missing")
            super()._docker(script)
            if self.failure == "wrong_owner":
                self.labels[name]["wakey.owner"] = "someone-else"
                self.owner[name] = "someone-else"
            return 127, "", (
                'docker: Error response from daemon: failed to create task for container: '
                'failed to create shim task: OCI runtime create failed: '
                'exec: "python3": executable file not found in $PATH: unknown')
        return super()._docker(script)


def queue_row(name: str, *, submitted_at: str, family: str = "smoke",
              gpus: list[int] | None = None, command: list[str] | None = None,
              status: str = "ready") -> dict:
    data = {"job_id": f"dense-{name}", "project": "dense", "name": name,
            "family": family, "command": list(command or ["python", "smoke.py"]),
            "gpus": list(gpus or []), "env": {}, "status": status, "deps": [],
            "shadow": False, "submitted_at": submitted_at}
    queue.write_row(data)
    return data


def row(job_id: str = "dense-smoke", *, name: str = "smoke", status: str = "ready",
        gpus: list[int] | None = None, family: str = "smoke",
        command: list[str] | None = None, deps: list[str] | None = None,
        shadow: bool = False) -> dict:
    data = {
        "job_id": job_id, "project": "dense", "name": name, "family": family,
        "command": command or ["python", "p311_colbert_smoke.py"],
        "gpus": list(gpus or []), "env": {}, "status": status,
        "deps": list(deps or []), "shadow": shadow,
        "submitted_at": "2026-12-11T00:00:00Z",
    }
    queue.write_row(data)
    return data


def with_plan(cfg: dict, command: list[str], gpus: list[int],
              family: str = "smoke") -> dict:
    return project.approve_plan(cfg, family, command, gpus, card_hours=1.0,
                                seeds=[1, 2, 3], approved_by="user",
                                approved_at="2026-12-11T08:00:00+09:00")


def make(cfg: dict, cards: FakeShell | None = None, *, docker: FakeDocker | None = None,
         texts: dict[str, str] | None = None, clock=daemon._wall_clock,
         mode: str = "shadow") -> daemon.Daemon:
    docker = docker or FakeDocker()
    cards = cards or free_cards()
    mapping = texts or {}
    return daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60},
                         job_id="d-test", runner=docker, shell=cards,
                         read_text=lambda path: mapping.get(path),
                         emit=lambda event: None, clock=clock,
                         sleep=lambda seconds: None, mode=mode)


def log_actions() -> list[str]:
    path = queue.queue_log_path("dense")
    if not path.is_file():
        return []
    return [json.loads(line)["action"] for line in path.read_text(encoding="utf-8").splitlines()]


def log_rows() -> list[dict]:
    path = queue.queue_log_path("dense")
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# -- the free-card rule ------------------------------------------------------

def test_a_free_card_needs_two_consecutive_polls():
    command = ["python", "train.py", "--gpus", "0"]
    cfg = with_plan(config(), command, [0])
    row("dense-gpu", name="gpu", gpus=[0], family="smoke", command=command)
    inst = make(cfg)

    first = inst.tick()
    assert [(item["action"], item["reason"]) for item in first] == [("wait", "gpu_busy")]
    second = inst.tick()
    assert [(item["action"], item["reason"]) for item in second] == [
        ("launch", "shadow mode: decisions only")]
    assert log_actions().count("would_wait") == 1
    assert log_actions().count("would_launch") == 1
    launch = [entry for entry in log_rows() if entry["action"] == "would_launch"][0]
    assert launch["job"] == "dense-gpu" and launch["gpus"] == [0]
    assert launch["shadow"] is True


def test_a_foreign_process_keeps_a_card_busy_forever():
    command = ["python", "train.py"]
    cfg = with_plan(config(gpus={"allowed": [0], "min_free_mib": 23000,
                                 "max_concurrent": 4}), command, [0])
    row("dense-gpu", name="gpu", gpus=[0], command=command)
    busy = FakeShell([(0, 1000, 24576)], {0: ["12345"]})
    inst = make(cfg, busy)

    for _ in range(4):
        assert [item["reason"] for item in inst.tick()] == ["gpu_busy"]
    # poll counter resets, the card is never free
    assert inst.state.polls == {"0": 0}
    cards = preflight.gpu_state(busy)
    assert inst._free_cards(cards) == set()
    assert "would_launch" not in log_actions()


def test_memory_below_the_threshold_is_not_free():
    command = ["python", "train.py"]
    cfg = with_plan(config(gpus={"allowed": [0], "min_free_mib": 23000,
                                 "max_concurrent": 4}), command, [0])
    row("dense-gpu", name="gpu", gpus=[0], command=command)
    tight = FakeShell([(0, 20000, 24576)], {})  # 4576 MiB free < 23000
    inst = make(cfg, tight)
    inst.tick()
    assert [item["reason"] for item in inst.tick()] == ["gpu_busy"]


def test_a_four_card_job_waits_until_all_four_are_free():
    command = ["python", "train.py", "--gpus", "0,1,2,3"]
    cfg = with_plan(config(), command, [0, 1, 2, 3])
    row("dense-big", name="big", gpus=[0, 1, 2, 3], command=command)
    partly = FakeShell([(0, 0, 24576), (1, 0, 24576), (2, 0, 24576),
                        (3, 3000, 24576)], {3: ["777"]})
    inst = make(cfg, partly)
    inst.tick()
    assert [item["reason"] for item in inst.tick()] == ["gpu_busy"]
    # once the fourth card is free it still needs its own second poll
    inst.shell = free_cards()
    assert [item["reason"] for item in inst.tick()] == ["gpu_busy"]
    assert [item["action"] for item in inst.tick()] == ["launch"]


def test_two_ready_gpu_rows_cannot_claim_the_same_card_in_one_tick():
    command = ["python", "train.py"]
    cfg = with_plan(config(), command, [0])
    row("dense-a", name="a", gpus=[0], command=command)
    row("dense-b", name="b", gpus=[0], command=command)
    inst = make(cfg)
    inst.tick()  # first poll
    decisions = inst.tick()
    by_job = {item["job"]: item for item in decisions}
    assert by_job["dense-a"]["action"] == "launch"
    assert by_job["dense-b"]["reason"] == "gpu_busy"


def test_a_gpu_job_without_an_approved_plan_waits_with_reason_plan():
    command = ["python", "train.py"]
    cfg = config()
    row("dense-gpu", name="gpu", gpus=[0], command=command)
    inst = make(cfg)
    inst.tick()
    assert [item["reason"] for item in inst.tick()] == ["plan"]
    assert "would_launch" not in log_actions()


def test_a_shadow_row_is_never_dispatchable_but_its_would_launch_is_logged():
    row("dense-shadow-smoke", name="smoke", status="pending", shadow=True)
    inst = make(config())
    inst.tick()  # first scan: the 2-poll free-card rule has not confirmed a card yet
    decisions = inst.tick()
    assert [(item["action"], item["reason"]) for item in decisions] == [("launch", "shadow")]
    would = [line for line in log_rows() if line["action"] == "would_launch"]
    assert [(line["job"], line["reason"], line["cards"]) for line in would] == [
        ("dense-shadow-smoke", "shadow", [0, 1, 2, 3])]
    # the tick after it must not log the same shadow launch again
    inst.tick()
    assert len([line for line in log_rows() if line["action"] == "would_launch"]) == 1


def _pair_shadow_launches(rows: list[dict], launches: list[dict]) -> list[dict]:
    """Pair each shadow row's first would_launch with the watcher's launch of that job."""
    first: dict[str, dict] = {}
    for line in rows:
        if line.get("action") == "would_launch" and line.get("job") not in first:
            first[line["job"]] = line
    pairs = []
    for launch in launches:
        picked = first.get(f"dense-shadow-{launch['name']}")
        pairs.append({
            "name": launch["name"],
            "found": picked is not None,
            "gap_scans": (launch["scan"] - picked["scan"]) if picked else None,
            "same_card": bool(picked) and launch["card"] in picked["cards"],
            "cards": picked["cards"] if picked else [],
        })
    return pairs


def test_a_watcher_launch_pairs_with_its_shadow_would_launch():
    texts = {"/runlogs/watcher.plan": "smoke\nencode\n"}
    inst = make(config(), texts=texts)
    for _ in range(3):  # mirror on the first tick, then the 2-poll free-card rule
        inst.tick()
    assert {line["action"] for line in log_rows()} >= {"shadow-add", "would_launch"}
    first_scan = min(line["scan"] for line in log_rows() if line["action"] == "would_launch")
    inst.tick()
    rows = log_rows()
    launches = [{"name": "smoke", "scan": first_scan + 2, "card": 3}]
    pairs = _pair_shadow_launches(rows, launches)
    assert pairs == [{"name": "smoke", "found": True, "gap_scans": 2, "same_card": True,
                      "cards": [0, 1, 2, 3]}]
    # a launch on a card the decision did not see as free is a mismatch, not a pass
    odd = _pair_shadow_launches(rows, [{"name": "smoke", "scan": first_scan + 2, "card": 9}])
    assert odd[0]["same_card"] is False


def test_the_cards_line_is_logged_only_when_the_free_set_changes():
    inst = make(config())
    inst.tick()
    inst.tick()
    cards = [line for line in log_rows() if line["action"] == "cards"]
    assert [line["free"] for line in cards] == [[0, 1, 2, 3]]
    inst.tick()
    assert len([line for line in log_rows() if line["action"] == "cards"]) == 1


def test_dependencies_and_blocked_rows_wait_with_their_own_reason():
    row("dense-first", name="first", status="running")
    row("dense-second", name="second", deps=["dense-first"])
    row("dense-blocked", name="blocked", status="blocked")
    inst = make(config())
    reasons = {item["job"]: item["reason"] for item in inst.tick()}
    assert reasons == {"dense-second": "deps", "dense-blocked": "preflight"}


def test_a_cpu_only_family_is_capped_by_its_own_max_concurrent():
    """CPU-only rows never count against gpus.max_concurrent: the family is the cap."""
    cfg = config(gpus={"allowed": [0, 1, 2, 3], "min_free_mib": 23000,
                       "max_concurrent": 1},
                 families={"smoke": {"timeout_min": 20, "output_gb": 2,
                                     "max_concurrent": 2}})
    for index in range(5):
        row(f"dense-{index}", name=f"job{index}", family="smoke")
    decisions = make(cfg).tick()
    actions = [item["action"] for item in decisions]
    assert actions.count("launch") == 2
    assert [item["reason"] for item in decisions if item["action"] == "wait"] == [
        "max_concurrent", "max_concurrent", "max_concurrent"]


def test_a_cpu_only_row_does_not_take_a_gpu_slot():
    cfg = config(gpus={"allowed": [0, 1], "min_free_mib": 23000, "max_concurrent": 1},
                 families={"default": {"timeout_min": 60, "output_gb": 5},
                           "smoke": {"timeout_min": 20, "output_gb": 2,
                                     "max_concurrent": 4}})
    for index in range(3):
        row(f"dense-{index}", name=f"job{index}", family="smoke")
    inst = make(cfg)
    decisions = inst.tick()
    assert [item["action"] for item in decisions].count("launch") == 3


# -- adoption and shadow input ----------------------------------------------

def test_a_running_container_is_adopted_as_a_running_row():
    docker = FakeDocker()
    docker.names = ["da_train_x"]
    docker.inspect = {"da_train_x": inspect_line(running=True)}
    inst = make(config(), docker=docker)
    inst.tick()

    rows = queue.all_rows("dense")
    assert len(rows) == 1
    assert rows[0]["status"] == "running" and rows[0]["adopted"] is True
    assert rows[0]["container"] == "da_train_x"
    assert "adopt" in log_actions()
    # an adopted row is not a dispatch candidate
    assert all(item["job"] != rows[0]["job_id"] for item in inst.tick())


def test_a_new_id_under_a_used_name_gets_a_new_row_and_never_reopens_the_old_one():
    docker = FakeDocker()
    docker.names = ["da_train_x"]
    docker.inspect["da_train_x"] = inspect_line(running=True)[:-len("cid-1")] + "cid-a"
    inst = make(config(), docker=docker)
    inst.tick()
    old = queue.all_rows("dense")[0]
    assert old["container_id"] == "cid-a" and old["status"] == "running"

    # Docker reused the display name for a different immutable container.
    docker.inspect["da_train_x"] = (
        inspect_line(running=True, started="2026-09-02T00:00:00.000000000Z")
        [:-len("cid-1")] + "cid-b")
    inst.tick()
    rows = {row["container_id"]: row for row in queue.all_rows("dense")}
    assert set(rows) == {"cid-a", "cid-b"}
    assert rows["cid-b"]["status"] == "running"
    assert rows["cid-a"]["job_id"] == old["job_id"]
    assert rows["cid-a"]["status"] != "running"
    assert rows["cid-b"]["job_id"] != rows["cid-a"]["job_id"]


def test_a_pending_row_is_not_hijacked_by_a_different_container_with_its_name():
    existing = row("dense-train_x", name="train_x", status="pending")
    docker = FakeDocker()
    docker.names = ["da_train_x"]
    docker.inspect = {"da_train_x": inspect_line(running=True)}
    inst = make(config(), docker=docker)
    inst.tick()
    rows = queue.all_rows("dense")
    by_id = {item["job_id"]: item for item in rows}
    assert len(rows) == 2
    # A pending reservation is not evidence that an already-running container
    # is that job.  It stays untouched; the observed run gets its own row.
    assert by_id[existing["job_id"]]["status"] == "pending"
    assert all(item.get("container_id") != "cid-da_train_x"
               for item in [by_id[existing["job_id"]]])
    adopted = [item for item in rows if item["job_id"] != existing["job_id"]][0]
    assert adopted["status"] == "running" and adopted["container_id"] == "cid-da_train_x"


def test_eight_adopted_rows_close_when_their_containers_are_gone():
    """active must equal the number of matching running containers.

    On 2026-12-12 the daemon ended with ``active=8`` and ``containers: []``: the
    adopted rows never reached a terminal state, so the queue counted ghosts and
    refused to launch although no container was running.
    """
    names = [f"da_j{index}" for index in range(8)]
    docker = FakeDocker()
    docker.names = list(names)
    docker.inspect = {name: inspect_line(running=True) for name in names}
    inst = make(config(), docker=docker)
    inst.tick()
    assert inst._active(queue.all_rows("dense")) == 8

    docker.names = []
    docker.inspect = {name: inspect_line(running=False, status="exited", exit_code=0)
                      for name in names}
    inst.tick()
    rows = queue.all_rows("dense")
    assert inst._active(rows) == 0
    assert {row["status"] for row in rows} == {"done"}
    assert all(row["ended_at"] for row in rows)
    # Row and event now share one resolution: the inspect source, not a generic tag.
    assert all(row["reason"].endswith("(docker inspect)") for row in rows)
    assert log_actions().count("close") == 8


def test_a_disappeared_container_closes_its_row_as_unknown():
    """Gone, and nothing recorded how it ended: unknown, never "failed"."""
    docker = FakeDocker()
    docker.names = ["da_x"]
    docker.inspect = {"da_x": inspect_line(running=True)}
    inst = make(config(), docker=docker)
    inst.tick()
    docker.names = []
    docker.inspect = {}
    inst.tick()
    row = queue.all_rows("dense")[0]
    assert row["status"] == "unknown"
    assert "no exit code" in row["reason"]
    assert row["exit_code"] is None
    assert row["history"][-1]["source"] == "no exit code recorded"


def test_an_adopted_row_closes_from_the_status_file_after_a_restart():
    """A restarted daemon has no container memory: the table closes the ghost."""
    existing = row("dense-adopted-x", name="x", status="running")
    existing.update({"adopted": True, "container": "da_x"})
    queue.write_row(existing)
    texts = {"/runlogs/queue_status.tsv": (
        "job\tstate\texit_code\ttime_utc\nx\tdone\t0\t2026-12-12T00:00:00Z\n")}
    inst = make(config(), texts=texts)
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert "status_file" in row_after["reason"]
    assert inst._active(queue.all_rows("dense")) == 0


def test_an_adopted_ghost_without_a_status_row_closes_as_unknown():
    """No container, no status row: the row must not stay active either."""
    existing = row("dense-adopted-y", name="y", status="running")
    existing.update({"adopted": True, "container": "da_y"})
    queue.write_row(existing)
    inst = make(config(), texts={})
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "unknown"
    assert "no exit code" in row_after["reason"]
    assert inst._active(queue.all_rows("dense")) == 0


def test_a_removed_container_closes_done_from_the_status_table():
    """es750_s0/s1/s2 (2026-12-14): a --rm container gone before inspect was closed failed.

    The run had exit 0 in the watcher table; the row was mirrored under the
    container-stripped name, so the table lookup missed it and the row ended
    ``failed, container disappeared`` while the event said ``exit 0``.
    """
    existing = row("dense-shadow-es750_s1", name="es750_s1", status="running")
    existing.update({"adopted": True, "container": "da_es750_s1"})
    queue.write_row(existing)
    texts = {"/runlogs/queue_status.tsv": (
        "time_utc\tjob\texit_code\tduration_s\tstatus\n"
        "2026-12-14T05:35:53Z\tes750_s1\t0\t138\tdone\n")}
    inst = make(config(), texts=texts)
    inst.tick()
    after = queue.all_rows("dense")[0]
    assert after["status"] == "done"
    assert after["exit_code"] == 0
    assert after["exit_source"] == "status_file"
    assert after["duration_s"] == 138.0


def test_a_removed_container_without_any_exit_source_is_unknown_not_failed():
    existing = row("dense-shadow-zz", name="zz", status="running")
    existing.update({"adopted": True, "container": "da_zz"})
    queue.write_row(existing)
    inst = make(config(), texts={})
    inst.tick()
    after = queue.all_rows("dense")[0]
    assert after["status"] == "unknown"
    assert after["exit_source"] == "no exit code recorded"
    assert after["exit_code"] is None


def test_two_events_in_one_tick_get_distinct_ids(wakey_home, monkeypatch):
    """One id builder: job + seq. Two exits in the same second must not collide."""
    monkeypatch.setattr(events, "iso", lambda: "2026-12-12T00:22:27+00:00")
    docker = FakeDocker()
    docker.names = ["da_a", "da_b"]
    docker.inspect = {"da_a": inspect_line(running=True), "da_b": inspect_line(running=True)}
    inst = daemon.Daemon("dense", config(), {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=docker, shell=free_cards(),
                         read_text=lambda path: {}, clock=lambda: 1_796_000_000.0,
                         sleep=lambda seconds: None)
    inst.tick()
    docker.names = []
    docker.inspect = {"da_a": inspect_line(running=False, status="exited", exit_code=0),
                      "da_b": inspect_line(running=False, status="exited", exit_code=0)}
    inst.tick()
    lines = [json.loads(line) for line in
             state.stream_path().read_text(encoding="utf-8").splitlines() if line.strip()]
    exits = [event for event in lines if event.get("rule") == "container_exited"]
    assert len(exits) == 2
    assert len({event["id"] for event in exits}) == 2
    assert all(event["ts"] == "2026-12-12T00:22:27+00:00" for event in exits)
    assert [event["id"] for event in exits] == [f"d-test:{event['seq']}" for event in exits]


def test_only_the_current_watcher_plan_is_mirrored_as_shadow_rows():
    texts = {"/runlogs/watcher.plan": "smoke\nencode\nQUEUE_EMPTY\n",
             "/runlogs/queue_status.tsv": (
                 "job\tstatus\nsmoke\tdone\nencode\tpending\n"
                 "old_a\tdone\nold_b\tpending\n")}
    inst = make(config(), texts=texts)
    decisions = inst.tick()
    # the plan is mirrored before the decision, so the first scan already sees it
    assert {item["reason"] for item in decisions} == {"shadow"}
    assert all(item["action"] == "wait" for item in decisions)
    rows = {item["name"]: item for item in queue.all_rows("dense")}
    assert set(rows) == {"smoke", "encode"}
    assert all(item["shadow"] is True and item["status"] == "pending"
               for item in rows.values())
    assert log_actions().count("shadow-add") == 2
    # mirrored rows are reported, never dispatched
    assert {item["reason"] for item in inst.tick()} == {"shadow"}


def test_a_status_row_outside_the_plan_is_not_mirrored():
    texts = {"/runlogs/watcher.plan": "smoke\n",
             "/runlogs/queue_status.tsv": "job\tstatus\nsmoke\tpending\nencode\tpending\n"}
    make(config(), texts=texts).tick()
    assert [item["name"] for item in queue.all_rows("dense")] == ["smoke"]


def test_a_single_line_plan_mirrors_every_name_on_it():
    plan = "grid_1e5_002 grid_1e5_005 grid_1e4_002 d_qf_s0 d_both_s2\n"
    make(config(), texts={"/runlogs/watcher.plan": plan}).tick()
    names = sorted(item["name"] for item in queue.all_rows("dense"))
    assert names == ["d_both_s2", "d_qf_s0", "grid_1e4_002", "grid_1e5_002", "grid_1e5_005"]


def test_a_shadow_row_leaving_the_plan_is_archived_not_deleted():
    texts = {"/runlogs/watcher.plan": "smoke\nencode\n"}
    inst = make(config(), texts=texts)
    inst.tick()
    assert len(queue.all_rows("dense")) == 2
    inst.read_text = lambda path: "smoke\n"
    inst.tick()
    rows = [item["name"] for item in queue.all_rows("dense")]
    assert rows == ["smoke"]
    pruned = [row for row in log_rows() if row["action"] == "shadow-prune"]
    assert [row["job"] for row in pruned] == ["dense-shadow-encode"]
    archived = list((queue.queue_root("dense") / "archive").rglob("dense-shadow-encode.json"))
    assert len(archived) == 1 and archived[0].is_file()


def test_decisions_are_logged_only_when_they_change():
    inst = make(config())
    row(status="ready", gpus=[0])
    inst.tick()
    assert log_actions().count("would_wait") == 1
    assert log_actions().count("summary") == 1
    inst.tick()
    assert log_actions().count("would_wait") == 1  # unchanged: no new line
    assert log_actions().count("summary") == 1     # hourly summary only
    row(status="blocked", gpus=[0])
    inst.tick()
    waits = [item for item in log_rows() if item["action"] == "would_wait"]
    assert [item["reason"] for item in waits] == ["plan", "preflight"]


def test_the_hourly_summary_repeats_after_an_hour():
    now = [1_700_000_000.0]
    inst = make(config(), clock=lambda: now[0])
    row(status="ready")
    inst.tick()
    now[0] += 1800
    inst.tick()
    assert log_actions().count("summary") == 1
    now[0] += 1801
    inst.tick()
    assert log_actions().count("summary") == 2


def test_the_daemon_refuses_to_start_while_a_monitor_of_the_project_runs():
    directory = state.job_dir("m-live")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "m-live", "kind": "monitor", "project": "dense",
                                "status": "running", "pid": os.getpid()})
    inst = make(config())
    with pytest.raises(daemon.DaemonError, match="one rules engine per project"):
        inst.run()
    assert not (inst.directory / "meta.json").exists()


def test_a_monitor_refuses_to_start_while_the_daemon_runs():
    directory = state.job_dir("d-live")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "d-live", "kind": "daemon", "project": "dense",
                                "status": "running", "pid": os.getpid()})
    code = monitor.run("m-ref", project="dense", name_regex="^da_", target="workspace:X")
    assert code == 3


def test_the_daemon_refuses_to_start_while_another_daemon_of_the_project_runs():
    """Two daemons ran side by side on 2026-12-14: start only checked for a monitor."""
    directory = state.job_dir("d-other")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "d-other", "kind": "daemon", "project": "dense",
                                "status": "running", "pid": os.getpid()})
    inst = make(config())
    with pytest.raises(daemon.DaemonError, match="one daemon per project"):
        inst.run()
    assert not (inst.directory / "meta.json").exists()


def test_a_dead_daemon_meta_does_not_block_a_new_start():
    directory = state.job_dir("d-gone")
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": "d-gone", "kind": "daemon", "project": "dense",
                                "status": "running", "pid": 999_999_999})
    assert monitor.running_engine("dense", "daemon") is None


def test_remote_daemon_stop_takes_the_id_as_its_value(monkeypatch):
    """`--stop <id>` with no --project: the wrong form used on 2026-12-14 stopped nothing."""
    seen: list[tuple[str, str]] = []

    def fake_stop(remote: str, job_id: str) -> str:
        seen.append((remote, job_id))
        return f"/data/michael/wakeywakey/state/jobs/{job_id}/STOP"

    monkeypatch.setattr(remote_mod, "stop_daemon", fake_stop)
    assert cli.main(["remote", "daemon", "lab", "--stop", "d20261214-143049-7004"]) == 0
    assert seen == [("lab", "d20261214-143049-7004")]


def test_the_queue_log_rotates_instead_of_growing_past_twenty_megabytes():
    path = queue.queue_log_path("dense")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (queue.LOG_MAX_BYTES + 1))
    queue.append_log("dense", "summary", detail="after rotation")
    rotated = list((queue.queue_root("dense") / "archive").rglob("queue-*.log"))
    assert len(rotated) == 1
    assert rotated[0].stat().st_size > queue.LOG_MAX_BYTES
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_status_and_default_project_resolve_without_a_project_flag():
    queue.config_path("dense").parent.mkdir(parents=True, exist_ok=True)
    queue.config_path("dense").write_text("{}", encoding="utf-8")
    assert queue.default_project() == "dense"
    assert "daemon" in daemon.status("")
    queue.config_path("other").write_text("{}", encoding="utf-8")
    with pytest.raises(queue.QueueError, match="several projects"):
        queue.default_project()


def test_remote_daemon_status_needs_no_project_flag(monkeypatch):
    def fake_status(remote: str) -> str:
        return f"daemon dense mode=shadow (remote {remote})"

    monkeypatch.setattr(remote_mod, "daemon_status_remote", fake_status)
    assert cli.main(["remote", "daemon", "lab", "--status"]) == 0
    assert cli.main(["remote", "daemon", "lab", "--dry-run"]) == 2


def test_mirroring_is_idempotent_across_ticks():
    inst = make(config(), texts={"/runlogs/watcher.plan": "smoke\n"})
    inst.tick()
    inst.tick()
    assert len(queue.all_rows("dense")) == 1
    assert log_actions().count("shadow-add") == 1


# -- lifecycle ---------------------------------------------------------------

def test_the_stop_flag_ends_the_tick_without_deciding():
    inst = make(config())
    inst.directory.mkdir(parents=True, exist_ok=True)
    (inst.directory / "STOP").write_text("stop\n", encoding="utf-8")
    with pytest.raises(daemon.DaemonStopped):
        inst.tick()
    assert log_actions() == []


def test_the_heartbeat_is_written_every_tick_and_status_reads_it():
    fixed = 1_700_000_000.0
    inst = make(config(), clock=lambda: fixed)
    inst.tick()
    rows = state.read_daemons(now=fixed)
    assert len(rows) == 1
    assert rows[0]["project"] == "dense" and rows[0]["mode"] == "shadow"
    assert rows[0]["shadow"] is True and rows[0]["poll_s"] == 60.0
    assert rows[0]["age_s"] == 0.0
    assert "daemon dense mode=shadow shadow=True" in daemon.status("dense")


def test_shadow_mode_never_starts_a_container():
    """A launch decision in shadow mode is a record, not a docker run."""
    command = ["python", "train.py"]
    cfg = with_plan(config(), command, [0], family="default")
    queue_row("gpu_a", submitted_at="2026-12-14T03:00:00Z", family="default",
              gpus=[0], command=command)
    shell = SmokeShell()
    inst = make(cfg, cards=shell, mode="shadow")
    inst.tick()
    decisions = inst.tick()
    assert [item["action"] for item in decisions] == ["launch"]
    assert not [call for call in shell.calls if call.startswith("docker run")]
    assert queue.all_rows("dense")[0]["status"] == "ready"


def test_the_stream_keepalive_carries_the_daemon_heartbeat(tmp_path):
    inst = make(config())
    inst.tick()
    events = tmp_path / "events.jsonl"
    events.write_text("", encoding="utf-8")
    out = io.StringIO()

    class Enough(Exception):
        pass

    def stop(seconds: float) -> None:
        raise Enough

    with pytest.raises(Enough):
        stream.follow(0, out=out, path=events, keepalive=0.0, poll=0.0,
                      sleep=stop, clock=inst.clock)
    beat = json.loads(out.getvalue().strip().splitlines()[-1])
    assert beat["type"] == "keepalive"
    assert beat["daemons"][0]["project"] == "dense"
    assert beat["daemons"][0]["mode"] == "shadow"


def test_cli_refuses_to_start_without_the_shadow_flag(monkeypatch):
    from wakey import cli

    called: list[str] = []
    monkeypatch.setattr(daemon, "run", lambda *a, **k: called.append("run") or 0)
    assert cli.main(["daemon", "run", "--project", "dense"]) == 3
    assert called == []


# ---------------------------------------------------------------------------
# first-tick reconcile: jobs that ended while nobody was watching
# ---------------------------------------------------------------------------

STATUS = "/runlogs/queue_status.tsv"
STATUS_TEXT = ("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
               "2026-12-11T01:00:00Z\tgrid_1e4\t0\t1\t60\tfailed\n")


def reconcile_daemon(emitted: list, texts: dict, clock, job_id: str = "d-recon") -> daemon.Daemon:
    cfg = config()
    return daemon.Daemon("dense", cfg, project.monitor_rules(cfg), job_id=job_id,
                         runner=FakeDocker(), shell=free_cards(),
                         read_text=lambda path: texts.get(path),
                         emit=emitted.append, clock=clock, sleep=lambda seconds: None)


def gap_daemon(docker: FakeDocker, emitted: list, texts: dict, clock,
               job_id: str) -> daemon.Daemon:
    cfg = config()
    return daemon.Daemon("dense", cfg, project.monitor_rules(cfg), job_id=job_id,
                         runner=docker, shell=free_cards(),
                         read_text=lambda path: texts.get(path),
                         emit=emitted.append, clock=clock, sleep=lambda seconds: None)


def test_an_exit_in_the_restart_gap_is_reported_once():
    """One daemon stops, the job dies, the next start must still report it."""
    clock = [1796962000.0]
    docker = FakeDocker()
    first: list[dict] = []
    before = gap_daemon(docker, first, {STATUS: ""}, lambda: clock[0], "d-gap-one")
    before._start_meta()
    before.tick()
    assert [e for e in first if e.get("rule") == "container_exited"] == []

    clock[0] += 120.0
    died = int(clock[0] - 30.0)
    docker.die_events = [f"{died}|da_grid_1e4|0|9f2b1c4d77aa"]

    second: list[dict] = []
    after = gap_daemon(docker, second, {STATUS: ""}, lambda: clock[0], "d-gap-two")
    after._start_meta()
    after.tick()
    exits = [e for e in second if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    assert exits[0]["evidence"]["container"] == "da_grid_1e4"
    assert exits[0]["evidence"]["exit_code"] == 0
    assert exits[0]["source"].startswith("docker events")

    clock[0] += 60.0
    third: list[dict] = []
    again = gap_daemon(docker, third, {STATUS: ""}, lambda: clock[0], "d-gap-three")
    again._start_meta()
    again.tick()
    assert [e for e in third if e.get("rule") == "container_exited"] == []


def test_an_exit_already_delivered_is_not_sent_again_by_the_next_start():
    clock = [1796962000.0]
    docker = FakeDocker()
    docker.die_events = [f"{int(clock[0] - 10)}|da_grid_1e4|0|abc123abc123"]
    first: list[dict] = []
    one = gap_daemon(docker, first, {STATUS: ""}, lambda: clock[0], "d-dup-one")
    one._start_meta()
    one.tick()
    assert len([e for e in first if e.get("rule") == "container_exited"]) == 1

    clock[0] += 60.0
    second: list[dict] = []
    two = gap_daemon(docker, second, {STATUS: ""}, lambda: clock[0], "d-dup-two")
    two._start_meta()
    two.tick()
    assert [e for e in second if e.get("rule") == "container_exited"] == []


def test_the_gap_reconcile_falls_back_to_the_status_row():
    """No die event survived (docker events pruned): the row still tells."""
    clock = [1796962000.0]
    docker = FakeDocker()
    first: list[dict] = []
    one = gap_daemon(docker, first, {STATUS: ""}, lambda: clock[0], "d-row-one")
    one._start_meta()
    one.tick()

    clock[0] = 1796963000.0
    row = ("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
           "2026-12-11T04:20:00Z\tgrid_1e4\t0\t0\t360\tdone\n")
    second: list[dict] = []
    two = gap_daemon(docker, second, {STATUS: row}, lambda: clock[0], "d-row-two")
    two._start_meta()
    two.tick()
    exits = [e for e in second if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    assert exits[0]["evidence"]["exit_code"] == 0
    assert exits[0]["source"].startswith("status_file ")

    clock[0] += 60.0
    third: list[dict] = []
    three = gap_daemon(docker, third, {STATUS: row}, lambda: clock[0], "d-row-three")
    three._start_meta()
    three.tick()
    assert [e for e in third if e.get("rule") == "container_exited"] == []


def test_the_first_start_adopts_the_exits_the_log_already_reports():
    """No cursor and no delivered map: the event log is the only memory."""
    clock = [1796962000.0]
    reported = json.dumps({"seq": 158, "job": "grid_1e4", "type": "monitor",
                           "rule": "container_exited", "label": "completed",
                           "evidence": {"container": "da_grid_1e4"}})
    state.stream_path().parent.mkdir(parents=True, exist_ok=True)
    state.stream_path().write_text(reported + "\n", encoding="utf-8")
    docker = FakeDocker()
    docker.die_events = [f"{int(clock[0] - 30)}|da_grid_1e4|0|aaaabbbbcccc"]
    emitted: list[dict] = []
    one = gap_daemon(docker, emitted, {STATUS: ""}, lambda: clock[0], "d-seed-one")
    one._start_meta()
    one.tick()
    # A legacy event names only the old container.  It must not suppress the
    # first cid-qualified report for a new container using the same name.
    exits = [e for e in emitted if e.get("rule") == "container_exited"]
    assert len(exits) == 1 and exits[0]["job"] == "grid_1e4"
    assert exits[0]["evidence"]["container_id"] == "aaaabbbbcccc"

    # A different exit in the same window is still reported.
    docker.die_events = [f"{int(clock[0] - 20)}|da_grid_1e5|3|dddddddddddd"]
    again: list[dict] = []
    two = gap_daemon(docker, again, {STATUS: ""}, lambda: clock[0], "d-seed-two")
    two._start_meta()
    two.tick()
    exits = [e for e in again if e.get("rule") == "container_exited"]
    assert len(exits) == 1 and exits[0]["job"] == "grid_1e5"


def previous_monitor(heartbeat: float, job_id: str = "d-prev") -> None:
    directory = state.job_dir(job_id)
    directory.mkdir(parents=True, exist_ok=True)
    state.save_meta(directory, {"id": job_id, "kind": "monitor", "status": "running",
                                "project": "dense", "heartbeat_at": heartbeat,
                                "started_at": heartbeat - 60.0})


def test_first_tick_reconciles_a_job_that_ended_unwatched():
    emitted: list[dict] = []
    now = 1796962000.0
    watched = reconcile_daemon(emitted, {STATUS: STATUS_TEXT}, lambda: now)
    watched._start_meta()
    watched.tick()
    exits = [event for event in emitted if event.get("rule") == "container_exited"]
    assert len(exits) == 1
    event = exits[0]
    assert event["job"] == "grid_1e4"
    assert event["evidence"]["container"] == "da_grid_1e4"
    assert event["evidence"]["exit_code"] == 1
    assert event["evidence"]["status"] == "failed"
    assert event["source"].startswith("status_file ")
    assert watched.reconciled is True


def test_first_tick_ignores_rows_that_ended_before_the_previous_heartbeat():
    emitted: list[dict] = []
    previous_monitor(1796962300.0)
    now = 1796962400.0
    daemon_obj = reconcile_daemon(emitted, {STATUS: STATUS_TEXT}, lambda: now)
    daemon_obj._start_meta()
    daemon_obj.tick()
    assert [event for event in emitted if event.get("rule") == "container_exited"] == []
    assert daemon_obj.since == 1796962300.0


def test_a_second_restart_does_not_repeat_a_reconciled_exit():
    first: list[dict] = []
    clock = [1796962000.0]
    watched = reconcile_daemon(first, {STATUS: STATUS_TEXT}, lambda: clock[0], job_id="d-one")
    watched._start_meta()
    watched.tick()
    assert len([e for e in first if e.get("rule") == "container_exited"]) == 1

    clock[0] += 60.0
    second: list[dict] = []
    again = reconcile_daemon(second, {STATUS: STATUS_TEXT}, lambda: clock[0], job_id="d-two")
    again._start_meta()
    again.tick()
    assert [e for e in second if e.get("rule") == "container_exited"] == []
    assert again.since is not None and again.since >= 1796962000.0


def test_first_tick_without_status_rows_emits_nothing():
    emitted: list[dict] = []
    empty = "time_utc\tjob\tdevice\texit\tseconds\tstate\n"
    now = 1796962000.0
    daemon_obj = reconcile_daemon(emitted, {STATUS: empty}, lambda: now)
    daemon_obj._start_meta()
    daemon_obj.tick()
    assert emitted == []


def test_daemon_refuses_a_rules_file():
    cfg = config()
    with pytest.raises(daemon.DaemonError) as caught:
        daemon.rules_for(cfg, "/tmp/rules.json")
    assert "--rules" in str(caught.value)
    assert daemon.rules_for(cfg)["container_to_job"] == "strip prefix: da_"


def test_derived_rules_read_a_removed_container_from_the_status_file(tmp_path):
    """The rules the daemon derives must carry the status table and job-log glob."""
    status = tmp_path / "queue_status.tsv"
    status.write_text("time_utc\tjob\tdevice\texit\tseconds\tstate\n"
                      "2026-12-11T05:00:00Z\tgrid_x\t0\t7\t30\tfailed\n", encoding="utf-8")
    raw = dict(DENSE, migration={**DENSE["migration"], "status_file": "/runlogs/queue_status.tsv"})
    cfg = project.normalize(raw)
    rules_cfg = project.monitor_rules(cfg)
    assert rules_cfg["status_file"] == "/runlogs/queue_status.tsv"
    assert rules_cfg["job_log_glob"] == "/runlogs/jobs/{job}.log"
    # the same config with real local paths (the shape is what is under test)
    rules_cfg["status_file"] = str(status)

    emitted: list[dict] = []

    class GoneDocker:
        def run(self, argv: list[str]) -> subprocess.CompletedProcess:
            if argv[:2] == ["docker", "ps"]:
                return subprocess.CompletedProcess([], 0, "", "")
            if argv[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess([], 1, "", "Error: No such object")
            if argv[:2] == ["docker", "logs"]:
                return subprocess.CompletedProcess([], 1, "", "")
            raise AssertionError(f"unexpected: {argv}")

    mon = monitor.Monitor(rules_cfg, "m-derived", runner=GoneDocker(),
                          emit=emitted.append, clock=lambda: 1796963000.0,
                          sleep=lambda seconds: None)
    mon.state.running = ["da_grid_x"]
    mon.tick()
    exits = [event for event in emitted if event.get("rule") == "container_exited"]
    assert len(exits) == 1
    event = exits[0]
    assert event["evidence"]["exit_code"] == 7
    assert event["evidence"]["status"] == "failed"
    assert event["job"] == "grid_x"
    assert "status_file" in event["source"]

# -- mid-job checkpoint ------------------------------------------------------

STEP_RE = (r"^step (?P<step>\d+) loss (?P<loss>[-\w.+eE]+) .*step_s (?P<step_s>[\d.]+) "
           r".*peak (?P<peak>[\d.]+) GB .*t=(?P<elapsed>\d+)s")


def checkpoint_config(tmp_path, *, total=1500, regex=STEP_RE):
    families = {"default": {"timeout_min": 60, "output_gb": 5,
                            "progress_regex": regex, "total_steps": total},
                "smoke": {"timeout_min": 20, "output_gb": 2}}
    migration = {"plan_file": "/runlogs/watcher.plan",
                 "status_file": "/runlogs/queue_status.tsv",
                 "job_log_glob": "/runlogs/jobs/{job}.log"}
    return config(families=families, migration=migration)


def make_checkpoint(cfg, tmp_path, *, shadow=True, emitted=None, mode=None, docker=None):
    """The daemon reads its job log through the injected tail, not the real path."""
    return daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         mode=mode or ("shadow" if shadow else "smoke-only"),
                         runner=docker or FakeDocker(), shell=free_cards(),
                         read_text=lambda path: None,
                         emit=(emitted.append if emitted is not None else (lambda event: None)),
                         clock=daemon._wall_clock, sleep=lambda seconds: None,
                         log_tail=lambda path: (tmp_path / path.rsplit("/", 1)[-1]).read_text(
                             encoding="utf-8") if (tmp_path / path.rsplit("/", 1)[-1]).is_file()
                         else "")


def running_row(name="e_both_s0", *, expect_min=300.0, status="running"):
    data = row(f"dense-{name}", name=name, status=status, family="default")
    data = {**data, "started_at": 0.0, "expect_min": expect_min,
            "expect": "eval qf on 1e4"}
    queue.write_row(data)
    return data


def step_line(step, loss="2.1"):
    return f"step {step} loss {loss} gold_in_band 98 masked 1 step_s 55.79 peak 22.8 GB t=1s"


def test_checkpoint_records_a_would_checkpoint_at_a_quarter_in_shadow_mode(tmp_path):
    cfg = checkpoint_config(tmp_path)
    running_row()
    (tmp_path / "e_both_s0.log").write_text(
        "\n".join(step_line(step) for step in (10, 200, 400)) + "\n", encoding="utf-8")
    inst = make_checkpoint(cfg, tmp_path)
    inst.tick()
    logged = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert len(logged) == 1
    assert logged[0]["job"] == "dense-e_both_s0" and logged[0]["reason"] == "pace"
    assert logged[0]["percent"] == pytest.approx(26.666, rel=1e-3)
    assert logged[0]["percent_source"] == "steps"
    inst.tick()
    assert len([line for line in log_rows() if line["action"] == "would_progress_check"]) == 1


def test_checkpoint_observe_mode_sends_a_real_progress_check_wake(tmp_path):
    cfg = checkpoint_config(tmp_path)
    running_row(expect_min=300.0)
    (tmp_path / "e_both_s0.log").write_text(
        "\n".join(step_line(step) for step in (10, 200, 400)) + "\n", encoding="utf-8")
    emitted: list[dict] = []
    inst = make_checkpoint(cfg, tmp_path, mode="observe", emitted=emitted)
    assert inst.shadow is True and inst.mode == "observe"  # still never dispatches
    inst.tick()
    events = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(events) == 1
    event = events[0]
    assert event["label"] == "progress_check" and event["job"] == "e_both_s0"
    assert event["job_name"] == "e_both_s0"
    assert event["digest"].startswith("[wakey] progress_check e_both_s0:")
    assert "step: 400.0" in event["digest"] and "job: e_both_s0" in event["digest"]
    assert [line for line in log_rows() if line["action"] == "would_progress_check"] == []
    logged = [line for line in log_rows() if line["action"] == "progress_check"]
    assert len(logged) == 1 and logged[0]["job"] == "dense-e_both_s0"
    assert logged[0]["reason"] == "pace"
    inst.tick()
    assert len([event for event in emitted if event.get("rule") == "progress_check"]) == 1


def test_checkpoint_digest_uses_wakey_loss_when_the_trainer_prints_both_lines(tmp_path):
    cfg = checkpoint_config(tmp_path)
    cfg["families"]["default"]["progress_check_at"] = 0.10
    running_row(expect_min=300.0)
    (tmp_path / "e_both_s0.log").write_text(
        "step 150 loss 2.85574 gold_in_band 98 masked 1 step_s 23.86 peak 22.8 GB t=4120s\n"
        "WAKEY step=150 total=1500 loss=2.93474287447\n", encoding="utf-8")
    emitted: list[dict] = []
    make_checkpoint(cfg, tmp_path, mode="observe", emitted=emitted).tick()
    events = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(events) == 1
    evidence = events[0]["evidence"]
    assert evidence["step"] == 150.0 and evidence["total_steps"] == 1500.0
    assert evidence["loss_first"] == pytest.approx(2.93474287447)
    assert evidence["loss"] == pytest.approx(2.93474287447)
    assert evidence["loss_min"] == pytest.approx(2.93474287447)
    assert evidence["loss_trend"] == "unknown"
    assert evidence["step_s"] == pytest.approx(23.86)
    assert evidence["eta_s"] == pytest.approx((1500 - 150) * 23.86)
    assert evidence["peak"] == pytest.approx(22.8)
    assert events[0]["label"] == "progress_check"
    assert events[0]["digest"].startswith(
        "[wakey] progress_check e_both_s0: 10% (150/1500 steps), loss 2.93474287447")
    assert "2.85574" not in events[0]["digest"]
    assert "train ETA" in events[0]["digest"]


def test_checkpoint_wakes_at_once_when_the_loss_is_nan(tmp_path):
    cfg = checkpoint_config(tmp_path)
    running_row()
    (tmp_path / "e_both_s0.log").write_text(step_line(5, "nan") + "\n", encoding="utf-8")
    emitted: list[dict] = []
    inst = make_checkpoint(cfg, tmp_path, shadow=False, emitted=emitted)
    inst.tick()
    events = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(events) == 1
    assert events[0]["label"] == "nan_loss"
    assert events[0]["job_name"] == "e_both_s0"
    assert events[0]["job"] == "e_both_s0"
    assert events[0]["digest"].startswith("[wakey] nan_loss e_both_s0 at step 5.0:")
    assert events[0]["evidence"]["expect"] == "eval qf on 1e4"
    from wakey import digest
    head = digest.render_monitor_event({**events[0], "project": "dense"}).splitlines()[0]
    assert head == "[wakey] nan_loss e_both_s0 at step 5.0: loss is nan"


def test_checkpoint_skips_smoke_jobs_and_positive_short_expectations_are_not_dropped(tmp_path):
    cfg = checkpoint_config(tmp_path)
    running_row("smoke_x", expect_min=300.0)
    running_row("e_both_s1", expect_min=30.0)
    running_row("e_both_s2", expect_min=0.0)
    for name in ("smoke_x", "e_both_s1"):
        (tmp_path / f"{name}.log").write_text(step_line(1400) + "\n", encoding="utf-8")
    make_checkpoint(cfg, tmp_path).tick()
    logged = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert [(line["job"], line["reason"]) for line in logged] == [
        ("dense-e_both_s1", "pace")]


def test_checkpoint_falls_back_to_the_clock_without_a_progress_regex(tmp_path):
    cfg = checkpoint_config(tmp_path, regex="")
    data = running_row(expect_min=60.0)
    data = {**data, "started_at": daemon._wall_clock() - 1000.0}
    queue.write_row(data)
    make_checkpoint(cfg, tmp_path).tick()
    logged = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert len(logged) == 1
    assert logged[0]["percent_source"] == "clock"
    assert logged[0]["reason"] == "pace"


def test_checkpoint_fires_at_the_family_fraction(tmp_path):
    """`both` checkpoints at 10%, so step 150 of 1500 is the wake, not 375."""
    families = {"default": {"timeout_min": 3300, "output_gb": 40,
                            "progress_regex": STEP_RE, "total_steps": 1500,
                            "checkpoint_at": 0.10},
                "smoke": {"timeout_min": 20, "output_gb": 2}}
    cfg = config(families=families, migration={
        "plan_file": "/runlogs/watcher.plan",
        "status_file": "/runlogs/queue_status.tsv",
        "job_log_glob": "/runlogs/jobs/{job}.log"})
    running_row("e_both_s0", expect_min=1633.0)
    (tmp_path / "e_both_s0.log").write_text(
        "\n".join(step_line(step) for step in (10, 150, 151)) + "\n", encoding="utf-8")
    emitted: list[dict] = []
    make_checkpoint(cfg, tmp_path, shadow=False, emitted=emitted).tick()
    events = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(events) == 1
    assert events[0]["evidence"]["percent"] == pytest.approx(10.07, rel=1e-3)
    assert events[0]["evidence"]["step"] == 151.0
    assert events[0]["job"] == "e_both_s0" and events[0]["job_name"] == "e_both_s0"
    assert events[0]["digest"].startswith("[wakey] progress_check e_both_s0:")
    assert "job: e_both_s0" in events[0]["digest"]


def test_an_adopted_job_takes_its_family_from_its_name():
    families = {"qf": {"timeout_min": 120, "output_gb": 10},
                "both": {"timeout_min": 3300, "output_gb": 40, "expect_min": 1600.0},
                "smoke": {"timeout_min": 20, "output_gb": 2}}
    cfg = config(families=families, default_family="qf",
                 family_match=[{"pattern": "^e_both_", "family": "both"}])
    docker = FakeDocker()
    docker.names = ["da_e_both_s0"]
    docker.inspect = {"da_e_both_s0": inspect_line(running=True)}
    make(cfg, docker=docker).tick()
    rows = queue.all_rows("dense")
    assert len(rows) == 1
    assert rows[0]["family"] == "both"
    assert rows[0]["expect_min"] == 1600.0
    assert [line for line in log_rows() if line["action"] == "family-default"] == []


def test_an_adopted_job_without_a_name_match_falls_back_to_the_default_once():
    families = {"qf": {"timeout_min": 120, "output_gb": 10},
                "both": {"timeout_min": 3300, "output_gb": 40},
                "smoke": {"timeout_min": 20, "output_gb": 2}}
    cfg = config(families=families, default_family="qf",
                 family_match=[{"pattern": "^e_both_", "family": "both"}])
    docker = FakeDocker()
    docker.names = ["da_unknown_job"]
    docker.inspect = {"da_unknown_job": inspect_line(running=True)}
    inst = make(cfg, docker=docker)
    inst.tick()
    inst.tick()
    rows = queue.all_rows("dense")
    assert rows[0]["family"] == "qf"
    logged = [line for line in log_rows() if line["action"] == "family-default"]
    assert len(logged) == 1
    assert logged[0]["job"] == "unknown_job" and logged[0]["family"] == "qf"


def test_an_old_terminal_row_is_not_reopened_when_a_new_run_reuses_its_name():
    """A legacy id-less terminal row is history; the observed run gets a new row."""
    families = {"qf": {"timeout_min": 120, "output_gb": 10},
                "both": {"timeout_min": 3300, "output_gb": 40, "expect_min": 1633.0},
                "smoke": {"timeout_min": 20, "output_gb": 2}}
    cfg = config(families=families, default_family="qf",
                 family_match=[{"pattern": "^e_both_", "family": "both"}])
    stale = row("dense-e_both_s0", name="e_both_s0", status="failed", family="default")
    docker = FakeDocker()
    docker.names = ["da_e_both_s0"]
    docker.inspect = {"da_e_both_s0": inspect_line(running=True)}
    make(cfg, docker=docker).tick()
    rows = queue.all_rows("dense")
    old = next(row for row in rows if row["job_id"] == stale["job_id"])
    new = next(row for row in rows if row["job_id"] != stale["job_id"])
    assert old["status"] == "failed" and old["family"] == "default"
    assert new["status"] == "running"
    assert new["family"] == "both" and new["expect_min"] == 1633.0


# -- the 2026-12-14 02:34 window: plan order, not the alphabet --------------

PLAN_0234 = [
    "q256_romqa_3e4_002_s1", "q256_romqa_3e4_002_s2",
    "q256_romqa_3e4_005_s1", "q256_romqa_3e4_005_s2",
    "q256_romqa_1e4_005_s1", "q256_romqa_1e4_005_s2",
    "q256_e5ls_shared_s1", "q256_e5ls_shared_s2",
    "q256_qw_shared_s1", "q256_qw_shared_s2",
]
PLAN_PATH = "/runlogs/watcher.plan"


def _replay(plan: list[str], cards: FakeShell | None = None) -> daemon.Daemon:
    text = "# plan\n" + "\n".join(plan) + "\n"
    return make(config(), cards or free_cards(), texts={PLAN_PATH: text})


def test_replay_scan_six_picks_the_first_four_plan_rows_not_the_alphabet():
    """02:35:16Z: the watcher was about to start the four 3e-4 jobs on cards 0-3."""
    inst = _replay(PLAN_0234)
    inst.tick()  # scan 1: the free-card rule still needs a second poll
    decisions = [item for item in inst.tick() if item["action"] == "launch"]

    assert [item["job"] for item in decisions] == [
        "dense-shadow-" + name for name in PLAN_0234[:4]]
    assert [item["rank"] for item in decisions] == [1, 2, 3, 4]
    logged = [entry for entry in log_rows() if entry["action"] == "would_launch"]
    assert [entry["job"] for entry in logged] == [item["job"] for item in decisions]
    assert [entry["rank"] for entry in logged] == [1, 2, 3, 4]
    assert logged[0]["cards"] == [0, 1, 2, 3]
    # the rows the watcher was not about to start wait, they never take a slot
    assert len(logged) == 4
    waited = {entry["job"] for entry in log_rows()
              if entry["action"] == "would_wait" and entry["reason"] == "shadow"}
    assert waited - {entry["job"] for entry in logged} == {
        "dense-shadow-" + name for name in PLAN_0234[4:]}


def test_reordering_the_plan_reorders_the_next_scan():
    inst = _replay(PLAN_0234)
    inst.tick()
    inst.tick()
    flipped = list(reversed(PLAN_0234))
    again = _replay(flipped)
    again.tick()
    decisions = [item["job"] for item in again.tick() if item["action"] == "launch"]
    assert decisions == ["dense-shadow-" + name for name in flipped[:4]]


def test_a_row_that_left_the_plan_is_pruned_on_the_next_scan():
    inst = _replay(["keep_a", "drop_b", "keep_c"])
    inst.tick()
    assert {row["name"] for row in queue.all_rows("dense")} == {"keep_a", "drop_b", "keep_c"}

    later = _replay(["keep_a", "keep_c"])
    later.tick()
    assert {row["name"] for row in queue.all_rows("dense")} == {"keep_a", "keep_c"}
    pruned = [entry for entry in log_rows() if entry["action"] == "shadow-prune"]
    assert [entry["job"] for entry in pruned] == ["dense-shadow-drop_b"]
    # the pruned row is archived, not deleted
    archive = queue.queue_root("dense") / "archive"
    assert any(archive.rglob("dense-shadow-drop_b.json"))


def test_remote_daemon_stop_does_not_need_a_project(monkeypatch, capsys):
    """The stop flag names the daemon id; the project is not part of that call."""
    seen = {}

    def fake_stop(remote: str, job_id: str) -> str:
        seen["remote"] = remote
        seen["job"] = job_id
        return f"/wakey/state/jobs/{job_id}/STOP"

    monkeypatch.setattr(remote_mod, "stop_daemon", fake_stop)
    assert cli.cmd_remote(["daemon", "lab", "--stop", "d20261214-113013-8426"]) == 0
    assert seen == {"remote": "lab", "job": "d20261214-113013-8426"}
    assert "STOP" in capsys.readouterr().out


# -- phase 3b: the smoke-only dispatch path ----------------------------------

def launch_of(inst: daemon.Daemon, job_id: str) -> bool:
    """Call _launch for one row as the dispatcher would, after the mirror."""
    item = next(row for row in queue.all_rows("dense") if row["job_id"] == job_id)
    return inst._launch(item, 1_790_000_000.0)


def test_smoke_only_launches_a_smoke_row_with_the_forced_limits():
    queue_row("smoke_c", submitted_at="2026-12-14T03:00:00Z")
    shell = SmokeShell()
    inst = make(config(), cards=shell, mode="smoke-only")
    decisions = inst.tick()
    assert [item["action"] for item in decisions] == ["launch"]
    runs = [call for call in shell.calls if call.startswith("docker run")]
    assert len(runs) == 1
    parts = shlex.split(runs[0])
    assert "--gpus" not in parts
    assert parts[parts.index("--name") + 1] == "da_smoke_c"
    assert parts[parts.index("--cpus") + 1] == "1"
    assert parts[parts.index("--memory") + 1] == "512m"
    assert parts[parts.index("-w") + 1] == "/tmp"
    assert "--pull=never" in parts
    assert "wakey.owner=michael" in parts
    saved = queue.all_rows("dense")[0]
    assert saved["status"] == "running"
    assert saved["container"] == "da_smoke_c"
    assert saved["launched"] is True
    assert "launch" in log_actions()


def smoke_daemon_with_events(shell: SmokeShell) -> tuple[daemon.Daemon, list[dict]]:
    events: list[dict] = []
    inst = daemon.Daemon("dense", config(), {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    return inst, events


def test_missing_command_closes_launch_failed_and_wakes_once_without_retry():
    item = queue_row("smoke_missing", submitted_at="2026-12-28T08:00:00Z")
    shell = LaunchFailureShell("missing_command")
    inst, events = smoke_daemon_with_events(shell)
    assert inst._launch(item, 1_790_000_000.0) is None
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "launch_failed"
    assert saved["launch_exit_code"] == 127
    assert "python3" in saved["launch_error"]
    assert saved["launch_cleanup"] == "removed"
    assert saved["launched"] is False and "started_at" not in saved
    assert shell.removed == ["da_smoke_missing"]
    assert [event["rule"] for event in events] == ["launch_failed"]
    event = events[0]
    assert event["label"] == "launch_failed"
    assert event["job_name"] == "smoke_missing"
    assert event["digest"].startswith("[wakey] launch_failed da_smoke_missing:")
    assert "python3" in event["digest"] and "executable file not found" in event["digest"]
    assert event["evidence"]["docker_rc"] == 127
    actions = log_actions()
    assert "launch-failed" in actions and "launch-refused" not in actions

    # The terminal row is never launched again, even when the caller kept its copy.
    assert inst._launch(saved, 1_790_000_010.0) is None
    inst.tick()
    assert len([call for call in shell.calls if call.startswith("docker run")]) == 1
    assert len(events) == 1


def test_missing_image_writes_launch_failed_without_trying_to_remove_anything():
    item = queue_row("smoke_none", submitted_at="2026-12-28T08:00:00Z")
    shell = LaunchFailureShell("missing_image")
    inst, events = smoke_daemon_with_events(shell)
    assert inst._launch(item, 1_790_000_000.0) is None
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "launch_failed"
    assert saved["launch_exit_code"] == 125
    assert saved["launch_cleanup"] == "absent"
    assert "pull access denied" in saved["launch_error"]
    assert shell.removed == []
    assert "remove-refused" not in log_actions()
    assert len(events) == 1 and events[0]["rule"] == "launch_failed"
    assert "pull access denied" in events[0]["digest"]


def test_a_name_reused_after_launch_failure_gets_a_new_row_and_is_not_removed():
    """A failed attempt is history; Docker's next container under the name is new."""
    item = queue_row("smoke_reuse", submitted_at="2026-12-28T08:00:00Z")
    shell = LaunchFailureShell("missing_command")
    first, first_events = smoke_daemon_with_events(shell)
    assert first._launch(item, 1_790_000_000.0) is None
    failed = queue.read_row("dense", item["job_id"])
    name = "da_smoke_reuse"
    assert failed["status"] == "launch_failed"
    assert failed["launched"] is False and failed["launch_cleanup"] == "removed"
    assert failed["container_id"] == "cid-" + name
    assert shell.removed == [name] and name not in shell.containers
    assert [event["rule"] for event in first_events] == ["launch_failed"]

    # A later run uses the now-free name.  It has its own immutable id, even
    # though it is the same user job name that just failed to launch.
    replacement_id = "f" * 64
    docker = FakeDocker()
    docker.names = [name]
    docker.inspect[name] = (
        inspect_line(running=True, started="2026-12-28T08:05:00Z")[:-len("cid-1")]
        + replacement_id)
    second = gap_daemon(docker, [], {STATUS: ""}, lambda: 1_790_000_300.0, "d-reuse-second")
    second._start_meta()
    second.tick()
    rows = queue.all_rows("dense")
    old = next(entry for entry in rows if entry["job_id"] == failed["job_id"])
    new = next(entry for entry in rows if entry["job_id"] != failed["job_id"])
    assert old["status"] == "launch_failed"
    assert old["container_id"] == failed["container_id"]
    assert new["status"] == "running" and new.get("adopted") is True
    assert new["container_id"] == replacement_id and new["container"] == name
    assert new["job_id"] != old["job_id"]

    # Its exit closes only the new row.  The adopted run is never removed and
    # the failed attempt cannot come back or take the new container with it.
    docker.names = []
    docker.inspect[name] = (
        inspect_line(running=False, status="exited", exit_code=0,
                     started="2026-12-28T08:05:00Z", finished="2026-12-28T08:06:00Z")
        [:-len("cid-1")] + replacement_id)
    second.tick()
    after = queue.read_row("dense", new["job_id"])
    assert after["status"] in daemon.TERMINAL and after["exit_code"] == 0
    assert queue.read_row("dense", failed["job_id"])["status"] == "launch_failed"
    assert shell.removed == [name]
    # The single remove is the failed attempt's own cleanup, before reuse.
    assert log_actions().count("remove") == 1 and "remove-refused" not in log_actions()


def test_a_preexisting_name_conflict_is_not_removed():
    item = queue_row("smoke_taken", submitted_at="2026-12-28T08:00:00Z")
    shell = LaunchFailureShell("name_conflict")
    name = "da_smoke_taken"
    original = {"Running": True, "ExitCode": 0}
    shell.containers[name] = original
    shell.owner[name] = "michael"
    shell.labels[name] = {"wakey.owner": "michael", "wakey.project": "dense",
                         "wakey.job": "smoke_taken"}
    inst, events = smoke_daemon_with_events(shell)
    assert inst._launch(item, 1_790_000_000.0) is None
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "launch_failed"
    assert saved["launch_cleanup"] == "preexisting"
    assert "already in use" in saved["launch_error"]
    assert shell.containers[name] is original and shell.removed == []
    assert events[0]["evidence"]["preexisting"] is True


def test_failed_launch_does_not_remove_a_container_whose_labels_do_not_match():
    item = queue_row("smoke_foreign", submitted_at="2026-12-28T08:00:00Z")
    shell = LaunchFailureShell("wrong_owner")
    inst, events = smoke_daemon_with_events(shell)
    assert inst._launch(item, 1_790_000_000.0) is None
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "launch_failed"
    assert saved["launch_cleanup"] == "refused"
    assert "da_smoke_foreign" in shell.containers and shell.removed == []
    assert "remove-refused" in log_actions()
    assert len(events) == 1 and events[0]["rule"] == "launch_failed"


def test_a_dependent_of_a_launch_failed_row_never_starts():
    item = queue_row("smoke_bad", submitted_at="2026-12-28T08:00:00Z")
    dependent = queue_row("smoke_after", submitted_at="2026-12-28T08:00:01Z")
    dependent["deps"] = [item["job_id"]]
    queue.write_row(dependent)
    shell = LaunchFailureShell("missing_command")
    inst, events = smoke_daemon_with_events(shell)
    first = inst.tick()
    assert [entry["job"] for entry in first if entry["action"] == "launch"] == ["dense-smoke_bad"]
    second = inst.tick()
    assert not [entry for entry in second if entry["action"] == "launch"]
    runs = [call for call in shell.calls if call.startswith("docker run")]
    assert len(runs) == 1 and "da_smoke_bad" in runs[0]
    assert queue.read_row("dense", "dense-smoke_after")["status"] == "ready"
    assert [event["rule"] for event in events] == ["launch_failed"]


def test_smoke_only_refuses_a_row_outside_the_smoke_family():
    queue_row("train_a", submitted_at="2026-12-14T03:00:00Z", family="default")
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-train_a") is None
    assert not [call for call in shell.calls if call.startswith("docker run")]
    refused = [entry for entry in log_rows() if entry["action"] == "launch-refused"]
    assert "is not 'smoke'" in refused[-1]["reason"]


def test_smoke_only_refuses_a_row_that_asks_for_gpus():
    queue_row("smoke_g", submitted_at="2026-12-14T03:00:00Z", gpus=[0])
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-smoke_g") is None
    assert [entry["reason"] for entry in log_rows()
            if entry["action"] == "launch-refused"][-1].startswith("row reserves gpus")


def test_smoke_only_refuses_a_name_without_the_smoke_prefix():
    queue_row("train_x", submitted_at="2026-12-14T03:00:00Z")
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-train_x") is None
    assert "lacks the 'smoke_' prefix" in [entry["reason"] for entry in log_rows()
                                           if entry["action"] == "launch-refused"][-1]


def test_smoke_only_refuses_when_the_owner_label_is_missing(monkeypatch):
    queue_row("smoke_l", submitted_at="2026-12-14T03:00:00Z")
    monkeypatch.setattr(project, "docker_argv",
                        lambda *args, **kwargs: ["run", "-d", "--name", "da_smoke_l"])
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-smoke_l") is None
    assert not [call for call in shell.calls if call.startswith("docker run")]
    assert "lacks the wakey.owner" in [entry["reason"] for entry in log_rows()
                                       if entry["action"] == "launch-refused"][-1]


def test_smoke_only_refuses_when_a_global_stop_exists():
    queue_row("smoke_s", submitted_at="2026-12-14T03:00:00Z")
    stop = state.home() / "STOP"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("stop\n", encoding="utf-8")
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-smoke_s") is None
    assert not [call for call in shell.calls if call.startswith("docker run")]
    assert "STOP" in [entry["reason"] for entry in log_rows()
                      if entry["action"] == "launch-refused"][-1]


def test_smoke_only_refuses_when_the_job_has_a_stop_file():
    queue_row("smoke_j", submitted_at="2026-12-14T03:00:00Z")
    stop = state.job_dir("dense-smoke_j") / "STOP"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("stop\n", encoding="utf-8")
    shell = SmokeShell()
    assert launch_of(make(config(), cards=shell, mode="smoke-only"), "dense-smoke_j") is None
    assert not [call for call in shell.calls if call.startswith("docker run")]


def test_smoke_rows_launch_in_plan_order_one_at_a_time():
    queue_row("smoke_c", submitted_at="2026-12-14T03:00:00Z")
    queue_row("smoke_b", submitted_at="2026-12-14T03:01:00Z")
    queue_row("smoke_a", submitted_at="2026-12-14T03:02:00Z")
    cfg = config(families={"smoke": {"timeout_min": 20, "output_gb": 2,
                                     "max_concurrent": 1}})
    shell = SmokeShell()
    inst = make(cfg, cards=shell, mode="smoke-only")
    first = inst.tick()
    assert [item["job"] for item in first if item["action"] == "launch"] == ["dense-smoke_c"]
    second = inst.tick()
    assert not [item for item in second if item["action"] == "launch"]
    assert any(item["reason"] == "max_concurrent" for item in second)
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 0}
    inst.tick()
    runs = [call for call in shell.calls if call.startswith("docker run")]
    assert "da_smoke_b" in runs[-1]
    assert "da_smoke_b" not in runs[0]


def test_a_finished_smoke_container_is_closed_and_removed():
    queue_row("smoke_c", submitted_at="2026-12-14T03:00:00Z")
    shell = SmokeShell()
    inst = make(config(), cards=shell, mode="smoke-only")
    inst.tick()
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 0}
    inst.tick()
    saved = queue.all_rows("dense")[0]
    assert saved["status"] == "done"
    assert shell.removed == ["da_smoke_c"]
    actions = log_actions()
    assert "remove" in actions
    rm_index = next(index for index, call in enumerate(shell.calls)
                    if call.startswith("docker rm"))
    assert any("wakey.owner" in call for call in shell.calls[:rm_index])


def test_a_container_the_daemon_did_not_launch_is_never_removed_even_if_its_name_matches_an_old_smoke_row():
    """A live terminal row's name is not permission to remove its successor."""
    queue_row("smoke_c", submitted_at="2026-12-14T03:00:00Z")
    shell = SmokeShell()
    inst = make(config(), cards=shell, mode="smoke-only")
    inst.tick()
    old = queue.all_rows("dense")[0]
    name = "da_smoke_c"
    old_id = shell.ids[name]
    assert old["launched"] is True and old["container_id"] == old_id
    assert old["status"] == "running" and name in shell.containers

    # The daemon-launched container vanished outside the daemon.  A person then
    # started a fresh container under the same reusable name.  It even carries
    # the same labels; only the daemon's immutable recorded id proves ownership.
    shell.containers.pop(name)
    shell.ids.pop(name)
    shell._docker(
        f"docker run --name {name} --label wakey.owner=michael "
        "--label wakey.project=dense --label wakey.job=smoke_c busybox")
    replacement = shell.containers[name]
    replacement_id = shell.ids[name]
    assert replacement_id != old_id

    inst._close_launched(1_790_000_060.0)

    rows = {item["job_id"]: item for item in queue.all_rows("dense")}
    assert rows[old["job_id"]]["status"] not in daemon.ACTIVE
    assert rows[old["job_id"]]["container_id"] == old_id
    assert shell.containers[name] is replacement and shell.ids[name] == replacement_id
    assert shell.removed == []
    assert not [call for call in shell.calls if call.startswith("docker rm")]
    assert "remove" not in log_actions()


def test_a_container_with_a_foreign_owner_label_is_not_removed():
    queue_row("smoke_c", submitted_at="2026-12-14T03:00:00Z")
    shell = SmokeShell()
    inst = make(config(), cards=shell, mode="smoke-only")
    inst.tick()
    shell.owner["da_smoke_c"] = "someone-else"
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 0}
    inst.tick()
    assert shell.removed == []
    assert "remove-refused" in log_actions()


def test_smoke_only_leaves_every_gpu_row_as_a_decision():
    command = ["python", "train.py"]
    cfg = with_plan(config(), command, [0], family="default")
    queue_row("gpu_a", submitted_at="2026-12-14T03:00:00Z", family="default",
              gpus=[0], command=command)
    shell = SmokeShell()
    inst = make(cfg, cards=shell, mode="smoke-only")
    inst.tick()  # the first poll counts, the second confirms the free cards
    decisions = inst.tick()
    assert [item["action"] for item in decisions] == ["would_launch"]
    assert decisions[0]["reason"] == "smoke-only"
    assert not [call for call in shell.calls if call.startswith("docker run")]
    assert queue.all_rows("dense")[0]["status"] == "ready"

def test_a_launched_smoke_exit_publishes_one_container_exited(tmp_path):
    """Closing a row the daemon launched must wake: the monitor does not run in 3b."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_c", submitted_at="2026-12-14T04:36:02Z")
    inst._launch(item, 1_790_000_000.0)
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 0}
    inst._close_launched(1_790_000_060.0)
    assert [event["rule"] for event in events] == ["container_exited"]
    event = events[0]
    assert event["label"] == "completed"
    assert event["job_name"] == "smoke_c"
    assert event["digest"].startswith("[wakey] container_exited da_smoke_c exit=0")
    assert event["evidence"]["source"] == "docker inspect"
    assert ["docker", "logs"] in [call.split()[:2] for call in shell.calls]
    assert shell.removed == ["da_smoke_c"]


def _scenario_output(mode: str, *extra: str) -> subprocess.CompletedProcess:
    script = Path(__file__).resolve().parents[1] / "scripts" / "mock_scenarios.py"
    return subprocess.run(
        [sys.executable, str(script), mode, "--steps", "8", "--step-seconds", "0",
         "--linger-seconds", "0", *extra],
        capture_output=True, text=True, timeout=15)


def _launched_exit_for_output(name: str, output: subprocess.CompletedProcess):
    """Close one real launched smoke row with the worker's separate streams."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 10}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row(name, submitted_at="2026-12-14T04:36:02Z")
    item["expect_min"] = 1.0
    queue.write_row(item)
    tick = 1_790_000_000.0
    inst._launch(item, tick)
    container = f"da_{name}"
    shell.containers[container] = {"Running": False, "ExitCode": output.returncode}
    shell.logs[container] = output.stdout
    shell.log_errors[container] = output.stderr
    inst._close_launched(tick + 11.33)
    return item, inst, shell, events


def test_real_mock_exception_uses_stderr_and_is_labelled_and_shown(tmp_path):
    """M03: the real worker prints its traceback on stderr; both channels count."""
    output = _scenario_output("exception")
    assert output.returncode == 1
    assert "RuntimeError: mock_exception" not in output.stdout
    assert "Traceback (most recent call last)" in output.stderr
    assert "RuntimeError: mock_exception: deliberate failure" in output.stderr
    item, _inst, shell, events = _launched_exit_for_output(
        "smoke_exception_real", output)
    event = events[0]
    assert event["label"] == "exception"
    assert event["digest"].startswith(
        "[wakey] container_exited da_smoke_exception_real exit=1 [exception]:")
    assert "RuntimeError: mock_exception: deliberate failure" in event["digest"]
    logs = event["evidence"]
    assert Path(logs["logs_stdout"]).read_text(encoding="utf-8") == output.stdout
    assert Path(logs["logs_stderr"]).read_text(encoding="utf-8") == output.stderr
    assert Path(logs["logs_dir"]) == state.job_dir(item["job_id"]) / "container-logs"
    assert logs["logs_dir"] in event["digest"]
    saved = queue.read_row("dense", item["job_id"])
    assert saved["container_logs"] == {
        key: logs[key] for key in ("logs_dir", "logs_stdout", "logs_stderr")}
    assert shell.removed == ["da_smoke_exception_real"]
    logs_at = next(i for i, call in enumerate(shell.calls) if call.startswith("docker logs"))
    rm_at = next(i for i, call in enumerate(shell.calls) if call.startswith("docker rm"))
    assert logs_at < rm_at


def test_a_long_launched_job_is_archived_and_removed_once_before_its_wake():
    """M07 r3: after two monitor ticks the exit path still saves both logs."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    docker = FakeDocker()
    clock = [1_790_000_000.0]
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 10}, job_id="d-test",
                         runner=docker, shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=lambda: clock[0],
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_long", submitted_at="2026-12-14T04:36:02Z")
    decisions = inst.tick()
    assert [d["action"] for d in decisions if d["job"] == item["job_id"]] == ["launch"]
    name = "da_smoke_long"
    started = clock[0]
    docker.names = [name]
    docker.inspect[name] = inspect_line(running=True, started=monitor.iso_utc(started))

    clock[0] += 10.0
    inst.tick()
    assert inst.monitor.state.running == [name], "the monitor saw the running container"
    assert queue.read_row("dense", item["job_id"])["status"] == "running"

    finished = started + 25.0
    shell.containers[name] = {
        "Running": False, "ExitCode": 7,
        "StartedAt": monitor.iso_utc(started),
        "FinishedAt": monitor.iso_utc(finished),
    }
    shell.logs[name] = "worker stdout\n"
    shell.log_errors[name] = "worker stderr\n"
    docker.names = []
    docker.inspect[name] = inspect_line(
        running=False, exit_code=7, started=monitor.iso_utc(started),
        finished=monitor.iso_utc(finished))
    clock[0] = started + 31.33
    inst.tick()

    exited = [event for event in events if event.get("rule") == "container_exited"]
    assert len(exited) == 1
    event = exited[0]
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "failed" and saved["exit_code"] == 7
    assert saved["duration_s"] == pytest.approx(25.0)
    assert saved["ended_at"] == pytest.approx(finished)
    logs = saved["container_logs"]
    assert Path(logs["logs_stdout"]).read_text(encoding="utf-8") == "worker stdout\n"
    assert Path(logs["logs_stderr"]).read_text(encoding="utf-8") == "worker stderr\n"
    assert event["evidence"]["logs_dir"] == logs["logs_dir"]
    assert event["evidence"]["ended_at"] == pytest.approx(finished)
    assert logs["logs_dir"] in event["digest"]
    assert shell.removed == [name], "the archive path removes the container once"


def test_real_mock_nan_output_is_labeled_nan_loss(tmp_path):
    """M05: a standard WAKEY loss=nan line must not end as unknown_failure."""
    output = _scenario_output("nan")
    assert output.returncode == 2
    assert "WAKEY step=8 total=8 loss=nan" in output.stdout.splitlines()[-1]
    _item, _inst, shell, events = _launched_exit_for_output("smoke_nan_real", output)
    event = events[0]
    assert event["label"] == "nan_loss"
    assert "[nan_loss]" in event["digest"].splitlines()[0]
    assert "loss=nan" in event["digest"]
    assert shell.removed == ["da_smoke_nan_real"]


def test_logs_are_truncated_to_the_newest_capped_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "CONTAINER_LOG_MAX_BYTES", 12)
    out = "OLD-STDOUT-" + "o" * 30 + "TAIL"
    err = "OLD-STDERR-" + "e" * 30 + "TRACE"
    item, _inst, _shell, events = _launched_exit_for_output(
        "smoke_big_logs", subprocess.CompletedProcess([], 3, out, err))
    evidence = events[0]["evidence"]
    assert evidence["logs_truncated"] is True
    assert Path(evidence["logs_stdout"]).read_bytes() == out.encode()[-12:]
    assert Path(evidence["logs_stderr"]).read_bytes() == err.encode()[-12:]
    saved = queue.read_row("dense", item["job_id"])["container_logs"]
    assert saved["logs_truncated"] is True
    assert saved["logs_stdout"] == evidence["logs_stdout"]


def test_a_failed_log_save_never_removes_the_container(tmp_path):
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 10}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_no_archive", submitted_at="2026-12-14T04:36:02Z")
    inst._launch(item, 1_790_000_000.0)
    container = "da_smoke_no_archive"
    shell.containers[container] = {"Running": False, "ExitCode": 2}
    shell.log_failures.add(container)
    inst._close_launched(1_790_000_010.0)
    assert shell.removed == []
    assert queue.read_row("dense", item["job_id"])["status"] == "failed"
    assert len(events) == 1 and events[0]["rule"] == "container_exited"
    assert "logs_error" in events[0]["evidence"]
    assert "log driver unavailable" in events[0]["digest"]
    assert "remove-refused" in log_actions()
    assert not (state.job_dir(item["job_id"]) / "container-logs" / "stdout.log").exists()


def test_launched_too_fast_wake_carries_duration_and_expectation(tmp_path):
    """The real daemon close builds evidence the final digest can warn on."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_fast", submitted_at="2026-12-14T04:36:02Z")
    item["expect_min"] = 30.0
    queue.write_row(item)
    inst._launch(item, 1_790_000_000.0)
    shell.containers["da_smoke_fast"] = {"Running": False, "ExitCode": 0}
    inst._close_launched(1_790_000_060.0)
    assert [event["rule"] for event in events] == ["container_exited"]
    event = events[0]
    assert event["evidence"]["duration_s"] == pytest.approx(60.0)
    assert event["evidence"]["expect_min"] == pytest.approx(30.0)
    assert "[wakey] finished in 1 min, expected ~30 min" in event["digest"]


def test_a_one_second_launched_job_seen_at_poll_ten_keeps_docker_duration(tmp_path):
    """M02: the row, event and digest use the container's clocks, not the 10 s tick."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 10}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_one_second", submitted_at="2026-12-14T04:36:02Z")
    item["expect_min"] = 1.0
    queue.write_row(item)
    tick = 1_790_000_000.0
    inst._launch(item, tick)
    shell.containers["da_smoke_one_second"] = {
        "Running": False, "ExitCode": 0,
        "StartedAt": monitor.iso_utc(tick),
        "FinishedAt": monitor.iso_utc(tick + 1.0),
    }
    inst._close_launched(tick + 11.33)
    saved = queue.read_row("dense", item["job_id"])
    event = events[0]
    assert saved["duration_s"] == pytest.approx(1.0)
    assert saved["ended_at"] == pytest.approx(tick + 1.0)
    assert event["evidence"]["duration_s"] == saved["duration_s"]
    assert "[wakey] finished in 0 min, expected ~1 min" in event["digest"]


def test_launched_container_gone_uses_die_event_time_for_duration(tmp_path):
    """A --rm smoke container still has its real elapsed time from the die event."""
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 10}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_removed", submitted_at="2026-12-14T04:36:02Z")
    item["expect_min"] = 1.0
    queue.write_row(item)
    tick = 1_790_000_000.0
    inst._launch(item, tick)
    shell.containers.pop("da_smoke_removed")
    cid = shell.ids["da_smoke_removed"]
    inst.state.die[f"id:{cid}"] = {
        "exit": 0, "at": tick + 1.25, "id": cid, "name": "da_smoke_removed"}
    inst._close_launched(tick + 11.33)
    saved = queue.read_row("dense", item["job_id"])
    event = events[0]
    assert saved["duration_s"] == pytest.approx(1.25)
    assert saved["ended_at"] == pytest.approx(tick + 1.25)
    assert event["evidence"]["duration_s"] == saved["duration_s"]
    assert event["source"].startswith("docker events die")
    assert "[wakey] finished in 0 min, expected ~1 min" in event["digest"]


def test_die_state_records_the_event_time_not_the_poll(tmp_path):
    docker = FakeDocker()
    inst = make(config(), docker=docker)
    event_time = 1_790_000_001
    docker.die_events = [f"{event_time}|da_smoke_die|0|abcdef123456"]
    inst._read_die_events(1_790_000_011.0)
    recorded = inst.state.die["id:abcdef123456"]
    assert recorded["exit"] == 0
    assert recorded["at"] == pytest.approx(float(event_time))
    assert recorded["id"] == "abcdef123456"


def test_tsv_fallback_duration_is_not_the_tick_elapsed():
    """A watcher's status table already carries the real wall time."""
    inst = make(config())
    table = {"job": {"job": "job", "exit": "0", "state": "done",
                     "duration_s": "60"}}
    exit_code, state_text, _source, duration, ended_at = inst._exit_info(
        "da_job", "job", table, None, started_at=1_790_000_000.0,
        now=1_790_000_600.0)
    assert exit_code == 0 and state_text == "done"
    assert duration == pytest.approx(60.0)
    assert ended_at == pytest.approx(1_790_000_600.0)


def test_adopted_too_fast_wake_carries_duration_and_expectation(tmp_path):
    """An adopted container is reported by the daemon monitor to the same digest."""
    families = {"smoke": {"timeout_min": 20, "output_gb": 2},
                "mock": {"timeout_min": 20, "output_gb": 2, "expect_min": 30.0}}
    cfg = config(families=families, default_family="mock",
                 family_match=[{"pattern": "^mock_fast$", "family": "mock"}])
    events: list[dict] = []
    docker = FakeDocker()
    docker.names = ["da_mock_fast"]
    docker.inspect["da_mock_fast"] = inspect_line(
        running=True, started="2026-12-14T04:00:00.000000000Z")
    rules = project.monitor_rules(cfg)
    inst = daemon.Daemon("dense", cfg, rules, job_id="d-test",
                         runner=docker, shell=free_cards(), read_text=lambda path: None,
                         emit=events.append, clock=lambda: 1_797_000_000.0,
                         sleep=lambda seconds: None, mode="shadow")
    inst.tick()
    docker.names = []
    docker.inspect["da_mock_fast"] = inspect_line(
        running=False, exit_code=0, started="2026-12-14T04:00:00.000000000Z",
        finished="2026-12-14T04:01:00.000000000Z")
    inst.tick()
    exited = [event for event in events if event.get("rule") == "container_exited"]
    assert len(exited) == 1
    event = exited[0]
    assert event["evidence"]["duration_s"] == pytest.approx(60.0)
    assert event["evidence"]["expect_min"] == pytest.approx(30.0)
    assert "[wakey] finished in 1 min, expected ~30 min" in event["digest"]
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert row_after["duration_s"] == pytest.approx(60.0)


def test_an_adopted_existing_row_records_the_container_start_not_the_poll():
    """M06: a queued row first seen running must use Docker's StartedAt."""
    families = {"smoke": {"timeout_min": 20, "output_gb": 2},
                "mock": {"timeout_min": 20, "output_gb": 2, "expect_min": 2.0}}
    cfg = config(families=families, default_family="mock",
                 family_match=[{"pattern": "^mock_fast$", "family": "mock"}])
    item = queue_row("mock_fast", submitted_at="2026-12-29T00:00:00Z")
    docker = FakeDocker()
    docker.names = ["da_mock_fast"]
    started = "2026-12-29T00:00:00.000000000Z"
    docker.inspect["da_mock_fast"] = inspect_line(running=True, started=started)
    observed = monitor.parse_started_at(started) + 10.0
    inst = daemon.Daemon("dense", cfg, project.monitor_rules(cfg), job_id="d-test",
                         runner=docker, shell=free_cards(), read_text=lambda path: None,
                         emit=lambda event: None, clock=lambda: observed,
                         sleep=lambda seconds: None, mode="shadow")
    inst.tick()
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "running" and saved["adopted"] is True
    assert saved["started_at"] == pytest.approx(monitor.parse_started_at(started))


def test_smoke_launch_applies_mount_guard_with_the_real_wakey_dir(tmp_path, monkeypatch):
    cfg = config()
    shell = SmokeShell()
    seen: list[str] = []
    original = project.docker_argv

    def spy(*args, **kwargs):
        seen.append(args[4])
        return original(*args, **kwargs)

    monkeypatch.setattr(project, "docker_argv", spy)
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=lambda event: None, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_guard", submitted_at="2026-12-14T04:36:02Z")
    assert inst._launch(item, 1_790_000_000.0) is not None
    assert seen == [state.home().as_posix()]


def test_a_launched_smoke_oom_is_labelled_from_docker_state(tmp_path):
    cfg = config()
    events: list[dict] = []
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=events.append, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_c", submitted_at="2026-12-14T04:36:02Z")
    inst._launch(item, 1_790_000_000.0)
    shell.containers["da_smoke_c"] = {
        "Running": False, "ExitCode": 137, "OOMKilled": True,
    }
    inst._close_launched(1_790_000_060.0)
    exited = [event for event in events if event.get("rule") == "container_exited"]
    assert len(exited) == 1
    assert exited[0]["label"] == "oom_killed"
    assert "[oom_killed]:" in exited[0]["digest"].splitlines()[0]
    assert queue.read_row("dense", item["job_id"])["status"] == "failed"


def test_closing_a_row_stores_the_exit_code_and_the_wall_time(tmp_path):
    """After the container is removed the row is the only record of the outcome."""
    cfg = config()
    shell = SmokeShell()
    inst = daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id="d-test",
                         runner=FakeDocker(), shell=shell, read_text=lambda path: None,
                         emit=lambda event: None, clock=daemon._wall_clock,
                         sleep=lambda seconds: None, mode="smoke-only")
    item = queue_row("smoke_c", submitted_at="2026-12-14T04:36:02Z")
    inst._launch(item, 1_790_000_000.0)
    shell.containers["da_smoke_c"] = {"Running": False, "ExitCode": 7}
    inst._close_launched(1_790_000_060.5)
    row = queue.read_row("dense", item["job_id"])
    assert row["status"] == "failed"
    assert row["exit_code"] == 7
    assert row["duration_s"] == 60.5


def test_a_family_with_checkpoint_off_never_wakes_at_a_fraction(tmp_path):
    """checkpoint_at 0 = no progress line to wake at: only container_exited wakes."""
    cfg = checkpoint_config(tmp_path)
    cfg["families"]["default"]["progress_check_at"] = 0.0
    running_row()
    (tmp_path / "e_both_s0.log").write_text(
        "\n".join(step_line(step) for step in (10, 200, 400)) + "\n", encoding="utf-8")
    emitted = []
    inst = make_checkpoint(cfg, tmp_path, emitted=emitted)
    inst.tick()
    assert emitted == []
    assert [line for line in log_rows() if line["action"] == "would_progress_check"] == []


# -- v8: container stdout, docker events, two watchers, shared episodes ------

ES750C_HEADER = ("G296_START tag=es750c_s0 arm=both steps=1500 stop_at=750 "
                 "save_at=375,750 seed=0")
ES750C_STEP = ("step {step} loss {loss} gold_in_band 112 masked 14 "
               "step_s 17.26 peak 19.9 GB t=520s")


def es750c_config(**patch):
    families = {"default": {"timeout_min": 60, "output_gb": 5},
                "es750c": {"timeout_min": 1440, "output_gb": 40, "gpus": [0, 1],
                           "progress_regex": STEP_RE, "total_steps": 750,
                           "checkpoint_at": 0.10, "expect_min": 720}}
    migration = {"plan_file": "/runlogs/watcher.plan",
                 "status_file": "/runlogs/queue_status.tsv"}
    return config(families=families, migration=migration,
                  family_match=[{"pattern": "^es750c_", "family": "es750c"}], **patch)


def test_progress_falls_back_to_container_stdout_for_an_adopted_job():
    """es750c was started outside the watcher: progress only in docker logs."""
    cfg = es750c_config()
    docker = FakeDocker()
    docker.names = ["da_es750c_s0"]
    docker.inspect = {"da_es750c_s0": inspect_line(running=True)}
    docker.logs["da_es750c_s0"] = "\n".join([
        "2026-12-14T07:00:00.000000000Z " + ES750C_HEADER,
        "2026-12-14T07:05:00.000000000Z " + ES750C_STEP.format(step=20, loss="3.60"),
        "2026-12-14T08:10:00.000000000Z " + ES750C_STEP.format(step=240, loss="2.90"),
    ])
    inst = make(cfg, docker=docker)
    inst.tick()
    logged = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert len(logged) == 1, logged
    row_after = queue.all_rows("dense")[0]
    assert logged[0]["job"] == row_after["job_id"]
    assert row_after["container_id"] == "cid-da_es750c_s0"
    assert logged[0]["percent"] == pytest.approx(32.0, rel=1e-3)
    assert logged[0]["percent_source"] == "steps"
    assert row_after["family"] == "es750c"


def test_exit_code_comes_from_docker_events_for_a_removed_container():
    """--rm removes the container before inspect: the die event still has the code."""
    docker = FakeDocker()
    docker.names = ["da_es750c_s0"]
    docker.inspect = {"da_es750c_s0": inspect_line(running=True)}
    inst = make(es750c_config(), docker=docker)
    sent: list[dict] = []
    inst.monitor.emit = sent.append
    inst.tick()
    old_cid = queue.all_rows("dense")[0]["container_id"]
    docker.names = []
    docker.inspect = {}
    docker.die_events = [f"1797229000|da_es750c_s0|0|{old_cid}"]
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert row_after["exit_code"] == 0
    assert "docker events" in row_after["reason"]
    exits = [event for event in sent if event.get("rule") == "container_exited"]
    assert exits, "the wake event must carry the exit code too"
    assert exits[0]["label"] == "completed"
    assert exits[0]["evidence"]["exit_code"] == 0
    assert "unknown_failure" not in exits[0]["digest"]


def test_a_vanished_container_with_no_source_closes_unknown_and_wakes_unknown():
    """es750c_s0/s2 (2026-12-14): nothing recorded how it ended, so not a failure."""
    docker = FakeDocker()
    docker.names = ["da_es750c_s1"]
    docker.inspect = {"da_es750c_s1": inspect_line(running=True)}
    inst = make(es750c_config(), docker=docker)
    sent: list[dict] = []
    inst.monitor.emit = sent.append
    inst.tick()
    docker.names = []
    docker.inspect = {}
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "unknown"
    exits = [event for event in sent if event.get("rule") == "container_exited"]
    assert exits
    assert exits[0]["label"] == "unknown"
    assert "unknown_failure" not in exits[0]["digest"]


def test_two_watchers_status_tables_are_merged():
    """The es750c watcher keeps its own TSV: a row closed there still closes."""
    cfg = config(migration={
        "plan_file": "/runlogs/watcher.plan",
        "status_file": "/runlogs/queue_status.tsv",
        "job_log_glob": "/runlogs/jobs/{job}.log",
        "watchers": [
            {"name": "main", "status_file": "/runlogs/queue_status.tsv",
             "job_log_glob": "/runlogs/jobs/{job}.log"},
            {"name": "es750c", "status_file": "/runlogs_es750c/queue_status.tsv",
             "job_log_glob": "/runlogs_es750c/jobs/{job}.log"},
        ],
    })
    existing = row("dense-es750c_grid", name="es750c_grid", status="running")
    existing.update({"adopted": True, "container": "da_es750c_grid"})
    queue.write_row(existing)
    texts = {"/runlogs_es750c/queue_status.tsv": (
        "job\tstate\texit_code\ttime_utc\n"
        "es750c_grid\tdone\t0\t2026-12-14T08:00:00Z\n")}
    inst = make(cfg, texts=texts)
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert "status_file" in row_after["reason"]


def test_a_restart_does_not_repeat_a_checkpoint(tmp_path):
    """checkpointed lives in the project episodes file, not the daemon state."""
    cfg = checkpoint_config(tmp_path)
    running_row()
    (tmp_path / "e_both_s0.log").write_text(
        "\n".join(step_line(step) for step in (10, 400)) + "\n", encoding="utf-8")

    def build(job_id):
        return daemon.Daemon("dense", cfg, {"rules": {}, "poll": 60}, job_id=job_id,
                             mode="shadow", runner=FakeDocker(), shell=free_cards(),
                             read_text=lambda path: None,
                             emit=lambda event: None, clock=daemon._wall_clock,
                             sleep=lambda seconds: None,
                             log_tail=lambda path: (tmp_path / path.rsplit("/", 1)[-1])
                             .read_text(encoding="utf-8")
                             if (tmp_path / path.rsplit("/", 1)[-1]).is_file() else "")

    build("d-first").tick()
    first = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert len(first) == 1
    build("d-second").tick()
    second = [line for line in log_rows() if line["action"] == "would_progress_check"]
    assert len(second) == 1, "a restarted daemon repeated the same checkpoint"


def test_old_checkpoint_state_does_not_block_a_new_runs_progress_check(tmp_path):
    """Checkpoint memory belongs to a run id; a reused display name is a new run."""
    cfg = checkpoint_config(tmp_path)
    cfg["families"]["default"]["expect_min"] = 300.0
    docker = FakeDocker()
    name = "e_both_s0"
    container = "da_" + name
    first_id, second_id = "a" * 64, "b" * 64

    def observed(cid, *, running, started):
        return _one_line_with_id(
            inspect_line(running=running, started=started,
                         status="running" if running else "exited", exit_code=0),
            cid)

    log = tmp_path / f"{name}.log"
    log.write_text("\n".join(step_line(step) for step in (10, 200, 400)) + "\n",
                   encoding="utf-8")
    docker.names = [container]
    docker.inspect[container] = observed(
        first_id, running=True, started="2026-12-11T00:00:00Z")
    emitted: list[dict] = []
    inst = make_checkpoint(cfg, tmp_path, emitted=emitted, mode="observe", docker=docker)
    inst.tick()
    first = queue.all_rows("dense")
    assert len(first) == 1
    first_row = first[0]
    assert first_row["status"] == "running" and first_row["container_id"] == first_id
    checks = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(checks) == 1 and checks[0]["job"] == name
    logged = [line for line in log_rows() if line["action"] == "progress_check"]
    assert len(logged) == 1 and logged[0]["job"] == first_row["job_id"]
    assert first_row["job_id"] in inst._checkpointed()

    # The first run ends; its checkpoint record remains in project memory.
    docker.names = []
    docker.inspect[container] = observed(
        first_id, running=False, started="2026-12-11T00:00:00Z")
    inst.tick()
    assert queue.read_row("dense", first_row["job_id"])["status"] == "done"
    assert first_row["job_id"] in inst._checkpointed()

    # A new container with the same job/display name starts a new run.  Its
    # new immutable id yields a new row id, which has no checkpoint mark yet.
    log.write_text("\n".join(step_line(step) for step in (10, 200, 400)) + "\n",
                   encoding="utf-8")
    docker.names = [container]
    docker.inspect[container] = observed(
        second_id, running=True, started="2026-12-11T00:10:00Z")
    inst.tick()
    rows = {item["container_id"]: item for item in queue.all_rows("dense")}
    assert set(rows) == {first_id, second_id}
    second_row = rows[second_id]
    assert second_row["job_id"] != first_row["job_id"]
    assert second_row["status"] == "running" and second_row["adopted"] is True

    checks = [event for event in emitted if event.get("rule") == "progress_check"]
    assert len(checks) == 2 and checks[1]["job"] == name
    assert checks[1]["evidence"]["job"] == name
    logged = [line for line in log_rows() if line["action"] == "progress_check"]
    assert [line["job"] for line in logged] == [
        first_row["job_id"], second_row["job_id"]]
    assert second_row["job_id"] in inst._checkpointed()
    assert set(inst._checkpointed()) == {
        first_row["job_id"], second_row["job_id"]}


def test_an_adopted_row_records_the_card_and_the_container_start():
    """The es750c report needs the card each container holds, not an empty list."""
    cfg = es750c_config()
    docker = FakeDocker()
    docker.names = ["da_es750c_s2"]
    docker.inspect = {"da_es750c_s2": inspect_line(
        running=True, devices=["2"], started="2026-12-14T06:55:04.303136792Z")}
    inst = make(cfg, docker=docker)
    inst.tick()
    row_after = queue.all_rows("dense")[0]
    assert row_after["gpus"] == [2]
    assert row_after["family"] == "es750c"
    assert row_after["started_at"] == pytest.approx(
        monitor.parse_started_at("2026-12-14T06:55:04.303136792Z"), rel=1e-9)


# -- one resolution for a finished container + correction events (2026-12-15) --

def finish_daemon(cfg, docker, texts, sent, job_id="d-test"):
    def emit(event):
        event.setdefault("seq", 100 + len(sent))
        sent.append(event)
    return daemon.Daemon("dense", cfg, project.monitor_rules(cfg), job_id=job_id,
                         runner=docker, shell=free_cards(),
                         read_text=lambda path: texts.get(path),
                         emit=emit, clock=daemon._wall_clock,
                         sleep=lambda seconds: None)


def status_config(tmp_path):
    """es750c config with a real status table under tmp_path."""
    cfg = es750c_config()
    cfg["migration"] = {"plan_file": "/runlogs/watcher.plan",
                        "status_file": str(tmp_path / "queue_status.tsv")}
    return cfg


def write_status(tmp_path, texts, text):
    path = str(tmp_path / "queue_status.tsv")
    texts[path] = text
    (tmp_path / "queue_status.tsv").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("scenario", ["inspect", "die", "tsv", "nothing"])
def test_row_close_and_monitor_event_agree_on_a_finished_container(scenario, tmp_path):
    cfg = status_config(tmp_path)
    docker = FakeDocker()
    docker.names = ["da_es750c_s0"]
    docker.inspect = {"da_es750c_s0": inspect_line(running=True)}
    texts: dict[str, str] = {}
    sent: list[dict] = []
    inst = finish_daemon(cfg, docker, texts, sent)
    inst.tick()
    docker.names = []
    docker.inspect = {}
    if scenario == "inspect":
        docker.inspect = {"da_es750c_s0": inspect_line(running=False, status="exited",
                                                       exit_code=0)}
    elif scenario == "die":
        docker.die_events = ["1797229000|da_es750c_s0|0"]
    elif scenario == "tsv":
        write_status(tmp_path, texts,
            "time_utc\tjob\texit_code\tduration_s\tstate\n"
            "2026-12-14T13:18:25Z\tes750c_s0\t0\t23003\tdone\n")
    inst.tick()
    events = [e for e in sent if e.get("rule") == "container_exited"]
    assert len(events) == 1
    event = events[0]
    row_after = queue.all_rows("dense")[0]
    assert row_after["exit_code"] == event["evidence"]["exit_code"]
    assert row_after["exit_source"] == event["source"]
    if row_after["status"] == "done":
        assert event["label"] == "completed"
    elif row_after["status"] == "unknown":
        assert event["label"] == "unknown"
    else:
        assert event["label"] not in ("completed", "unknown")


STATUS_DONE_S0 = ("time_utc\tjob\texit_code\tduration_s\tstate\n"
                  "2026-12-14T13:18:25Z\tes750c_s0\t0\t23003\tdone\n")


def _unknown_daemon(tmp_path, sent: list[dict], job_id="d-test"):
    cfg = status_config(tmp_path)
    docker = FakeDocker()
    docker.names = ["da_es750c_s0"]
    docker.inspect = {"da_es750c_s0": inspect_line(running=True)}
    texts: dict[str, str] = {}
    inst = finish_daemon(cfg, docker, texts, sent, job_id=job_id)
    inst.tick()
    docker.names = []
    docker.inspect = {}
    inst.tick()
    return inst, docker, texts, cfg


def _pending() -> list[dict]:
    path = state.pending_unknown_path("dense")
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("pending") or []


def test_a_row_closed_unknown_is_corrected_when_the_status_row_appears(tmp_path):
    sent: list[dict] = []
    inst, docker, texts, cfg = _unknown_daemon(tmp_path, sent)
    unknown = [e for e in sent if e.get("rule") == "container_exited"]
    assert len(unknown) == 1 and unknown[0]["label"] == "unknown"
    seq = unknown[0]["seq"]
    assert queue.all_rows("dense")[0]["status"] == "unknown"
    pending = _pending()
    assert len(pending) == 1 and pending[0]["seq"] == seq

    write_status(tmp_path, texts, STATUS_DONE_S0)
    inst.tick()
    corrections = [e for e in sent if e.get("rule") == "container_exited"
                   and (e.get("evidence") or {}).get("correction")]
    assert len(corrections) == 1
    assert corrections[0]["evidence"]["correction_of"] == seq
    assert corrections[0]["label"] == "completed"
    assert f"correction of #{seq}" in corrections[0]["digest"].splitlines()[0]
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert row_after["exit_code"] == 0
    assert row_after["exit_source"] == "status_file"
    assert _pending() == []
    inst.tick()
    assert len([e for e in sent if e.get("rule") == "container_exited"]) == 2


def test_a_pending_unknown_survives_a_restart_and_is_corrected_once(tmp_path):
    sent: list[dict] = []
    _inst, docker, _texts, cfg = _unknown_daemon(tmp_path, sent, job_id="d-one")
    unknown = [e for e in sent if e.get("rule") == "container_exited"]
    assert len(unknown) == 1
    assert _pending()

    texts = {}
    second: list[dict] = []
    two = finish_daemon(cfg, docker, texts, second, job_id="d-two")
    write_status(tmp_path, texts, STATUS_DONE_S0)
    two.tick()
    exits = [e for e in second if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    assert exits[0]["evidence"]["correction"] is True
    assert exits[0]["evidence"]["correction_of"] == unknown[0]["seq"]
    assert queue.all_rows("dense")[0]["status"] == "done"
    assert _pending() == []

    third: list[dict] = []
    three = finish_daemon(cfg, docker, texts, third, job_id="d-three")
    three.tick()
    assert [e for e in third if e.get("rule") == "container_exited"] == []


def test_a_pending_unknown_is_corrected_from_a_die_event_a_tick_later(tmp_path):
    sent: list[dict] = []
    inst, docker, _texts, _cfg = _unknown_daemon(tmp_path, sent)
    old_cid = queue.all_rows("dense")[0]["container_id"]
    docker.die_events = [f"1797229400|da_es750c_s0|137|{old_cid}"]
    inst.tick()
    corrections = [e for e in sent if (e.get("evidence") or {}).get("correction")]
    assert len(corrections) == 1
    assert corrections[0]["evidence"]["exit_code"] == 137
    assert corrections[0]["label"] == "killed"
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "failed"
    assert row_after["exit_code"] == 137
    assert "docker events" in row_after["exit_source"]


def test_a_correction_never_turns_done_into_failed(tmp_path):
    sent: list[dict] = []
    inst, _docker, texts, _cfg = _unknown_daemon(tmp_path, sent)
    row_now = queue.all_rows("dense")[0]
    row_now["status"] = "done"
    row_now["exit_code"] = 0
    queue.write_row(row_now)
    write_status(tmp_path, texts, (
        "time_utc\tjob\texit_code\tduration_s\tstate\n"
        "2026-12-14T13:28:28Z\tes750c_s0\t1\t10\tfailed\n"))
    inst.tick()
    corrections = [e for e in sent if (e.get("evidence") or {}).get("correction")]
    assert corrections == []
    row_after = queue.all_rows("dense")[0]
    assert row_after["status"] == "done"
    assert row_after["exit_code"] == 0
    assert _pending() == []


def test_a_pending_unknown_expires_silently_after_five_ticks(tmp_path):
    sent: list[dict] = []
    inst, _docker, _texts, _cfg = _unknown_daemon(tmp_path, sent)
    assert len(_pending()) == 1
    for _ in range(5):
        inst.tick()
    assert [e for e in sent if (e.get("evidence") or {}).get("correction")] == []
    assert _pending() == []


# -- one exit, one event: the restart-gap regression matrix ------------------

def _gap_config(tmp_path=None):
    cfg = config()
    if tmp_path is not None:
        # Config validation deliberately requires lab-style POSIX paths.  The
        # test then points the already-normalized runtime dict at its tmp log.
        cfg["migration"]["job_log_glob"] = str(
            tmp_path / "runlogs" / "jobs" / "{job}.log")
    return cfg


def _gap_instance(docker, emitted, clock, job_id, *, shell=None, cfg=None):
    cfg = cfg or _gap_config()
    return daemon.Daemon(
        "dense", cfg, project.monitor_rules(cfg), job_id=job_id,
        runner=docker, shell=shell or free_cards(),
        read_text=lambda path: {}, emit=emitted.append, clock=lambda: clock[0],
        sleep=lambda seconds: None)


def _warm_gap_cursor(docker, clock, *, tag="d-gap-cursor"):
    """Leave a project cursor as the last daemon would before it stopped."""
    first: list[dict] = []
    before = _gap_instance(docker, first, clock, tag)
    before._start_meta()
    before.tick()
    assert [e for e in first if e.get("rule") == "container_exited"] == []
    return before


def _adopt_gap_row(name: str, container: str, started_at: float, cid: str) -> dict:
    item = queue_row(name, submitted_at="2026-12-14T03:00:00Z", status="running")
    item.update({"adopted": True, "container": container,
                 "container_id": cid, "started_at": started_at, "expect_min": 5.0})
    queue.write_row(item)
    return item


def _one_line_with_id(line: str, cid: str) -> str:
    return line.rsplit("|", 1)[0] + "|" + cid


def test_gap_launched_row_uses_inspect_and_logs_once(tmp_path):
    clock = [1_797_000_000.0]
    docker = FakeDocker()
    _warm_gap_cursor(docker, clock)
    started = clock[0] - 20.0
    finished = started + 5.25
    name = "smoke_gap_launched"
    container = "da_" + name
    item = queue_row(name, submitted_at="2026-12-14T03:00:00Z", status="running")
    item.update({"launched": True, "container": container, "started_at": started,
                 "expect_min": 5.0})
    queue.write_row(item)
    shell = SmokeShell()
    shell.owner[container] = "michael"
    shell.ids[container] = "cid-" + container
    item["container_id"] = shell.ids[container]
    queue.write_row(item)
    shell.containers[container] = {
        "Running": False, "ExitCode": 1,
        "StartedAt": monitor.iso_utc(started), "FinishedAt": monitor.iso_utc(finished)}
    shell.logs[container] = "stdout progress\n"
    shell.log_errors[container] = (
        "Traceback (most recent call last):\n"
        "  File \"worker.py\", line 2, in <module>\n"
        "RuntimeError: gap failure\n")
    docker.die_events = [
        f"{int(finished)}|{container}|1|{shell.ids[container]}"]
    clock[0] = finished + 9.0
    emitted: list[dict] = []
    after = _gap_instance(docker, emitted, clock, "d-gap-launched", shell=shell)
    after._start_meta()
    after.tick()

    exits = [e for e in emitted if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    event = exits[0]
    assert event["label"] == "exception"
    assert event["evidence"]["exit_code"] == 1
    assert event["evidence"]["duration_s"] == pytest.approx(5.25)
    assert event["evidence"]["ended_at"] == pytest.approx(finished)
    assert Path(event["evidence"]["logs_stdout"]).read_text(encoding="utf-8") == "stdout progress\n"
    assert Path(event["evidence"]["logs_stderr"]).read_text(encoding="utf-8") == shell.log_errors[container]
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "failed" and saved["exit_code"] == 1
    assert saved["container_logs"]["logs_dir"] == event["evidence"]["logs_dir"]
    assert shell.removed == [container]
    assert len(after.monitor.episodes.data["container_exits"]) == 1


def test_gap_adopted_container_still_present_uses_inspect_and_archives_logs(tmp_path):
    clock = [1_797_010_000.0]
    docker = FakeDocker()
    _warm_gap_cursor(docker, clock)
    started = clock[0] - 30.0
    finished = started + 7.25
    name = "adopted_gap_present"
    container = "da_" + name
    cid = "b" * 64
    item = _adopt_gap_row(name, container, started, cid)
    docker.inspect[container] = _one_line_with_id(inspect_line(
        running=False, status="exited", exit_code=2,
        started=monitor.iso_utc(started), finished=monitor.iso_utc(finished)), cid)
    docker.logs[container] = (
        "Traceback (most recent call last):\n"
        "RuntimeError: adopted gap failure\n")
    docker.die_events = [f"{int(finished)}|{container}|2|{cid}"]
    clock[0] = finished + 10.0
    emitted: list[dict] = []
    after = _gap_instance(docker, emitted, clock, "d-gap-adopted-present",
                          cfg=_gap_config(tmp_path))
    after._start_meta()
    after.tick()

    exits = [e for e in emitted if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    event = exits[0]
    assert event["label"] == "exception"
    assert event["source"] == "docker inspect"
    assert event["evidence"]["duration_s"] == pytest.approx(7.25)
    assert event["evidence"]["ended_at"] == pytest.approx(finished)
    assert Path(event["evidence"]["logs_dir"]) == state.job_dir(item["job_id"]) / "container-logs"
    assert Path(event["evidence"]["logs_stdout"]).read_text(encoding="utf-8") == docker.logs[container]
    assert Path(event["evidence"]["logs_stderr"]).is_file()
    saved = queue.read_row("dense", item["job_id"])
    assert saved["status"] == "failed"
    assert saved["duration_s"] == pytest.approx(7.25)
    assert saved["container_logs"]["logs_dir"] == event["evidence"]["logs_dir"]
    assert cid in after.monitor.episodes.data["container_exits"]


def test_gap_adopted_removed_container_uses_die_and_keeps_job_log_path(tmp_path):
    clock = [1_797_020_000.0]
    cfg = _gap_config(tmp_path)
    docker = FakeDocker()
    _warm_gap_cursor(docker, clock)
    # Docker's die event time is whole seconds; land it exactly on ``finished``.
    started = clock[0] - 30.5
    finished = started + 2.5
    name = "adopted_gap_gone"
    container = "da_" + name
    cid = "c" * 64
    item = _adopt_gap_row(name, container, started, cid)
    job_log = tmp_path / "runlogs" / "jobs" / f"{name}.log"
    job_log.parent.mkdir(parents=True, exist_ok=True)
    job_log.write_text("worker progress\nstill no result\n", encoding="utf-8")
    docker.die_events = [
        f"{int(finished)}|{container}|137|{'c' * 64}"]
    clock[0] = finished + 100.0
    emitted: list[dict] = []
    after = _gap_instance(docker, emitted, clock, "d-gap-adopted-gone", cfg=cfg)
    after._start_meta()
    after.tick()

    exits = [e for e in emitted if e.get("rule") == "container_exited"]
    assert len(exits) == 1
    event = exits[0]
    assert event["label"] == "killed"
    assert event["evidence"]["exit_code"] == 137
    assert event["source"].startswith("docker events die")
    assert event["evidence"]["duration_s"] == pytest.approx(2.5)
    assert event["evidence"]["ended_at"] == pytest.approx(finished)
    assert event["log"] == str(job_log)
    assert "logs_dir" not in event["evidence"]
    assert queue.read_row("dense", item["job_id"])["status"] == "failed"
    assert "c" * 64 in after.monitor.episodes.data["container_exits"]


def test_gap_two_adopted_jobs_each_emit_once_in_the_same_tick(tmp_path):
    clock = [1_797_030_000.0]
    cfg = _gap_config(tmp_path)
    docker = FakeDocker()
    _warm_gap_cursor(docker, clock)
    started = clock[0] - 30.0
    ok_cid, exc_cid = "d" * 64, "e" * 64
    first = _adopt_gap_row("adopted_pair_ok", "da_adopted_pair_ok", started, ok_cid)
    second = _adopt_gap_row("adopted_pair_exc", "da_adopted_pair_exc", started, exc_cid)
    ok_finish, exc_finish = started + 4.5, started + 8.0
    docker.inspect["da_adopted_pair_ok"] = _one_line_with_id(inspect_line(
        running=False, status="exited", exit_code=0, started=monitor.iso_utc(started),
        finished=monitor.iso_utc(ok_finish)), ok_cid)
    docker.inspect["da_adopted_pair_exc"] = _one_line_with_id(inspect_line(
        running=False, status="exited", exit_code=2, started=monitor.iso_utc(started),
        finished=monitor.iso_utc(exc_finish)), exc_cid)
    docker.logs["da_adopted_pair_ok"] = "finished cleanly\n"
    docker.logs["da_adopted_pair_exc"] = (
        "Traceback (most recent call last):\n"
        "ValueError: pair failure\n")
    docker.die_events = [
        f"{int(ok_finish)}|da_adopted_pair_ok|0|{ok_cid}",
        f"{int(exc_finish)}|da_adopted_pair_exc|2|{exc_cid}",
    ]
    clock[0] = exc_finish + 10.0
    emitted: list[dict] = []
    after = _gap_instance(docker, emitted, clock, "d-gap-pair", cfg=cfg)
    after._start_meta()
    after.tick()

    exits = [e for e in emitted if e.get("rule") == "container_exited"]
    assert [e["job"] for e in exits] == ["adopted_pair_ok", "adopted_pair_exc"]
    assert [e["label"] for e in exits] == ["completed", "exception"]
    assert [e["evidence"]["duration_s"] for e in exits] == [
        pytest.approx(4.5), pytest.approx(8.0)]
    assert [e["evidence"]["exit_code"] for e in exits] == [0, 2]
    assert Path(exits[0]["evidence"]["logs_stdout"]).is_file()
    assert Path(exits[1]["evidence"]["logs_stdout"]).is_file()
    assert queue.read_row("dense", first["job_id"])["status"] == "done"
    assert queue.read_row("dense", second["job_id"])["status"] == "failed"
    assert set(after.monitor.episodes.data["container_exits"]) == {ok_cid, exc_cid}


def test_gap_two_restarts_in_a_row_emit_once_by_container_id(tmp_path):
    clock = [1_797_040_000.0]
    docker = FakeDocker()
    _warm_gap_cursor(docker, clock)
    started = clock[0] - 30.0
    finished = started + 6.0
    name = "adopted_two_restarts"
    container = "da_" + name
    cid = "f" * 64
    item = _adopt_gap_row(name, container, started, cid)
    docker.inspect[container] = _one_line_with_id(inspect_line(
        running=False, status="exited", exit_code=1, started=monitor.iso_utc(started),
        finished=monitor.iso_utc(finished)), cid)
    docker.logs[container] = "WAKEY step=8 total=8 loss=nan\n"
    docker.die_events = [f"{int(finished)}|{container}|1|{cid}"]
    clock[0] = finished + 10.0
    first_events: list[dict] = []
    first = _gap_instance(docker, first_events, clock, "d-restart-one",
                          cfg=_gap_config(tmp_path))
    first._start_meta()
    first.tick()
    one = [e for e in first_events if e.get("rule") == "container_exited"]
    assert len(one) == 1 and one[0]["label"] == "nan_loss"
    assert one[0]["evidence"]["duration_s"] == pytest.approx(6.0)

    clock[0] += 20.0
    second_events: list[dict] = []
    second = _gap_instance(docker, second_events, clock, "d-restart-two",
                           cfg=_gap_config(tmp_path))
    second._start_meta()
    second.tick()
    assert [e for e in second_events if e.get("rule") == "container_exited"] == []
    assert list(second.monitor.episodes.data["container_exits"]) == [cid]
    assert second.monitor.episodes.data["container_exits"][cid]["emitted_at"] == pytest.approx(
        finished + 10.0)
    assert queue.read_row("dense", item["job_id"])["status"] == "failed"


def test_a_daemon_restart_during_a_second_run_keeps_only_the_new_run_active():
    """Run one ends, run two reuses the name, and the daemon restarts mid-run."""
    docker = FakeDocker()
    clock = [1_797_050_000.0]
    name = "rerun"
    container = "da_" + name
    first_id, second_id = "1" * 64, "2" * 64

    def inspected(cid, *, running, started, finished="0001-01-01T00:00:00Z"):
        return _one_line_with_id(inspect_line(
            running=running, status="running" if running else "exited",
            exit_code=0, started=started, finished=finished), cid)

    first_start = "2026-12-11T00:00:00.000000000Z"
    second_start = "2026-12-11T00:10:00.000000000Z"
    docker.names = [container]
    docker.inspect[container] = inspected(first_id, running=True, started=first_start)
    before: list[dict] = []
    one = gap_daemon(docker, before, {STATUS: ""}, lambda: clock[0], "d-rerun-one")
    one._start_meta()
    one.tick()
    rows = queue.all_rows("dense")
    assert len(rows) == 1 and rows[0]["container_id"] == first_id
    first_row_id = rows[0]["job_id"]
    assert rows[0]["status"] == "running" and rows[0]["adopted"] is True

    # The first run ends and its row closes.
    clock[0] += 70.0
    docker.names = []
    docker.inspect[container] = inspected(
        first_id, running=False, started=first_start,
        finished="2026-12-11T00:01:00.000000000Z")
    one.tick()
    exits = [event for event in before if event.get("rule") == "container_exited"]
    assert len(exits) == 1 and exits[0]["evidence"]["container_id"] == first_id
    assert queue.read_row("dense", first_row_id)["status"] == "done"

    # A second, different container now uses the same name while the same
    # daemon is still observing.  It gets a new row identified by the new id.
    clock[0] += 60.0
    docker.names = [container]
    docker.inspect[container] = inspected(second_id, running=True, started=second_start)
    one.tick()
    rows = {item["container_id"]: item for item in queue.all_rows("dense")}
    assert set(rows) == {first_id, second_id}
    second_row_id = rows[second_id]["job_id"]
    assert second_row_id != first_row_id
    assert rows[second_id]["status"] == "running" and rows[second_id]["adopted"] is True
    assert rows[first_id]["status"] == "done"

    # A new daemon process starts while the second run is still active.  It
    # must continue that run's row, never reopen the first run or remove it.
    clock[0] += 20.0
    after: list[dict] = []
    two = gap_daemon(docker, after, {STATUS: ""}, lambda: clock[0], "d-rerun-two")
    two._start_meta()
    two.tick()
    rows = {item["container_id"]: item for item in queue.all_rows("dense")}
    assert set(rows) == {first_id, second_id}
    assert rows[first_id]["status"] == "done"
    assert rows[second_id]["job_id"] == second_row_id
    assert rows[second_id]["status"] == "running"
    assert [event for event in after if event.get("rule") == "container_exited"] == []
    assert log_actions().count("remove") == 0

    # Only the second run's exit is reported, exactly once.
    clock[0] += 130.0
    docker.names = []
    docker.inspect[container] = inspected(
        second_id, running=False, started=second_start,
        finished="2026-12-11T00:12:00.000000000Z")
    two.tick()
    exits = [event for event in after if event.get("rule") == "container_exited"]
    assert len(exits) == 1 and exits[0]["evidence"]["container_id"] == second_id
    assert queue.read_row("dense", second_row_id)["status"] == "done"
    assert queue.read_row("dense", first_row_id)["status"] == "done"
    assert log_actions().count("remove") == 0

    # Restarting once more after the second run ended repeats nothing.
    clock[0] += 30.0
    again: list[dict] = []
    three = gap_daemon(docker, again, {STATUS: ""}, lambda: clock[0], "d-rerun-three")
    three._start_meta()
    three.tick()
    assert [event for event in again if event.get("rule") == "container_exited"] == []
    assert len(queue.all_rows("dense")) == 2
