"""Project monitor (server side): queue-empty and stall events for docker jobs.

Read-only by construction, so it is safe on the shared lab machine (AGENTS.md 6):

* ``docker ps`` first, names only; the name regex and exclusions are applied
  locally *before* any other container command runs, and non-matching names are
  never inspected, queried or written to the log.
* ``docker inspect`` only for matching containers, only for the fields needed:
  running state, GPU device requests, ``NVIDIA_VISIBLE_DEVICES``, log path.
* ``docker logs --timestamps --since`` for new-line detection on matching
  containers (a readable log file size is the fallback), ``--tail 20`` only when
  a stall digest is built.
* ``nvidia-smi`` utilization is read only for the GPUs mapped to matching
  containers.

One long-running monitor per project: it records itself in ``jobs/<id>/meta.json``
(kind ``monitor``, pid and start time, refreshed heartbeat) so ``wakey kill`` and
the reaper treat it as ours, and it exits on the ``STOP`` file.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from wakey import events, guard, state
from wakey.util import iso, proc_start, read_json, write_json

DEFAULT_POLL = 60.0
TAIL_LINES = 20


class MonitorError(RuntimeError):
    pass


class MonitorStopped(RuntimeError):
    pass


class Runner:
    """Runs one read-only command; tests replace ``run`` with a fake."""

    def __init__(self, run: Callable[[list[str]], subprocess.CompletedProcess] | None = None):
        self._run = run or self._subprocess

    def run(self, argv: list[str]) -> subprocess.CompletedProcess:
        return self._run(argv)

    @staticmethod
    def _subprocess(argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(argv, capture_output=True, text=True, timeout=60)


def _text(proc: subprocess.CompletedProcess) -> str:
    out = proc.stdout or ""
    err = proc.stderr or ""
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")
    return out + err


# ---------------------------------------------------------------------------
# read-only docker / nvidia-smi probes (the only commands this module runs)
# ---------------------------------------------------------------------------

def container_names(runner: Runner) -> list[str]:
    """Running container names. Names are used locally only; nothing is logged."""
    proc = runner.run(["docker", "ps", "--format", "{{.Names}}"])
    if proc.returncode != 0:
        raise MonitorError(f"docker ps failed: {_text(proc).strip()[-300:]}")
    return [line.strip() for line in _text(proc).splitlines() if line.strip()]


def select_containers(names: list[str], name_regex: str, exclude: list[str]) -> list[str]:
    """Apply the project regex and exclusions before any inspect/log call."""
    pattern = re.compile(name_regex)
    return [name for name in names
            if pattern.search(name) and not any(item and item in name for item in exclude)]


_INSPECT_FORMAT = ("{{.LogPath}}|{{json .State.Running}}|"
                   "{{json .HostConfig.DeviceRequests}}|{{json .Config.Env}}")


def inspect_container(runner: Runner, name: str) -> dict[str, Any]:
    """Only the four fields the monitor needs; matching containers only."""
    proc = runner.run(["docker", "inspect", "-f", _INSPECT_FORMAT, name])
    if proc.returncode != 0:
        raise MonitorError(f"docker inspect {name} failed: {_text(proc).strip()[-300:]}")
    parts = _text(proc).strip().split("|", 3)
    if len(parts) != 4:
        raise MonitorError(f"unexpected docker inspect output for {name}: {_text(proc)[:200]!r}")
    log_path, running_raw, requests_raw, env_raw = parts
    try:
        running = bool(json.loads(running_raw))
    except ValueError:
        running = running_raw.strip().lower() == "true"
    try:
        requests = json.loads(requests_raw) or []
    except ValueError:
        requests = []
    try:
        env = json.loads(env_raw) or []
    except ValueError:
        env = []
    return {"log_path": log_path.strip(), "running": running,
            "device_requests": requests if isinstance(requests, list) else [],
            "env": env if isinstance(env, list) else []}


def mapped_gpus(info: dict[str, Any]) -> list[int] | None:
    """GPU indices the container is pinned to, or None when not determinable."""
    ids: list[int] = []
    for request in info.get("device_requests") or []:
        for raw in request.get("DeviceIDs") or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
    if ids:
        return sorted(set(ids))
    for item in info.get("env") or []:
        if not isinstance(item, str) or not item.startswith("NVIDIA_VISIBLE_DEVICES="):
            continue
        value = item.split("=", 1)[1].strip()
        if not value or value == "void":
            return []
        if value == "all":
            return None
        picked = []
        for raw in value.split(","):
            raw = raw.strip()
            if raw.isdigit():
                picked.append(int(raw))
            else:
                return None
        return sorted(set(picked))
    return None


def gpu_utilization(runner: Runner) -> dict[int, int]:
    proc = runner.run(["nvidia-smi", "--query-gpu=index,utilization.gpu",
                       "--format=csv,noheader,nounits"])
    if proc.returncode != 0:
        raise MonitorError(f"nvidia-smi failed: {_text(proc).strip()[-300:]}")
    rows: dict[int, int] = {}
    for line in _text(proc).splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        try:
            rows[int(parts[0])] = int(float(parts[1]))
        except ValueError:
            continue
    return rows


# ---------------------------------------------------------------------------
# log activity
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z")


def parse_log_ts(raw: str) -> float | None:
    match = _TS_RE.match(raw.strip())
    if not match:
        return None
    frac = (match.group(2) or "")[:6].ljust(6, "0")
    try:
        stamp = datetime.fromisoformat(f"{match.group(1)}.{frac}")
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc).timestamp()


def iso_utc(epoch: float) -> str:
    stamp = datetime.fromtimestamp(float(epoch), timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class MonitorState:
    """In-memory counters, persisted to jobs/<id>/monitor.json every poll."""

    def __init__(self) -> None:
        self.empty_since: float | None = None
        self.armed_empty = True
        self.stall_armed: dict[str, bool] = {}
        self.log_ts: dict[str, float] = {}
        self.log_size: dict[str, int] = {}
        self.unknown_gpus: list[str] = []
        self.containers: list[str] = []

    def as_dict(self, now: float) -> dict[str, Any]:
        return {"updated_at": iso_utc(now), "empty_since": self.empty_since,
                "armed_empty": self.armed_empty, "stall_armed": self.stall_armed,
                "log_ts": self.log_ts, "log_size": self.log_size,
                "unknown_gpus": self.unknown_gpus, "containers": self.containers}


class Monitor:
    def __init__(self, config: dict[str, Any], job_id: str,
                 runner: Runner | None = None,
                 emit: Callable[[dict[str, Any]], None] | None = None,
                 clock: Callable[[], float] = None,
                 sleep: Callable[[float], None] = None):
        self.config = config
        self.job_id = job_id
        self.runner = runner or Runner()
        self.emit = emit or self._default_emit
        self.clock = clock or _wall_clock
        self.sleep = sleep or _sleep
        self.directory = state.job_dir(job_id)
        self.state = MonitorState()
        self._load()

    # -- persistence -------------------------------------------------------

    def _state_path(self) -> Path:
        return self.directory / "monitor.json"

    def _load(self) -> None:
        raw = read_json(self._state_path(), {}) or {}
        self.state.empty_since = raw.get("empty_since")
        self.state.armed_empty = bool(raw.get("armed_empty", True))
        self.state.stall_armed = {str(k): bool(v) for k, v in (raw.get("stall_armed") or {}).items()}
        self.state.log_ts = {str(k): float(v) for k, v in (raw.get("log_ts") or {}).items()}
        self.state.log_size = {str(k): int(v) for k, v in (raw.get("log_size") or {}).items()}

    def _save(self, now: float) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        write_json(self._state_path(), self.state.as_dict(now))

    # -- lifecycle ---------------------------------------------------------

    def _start_meta(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        meta = state.load_meta(self.directory)
        meta.update({
            "id": self.job_id, "kind": "monitor", "status": "running",
            "pid": os.getpid(), "pid_start": proc_start(os.getpid()),
            "started_at": self.clock(), "heartbeat_at": self.clock(),
            "target": self.config.get("target", ""),
            "project": self.config.get("project", ""),
            "command": "monitor",
            "params": {key: self.config.get(key) for key in
                       ("name_regex", "exclude", "empty_min", "stall_min", "poll")},
        })
        state.save_meta(self.directory, meta)

    def _finish_meta(self, status: str, now: float) -> None:
        meta = state.load_meta(self.directory)
        meta["status"] = status
        meta["heartbeat_at"] = now
        meta["ended_at"] = now
        state.save_meta(self.directory, meta)
        guard.audit("monitor-stop", f"id={self.job_id} status={status}")

    # -- emit --------------------------------------------------------------

    def _default_emit(self, event: dict[str, Any]) -> None:
        events.append_stream(self.job_id, "monitor", **event)
        guard.audit("monitor-event",
                    f"id={self.job_id} label={event.get('label')} "
                    f"target={event.get('target')}")

    def _emit(self, event: dict[str, Any]) -> None:
        event.setdefault("target", self.config.get("target", ""))
        event.setdefault("project", self.config.get("project", ""))
        event.setdefault("monitor_id", self.job_id)
        self.emit(event)

    # -- one poll ----------------------------------------------------------

    def tick(self) -> list[dict[str, Any]]:
        if guard.stop_requested():
            raise MonitorStopped(guard.STOP_FILE)
        now = self.clock()
        names = container_names(self.runner)
        matching = select_containers(names, self.config.get("name_regex", ""),
                                     list(self.config.get("exclude") or []))
        self.state.containers = matching
        infos: dict[str, dict[str, Any]] = {}
        for name in matching:
            try:
                info = inspect_container(self.runner, name)
            except MonitorError as err:
                print(f"monitor: {err}", file=sys.stderr, flush=True)
                continue
            if info.get("running"):
                infos[name] = info
        running = sorted(infos)

        util = gpu_utilization(self.runner) if infos else {}
        emitted: list[dict[str, Any]] = []
        emitted.extend(self._check_empty(now, running))
        if infos:
            emitted.extend(self._check_stalls(now, infos, util))
        self._save(now)
        meta = state.load_meta(self.directory)
        if meta:
            meta["heartbeat_at"] = now
            meta["containers"] = running
            state.save_meta(self.directory, meta)
        return emitted

    def _check_empty(self, now: float, running: list[str]) -> list[dict[str, Any]]:
        if running:
            self.state.armed_empty = True
            self.state.empty_since = None
            return []
        if self.state.empty_since is None:
            self.state.empty_since = now
        idle_min = (now - self.state.empty_since) / 60.0
        if self.state.armed_empty and idle_min >= float(self.config.get("empty_min") or 10.0):
            self.state.armed_empty = False
            event = {"label": "queue_empty", "containers": [], "gpus": {},
                     "util": {}, "idle_min": round(idle_min, 1), "log_tail": []}
            self._emit(event)
            return [event]
        return []

    def _new_activity(self, name: str, info: dict[str, Any], now: float) -> bool:
        last = self.state.log_ts.get(name)
        since = last if last is not None else now - float(self.config.get("poll") or DEFAULT_POLL) * 2
        proc = self.runner.run(["docker", "logs", "--timestamps", "--since", iso_utc(since), name])
        if proc.returncode == 0:
            stamps = [parse_log_ts(line) for line in _text(proc).splitlines()]
            stamps = [stamp for stamp in stamps if stamp is not None]
            newest = max(stamps) if stamps else since
            if last is None:
                self.state.log_ts[name] = newest
                return True
            if newest > last:
                self.state.log_ts[name] = newest
                return True
            return False
        # fallback: log file size (read-only), when the log driver keeps the file
        path = str(info.get("log_path") or "")
        try:
            size = os.path.getsize(path) if path else -1
        except OSError:
            return True  # cannot tell -> treat as active, never invent a stall
        previous = self.state.log_size.get(name, -1)
        self.state.log_size[name] = size
        if previous < 0:
            return True
        return size > previous

    def _check_stalls(self, now: float, infos: dict[str, dict[str, Any]],
                      util: dict[int, int]) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        known = []
        for name in sorted(infos):
            info = infos[name]
            gpus = mapped_gpus(info)
            active = self._new_activity(name, info, now)
            if active:
                self.state.stall_armed[name] = True
            if gpus is None:
                known.append(name)
                continue
            if not gpus:
                continue  # container sees no GPU: nothing to judge
            armed = self.state.stall_armed.get(name, True)
            idle_since = self.state.log_ts.get(name, now)
            idle_min = (now - idle_since) / 60.0
            gpu_idle = all(int(util.get(gpu, 0)) == 0 for gpu in gpus)
            if armed and gpu_idle and idle_min >= float(self.config.get("stall_min") or 30.0):
                self.state.stall_armed[name] = False
                event = {"label": "stall", "containers": sorted(infos),
                         "gpus": {name: gpus}, "util": {str(gpu): util.get(gpu, 0)
                                                       for gpu in gpus},
                         "idle_min": round(idle_min, 1),
                         "stalled": name,
                         "log_tail": self._tail(name)}
                self._emit(event)
                emitted.append(event)
        self.state.unknown_gpus = known
        return emitted

    def _tail(self, name: str) -> list[str]:
        proc = self.runner.run(["docker", "logs", "--tail", str(TAIL_LINES), name])
        return _text(proc).splitlines()[-TAIL_LINES:]

    # -- loop --------------------------------------------------------------

    def run(self) -> int:
        self._start_meta()
        guard.audit("monitor-start",
                    f"id={self.job_id} target={self.config.get('target')} "
                    f"regex={self.config.get('name_regex')}")
        try:
            while True:
                self.tick()
                self.sleep(float(self.config.get("poll") or DEFAULT_POLL))
        except MonitorStopped:
            self._finish_meta("stopped", self.clock())
            return 0
        except KeyboardInterrupt:
            self._finish_meta("stopped", self.clock())
            return 0
        except Exception as exc:  # noqa: BLE001 - record why, then exit non-zero
            self._finish_meta("error", self.clock())
            print(f"monitor: {exc}", file=sys.stderr, flush=True)
            return 1


def _wall_clock() -> float:
    import time
    return time.time()


def _sleep(seconds: float) -> None:
    import time
    time.sleep(max(0.05, seconds))


# ---------------------------------------------------------------------------
# status / one-per-project guard
# ---------------------------------------------------------------------------

def active_monitors() -> list[dict[str, Any]]:
    result = []
    for directory in state.all_job_dirs():
        meta = state.load_meta(directory)
        if meta.get("kind") != "monitor":
            continue
        meta["id"] = meta.get("id") or directory.name
        meta["directory"] = str(directory)
        result.append(meta)
    return result


def monitor_status() -> str:
    """Human-readable status: running/stopped monitors, GPU mapping unknown notes."""
    rows = []
    for meta in active_monitors():
        status = meta.get("status")
        note = ""
        monitor_file = Path(str(meta.get("directory"))) / "monitor.json"
        data = read_json(monitor_file, {}) or {}
        unknown = data.get("unknown_gpus") or []
        if unknown:
            note = ("  gpu mapping unknown for " + ", ".join(unknown)
                    + ": stall events disabled for it")
        rows.append(f"monitor {meta['id']} status={status} "
                    f"target={meta.get('target', '')} regex={meta.get('params', {}).get('name_regex', '')} "
                    f"containers={len(data.get('containers') or [])}{note}")
    return "\n".join(rows) if rows else "no monitors"


def find_running_monitor(target: str, name_regex: str) -> dict[str, Any] | None:
    from wakey.util import pid_alive

    for meta in active_monitors():
        if meta.get("status") != "running":
            continue
        if meta.get("target") != target:
            continue
        if (meta.get("params") or {}).get("name_regex") != name_regex:
            continue
        if pid_alive(meta.get("pid"), meta.get("pid_start")):
            return meta
    return None


def run(monitor_ref: str, *, name_regex: str, exclude: list[str] | None = None,
        empty_min: float = 10.0, stall_min: float = 30.0, poll: float = 60.0,
        target: str = "", project: str = "") -> int:
    """Entry point used by ``wakey monitor`` on the server."""
    existing = find_running_monitor(target, name_regex)
    if existing is not None and existing.get("id") != monitor_ref:
        print(f"monitor: a monitor for target={target} regex={name_regex} already "
              f"runs as {existing.get('id')}; only one monitor per project is allowed",
              file=sys.stderr)
        return 3
    config = {"name_regex": name_regex, "exclude": list(exclude or []),
              "empty_min": float(empty_min), "stall_min": float(stall_min),
              "poll": float(poll), "target": target, "project": project}
    return Monitor(config, monitor_ref).run()
