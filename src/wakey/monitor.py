"""Project monitor (server side): queue-empty, stall and rule-based events.

Read-only by construction, so it is safe on the shared lab machine (AGENTS.md 6):

* ``docker ps`` first, names only; the name regex and exclusions are applied
  locally *before* any other container command runs, and non-matching names are
  never inspected, queried or written to the log.
* ``docker inspect`` only for matching containers, only for the fields needed.
* ``docker logs --timestamps --since`` for new-line detection on matching
  containers (a readable log file size is the fallback).
* ``nvidia-smi`` utilization is read only for the GPUs mapped to matching
  containers; the per-rule probes (``df``, ``stat``, watcher pid file) touch only
  the paths the rules file names.

Rules come from ``state/rules/<project>.json`` (see :mod:`wakey.rules`); each rule
can be switched off, fires at most once per episode (re-armed when the episode
ends) and at most ``cap_per_rule_per_hour`` times per hour.

One long-running monitor per project: it records itself in ``jobs/<id>/meta.json``
(kind ``monitor``, pid and start time, refreshed heartbeat) so ``wakey kill`` and
the reaper treat it as ours, and it exits on the ``STOP`` file.
"""
from __future__ import annotations

import glob as globmod
import json
import os
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from wakey import digest, events, guard, rules, state
from wakey.util import iso, pid_alive, proc_start, read_json, write_json

DEFAULT_POLL = 60.0
TAIL_LINES = 20
CAP_WINDOW_S = 3600.0
LAUNCHED_RE = re.compile(r"\blaunched\s+(\S+)")
QUEUE_LOG_SCAN_BYTES = 256 * 1024
_MISSING = object()


DEFAULT_WATCHER_GLOB = rules.DEFAULT_WATCHER_GLOB
WATCHER_MAX_AGE_MIN = rules.DEFAULT_WATCHER_MAX_AGE_MIN


def discover_watchers(pattern: str, base: dict[str, Any], now: float,
                      max_age_min: float = WATCHER_MAX_AGE_MIN
                      ) -> list[dict[str, Any]]:
    """One watcher config per runlogs dir that holds a ``watcher.pid``.

    The dir name is the watcher name, and its TSV, job logs, plan, heartbeat
    and drained marker live in that dir.  A dir whose pid file and heartbeat
    both stopped moving more than ``max_age_min`` ago is a leftover test dir,
    not a watcher, and is skipped.
    """
    if not pattern:
        return []
    found: list[dict[str, Any]] = []
    for raw in sorted(globmod.glob(pattern)):
        pid_file = Path(raw)
        directory = pid_file.parent
        heartbeat = directory / "watcher_heartbeat"
        clock = heartbeat if heartbeat.exists() else pid_file
        try:
            age_min = (now - os.path.getmtime(clock)) / 60.0
        except OSError:
            continue
        if age_min > max_age_min:
            continue
        found.append({**base,
                      "name": directory.name,
                      "pid_file": str(pid_file),
                      "heartbeat_file": str(heartbeat),
                      "drained_file": str(directory / "watcher.drained"),
                      "queue_log_file": str(directory / "queue.log"),
                      "plan_file": str(directory / "watcher.plan"),
                      "status_file": str(directory / "queue_status.tsv"),
                      "job_log_glob": str(directory / "jobs" / "{job}.log"),
                      "discovered": True})
    return found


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
# read-only docker / nvidia-smi / df probes
# ---------------------------------------------------------------------------

def container_names(runner: Runner) -> list[str]:
    """Running container names. Names are used locally only; nothing is logged."""
    proc = runner.run(["docker", "ps", "--format", "{{.Names}}"])
    if proc.returncode != 0:
        raise MonitorError(f"docker ps failed: {_text(proc).strip()[-300:]}")
    return [line.strip() for line in _text(proc).splitlines() if line.strip()]


def select_containers(names: list[str], name_regex: str, exclude: list[str]) -> list[str]:
    """Apply the project regex and exclusions before any inspect/log call."""
    pattern = re.compile(name_regex or ".^")
    return [name for name in names
            if pattern.search(name) and not any(item and item in name for item in exclude)]


# ---------------------------------------------------------------------------
# project status sources (rules file: status_file / job_log_glob / container_to_job)
# ---------------------------------------------------------------------------

STATUS_MAX_BYTES = 2 * 1024 * 1024
_STRIP_PREFIX_RE = re.compile(r"^strip[ _]prefix[:= ]\s*(\S.*)$", re.I)


def job_name_for(container: str, spec: str) -> str:
    """Map a container name to the project's job name ("strip the configured container prefix")."""
    match = _STRIP_PREFIX_RE.match((spec or "").strip())
    if not match:
        return container
    prefix = match.group(1).strip().strip("'\"")
    if prefix and container.startswith(prefix):
        return container[len(prefix):]
    return container


FINISHED_STATES = ("done", "failed", "timed_out", "cancelled", "skipped", "unknown",
                   "launch_failed")


def _as_int(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _epoch_seconds(value: Any) -> float | None:
    """A Docker/ISO/status timestamp as epoch seconds; the zero time is absent."""
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number > 0 else None
    text = str(value).strip()
    if not text or text.startswith("0001-01-01"):
        return None
    number = _as_float(text)
    if number is not None:
        return number if number > 0 else None
    parsed = parse_started_at(text)
    if parsed is not None:
        return parsed
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def finished_duration(*, started_at: Any = None, finished_at: Any = None,
                      die_at: Any = None, tick: Any = None) -> float | None:
    """Container wall time, independent of the poll that observed the exit.

    Docker's ``StartedAt`` -> ``FinishedAt`` is authoritative.  When the
    container is already gone, the ``docker events … die`` timestamp is the
    end; only when neither clock is available is the observing tick a fallback.
    """
    start = _epoch_seconds(started_at)
    if start is None:
        return None
    for value in (finished_at, die_at):
        end = _epoch_seconds(value)
        if end is not None:
            return round(max(0.0, end - start), 3)
    end = _epoch_seconds(tick)
    return round(max(0.0, end - start), 3) if end is not None else None


def finished_at_epoch(*, finished_at: Any = None, status_time_utc: Any = None,
                      die_at: Any = None, tick: Any = None) -> float | None:
    """When the container ended: Docker clock, then die, then status, then tick."""
    for value in (finished_at, die_at, status_time_utc, tick):
        end = _epoch_seconds(value)
        if end is not None:
            return end
    return None


def resolve_finished(container: str, job: str, *,
                     event: dict[str, Any] | None = None,
                     info: dict[str, Any] | None = None,
                     die_code: int | None = None,
                     status: dict[str, Any] | None = None,
                     status_path: str = "",
                     scan: list[str] | None = None,
                     job_log: str = "",
                     removed: bool = False,
                     started_at: Any = None,
                     die_at: Any = None,
                     tick: Any = None) -> dict[str, Any]:
    """Single resolution for a finished container.

    Precedence, the same for the monitor event and the queue row:
    an emitted ``container_exited`` event, then docker inspect, then
    ``docker events … die``, then the per-watcher status table, then unknown.
    Returns exit_code, state, label, source, exit_source, scan, note,
    status_time_utc, duration_s and ended_at.  A container with no recorded exit code is
    ``unknown``, never a failure (es750c_s0/s2, 2026-12-14).
    """
    base_scan = list(scan or [])

    def _source(text: str) -> str:
        return f"{text} + job log {job_log}" if job_log else text

    def _out(exit_code: int | None, state: str, source: str, *, label: str | None = None,
             exit_source: str = "", note: str = "", used_scan: list[str] | None = None,
             time_utc: str = "", duration_s: float | None = None,
             oom_killed: bool = False, ended_at: float | None = None) -> dict[str, Any]:
        used = list(base_scan if used_scan is None else used_scan)
        return {"exit_code": exit_code, "state": state,
                "label": label if label is not None
                else digest.failure_label(exit_code, used, oom_killed=oom_killed),
                "source": source, "exit_source": exit_source, "scan": used,
                "note": note, "status_time_utc": time_utc, "duration_s": duration_s,
                "ended_at": ended_at}

    start_fallback = _epoch_seconds(started_at)
    if event:
        evidence = event.get("evidence") or {}
        code = _as_int(evidence.get("exit_code"))
        state = str(evidence.get("status") or "")
        if code is not None or state in FINISHED_STATES:
            duration = _as_float(evidence.get("duration_s"))
            if duration is None:
                duration = finished_duration(
                    started_at=evidence.get("started_at") or start_fallback,
                    finished_at=evidence.get("finished_at"), die_at=die_at, tick=tick)
            exit_source = str(evidence.get("exit_source") or "")
            source = (exit_source or str(event.get("source") or "")
                      or str(evidence.get("source") or "") or "container_exited")
            return _out(code, state or "exited", source,
                        label=str(event.get("label") or "") or None,
                        exit_source=exit_source,
                        note=str(evidence.get("note") or ""),
                        used_scan=list(event.get("log_scan") or base_scan),
                        time_utc=str(evidence.get("status_time_utc") or ""),
                         duration_s=round(max(0.0, duration), 3)
                         if duration is not None else None,
                         oom_killed=evidence.get("oom_killed") is True,
                         ended_at=finished_at_epoch(
                             finished_at=evidence.get("finished_at"),
                             status_time_utc=evidence.get("status_time_utc"),
                             die_at=die_at, tick=tick))

    if info is not None:
        code = _as_int(info.get("exit_code"))
        if code is not None:
            duration = finished_duration(
                started_at=_epoch_seconds(info.get("started_at")) or start_fallback,
                finished_at=info.get("finished_at"), die_at=die_at, tick=tick)
            return _out(code, str(info.get("status") or "exited"), "docker inspect",
                        duration_s=duration, oom_killed=info.get("oom_killed") is True,
                        ended_at=finished_at_epoch(
                            finished_at=info.get("finished_at"), die_at=die_at, tick=tick))

    if die_code is not None:
        return _out(int(die_code), "exited", _source("docker events die"),
                    exit_source="docker events die",
                    note=("container removed; exit code from docker events die"
                          if removed else ""),
                    duration_s=finished_duration(started_at=start_fallback,
                                                 die_at=die_at, tick=tick),
                    ended_at=finished_at_epoch(die_at=die_at, tick=tick))

    if status:
        code = _as_int(status.get("exit_code"))
        state = str(status.get("state") or "")
        if code is not None or state in FINISHED_STATES:
            source = _source(f"status_file {status_path}" if status_path else "status_file")
            duration = _as_float(status.get("duration_s"))
            if duration is None:
                duration = finished_duration(
                    started_at=status.get("started_at") or start_fallback,
                    die_at=die_at, tick=tick)
            return _out(code, state or "unknown", source,
                        note=("container removed; exit/state from the status file"
                              if removed else ""),
                        time_utc=str(status.get("time_utc") or ""),
                        duration_s=round(max(0.0, duration), 3)
                        if duration is not None else None,
                        ended_at=finished_at_epoch(
                            status_time_utc=status.get("time_utc"), die_at=die_at, tick=tick))

    return _out(None, "removed", "no exit code recorded", label="unknown",
                note="exit code unknown (container removed)",
                duration_s=finished_duration(started_at=start_fallback,
                                             die_at=die_at, tick=tick),
                ended_at=finished_at_epoch(die_at=die_at, tick=tick))


def parse_status_rows(text: str) -> list[dict[str, str]]:
    """Parse a TSV status table with a header row (tab or 2+-space separated)."""
    lines = [line for line in (text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return []
    splitter = "\t" if "\t" in lines[0] else None
    header = ([part.strip().lower() for part in lines[0].split(splitter)]
              if splitter else [part.strip().lower() for part in re.split(r"\s{2,}", lines[0])])
    rows: list[dict[str, str]] = []
    for raw in lines[1:]:
        parts = ([part.strip() for part in raw.split(splitter)]
                 if splitter else [part.strip() for part in re.split(r"\s{2,}", raw)])
        if len(parts) != len(header):
            continue
        rows.append(dict(zip(header, parts)))
    return rows


def _pick(row: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        if name in row and row[name] != "":
            return row[name]
    return ""


def status_row(rows: list[dict[str, str]], job: str) -> dict[str, Any] | None:
    """Last status row for ``job``: exit code, state and time, when present."""
    if not job:
        return None
    for row in reversed(rows):
        if _pick(row, ("job", "name", "container", "run")) != job:
            continue
        raw_exit = _pick(row, ("exit", "exit_code", "code"))
        try:
            exit_code: int | None = int(float(raw_exit)) if raw_exit else None
        except ValueError:
            exit_code = None
        found: dict[str, Any] = {"job": job, "exit_code": exit_code,
                                 "state": _pick(row, ("state", "status", "result")),
                                 "time_utc": _pick(row, ("time_utc", "time", "ended_utc"))}
        duration = _pick(row, ("duration_s", "duration", "wall_s"))
        if duration:
            found["duration_s"] = duration
        started = _pick(row, ("started_at", "start_utc"))
        if started:
            found["started_at"] = started
        return found
    return None



_INSPECT_FORMAT = ("{{.LogPath}}|{{json .State.Running}}|{{json .State.Status}}|"
                   "{{json .State.OOMKilled}}|{{json .State.Restarting}}|"
                   "{{.State.StartedAt}}|{{json .State.ExitCode}}|{{.State.FinishedAt}}|"
                   "{{json .HostConfig.DeviceRequests}}|{{json .Config.Env}}|{{.Id}}")


def inspect_container(runner: Runner, name: str) -> dict[str, Any]:
    """Only the fields the monitor needs; matching containers only."""
    proc = runner.run(["docker", "inspect", "-f", _INSPECT_FORMAT, name])
    if proc.returncode != 0:
        raise MonitorError(f"docker inspect {name} failed: {_text(proc).strip()[-300:]}")
    parts = _text(proc).strip().split("|", 10)
    if len(parts) != 11:
        raise MonitorError(f"unexpected docker inspect output for {name}: {_text(proc)[:200]!r}")
    (log_path, running_raw, status_raw, oom_raw, restart_raw, started_raw,
     exit_raw, finished_raw, requests_raw, env_raw, id_raw) = parts
    return {"log_path": log_path.strip(),
            "running": _json_bool(running_raw),
            "status": status_raw.strip().strip('"'),
            "oom_killed": _json_bool(oom_raw),
            "restarting": _json_bool(restart_raw),
            "started_at": started_raw.strip(),
            "exit_code": _json_int(exit_raw),
            "finished_at": finished_raw.strip(),
            "device_requests": _json_list(requests_raw),
            "env": _json_list(env_raw),
            "id": id_raw.strip()}


def _json_int(raw: str) -> int | None:
    try:
        return int(json.loads(raw))
    except (TypeError, ValueError):
        try:
            return int(raw.strip())
        except (TypeError, ValueError):
            return None


def _json_bool(raw: str) -> bool:
    try:
        return bool(json.loads(raw))
    except ValueError:
        return raw.strip().lower() == "true"


def _json_list(raw: str) -> list[Any]:
    try:
        value = json.loads(raw) or []
    except ValueError:
        return []
    return value if isinstance(value, list) else []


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


def df_free_gb(runner: Runner, path: str) -> float:
    """Free space on the filesystem holding ``path`` (``df -Pk``, read-only)."""
    proc = runner.run(["df", "-Pk", path])
    if proc.returncode != 0:
        raise MonitorError(f"df {path} failed: {_text(proc).strip()[-300:]}")
    lines = [line for line in _text(proc).splitlines() if line.strip()]
    if len(lines) < 2:
        raise MonitorError(f"unexpected df output for {path}: {_text(proc)[:200]!r}")
    parts = lines[-1].split()
    if len(parts) < 4 or not parts[3].isdigit():
        raise MonitorError(f"unexpected df output for {path}: {lines[-1]!r}")
    return int(parts[3]) / (1024.0 * 1024.0)


# ---------------------------------------------------------------------------
# log / time helpers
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


def parse_started_at(raw: str) -> float | None:
    """docker's RFC3339-nano StartedAt -> epoch, or None for the zero time."""
    raw = (raw or "").strip()
    if not raw or raw.startswith("0001-01-01"):
        return None
    match = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z?$", raw)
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
    """In-memory episode/cap counters, persisted to jobs/<id>/monitor.json."""

    FIELDS = (
        "empty_since", "armed_empty", "stall_armed", "silent_armed", "watcher_armed",
        "watcher_restarted",
        "disk_armed", "results_armed", "eta_armed", "eta_started", "early_armed",
        "oom_armed", "restart_armed", "log_ts", "log_size", "unknown_gpus",
        "containers", "running", "drained_seen", "rule_wakes",
        "watcher_alive", "drained_by", "superseded", "running_ids", "running_info",
    )

    def __init__(self) -> None:
        self.empty_since: float | None = None
        self.armed_empty = True
        self.stall_armed: dict[str, bool] = {}
        self.silent_armed: dict[str, bool] = {}
        self.watcher_armed = True
        self.watcher_restarted: dict[str, bool] = {}
        self.disk_armed = True
        self.results_armed = True
        self.eta_armed: dict[str, bool] = {}
        self.eta_started: dict[str, str] = {}
        self.early_armed: dict[str, dict[str, Any]] = {}
        self.oom_armed: dict[str, bool] = {}
        self.restart_armed: dict[str, bool] = {}
        self.log_ts: dict[str, float] = {}
        self.log_size: dict[str, int] = {}
        self.unknown_gpus: list[str] = []
        self.containers: list[str] = []
        self.running: list[str] = []
        # A Docker name is reusable; an id is the run.  ``running`` stays the
        # display list, while these two maps carry identity between engines.
        self.running_ids: dict[str, str] = {}
        self.running_info: dict[str, dict[str, Any]] = {}
        self.drained_seen = False
        # per queue watcher (migration.watchers, v8): armed once it was seen alive,
        # and whether its drained marker was already turned into a queue_empty hint
        self.watcher_alive: dict[str, bool] = {}
        self.drained_by: dict[str, bool] = {}
        self.superseded: dict[str, bool] = {}
        self.rule_wakes: dict[str, list[float]] = {}

    def as_dict(self, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {"updated_at": iso_utc(now)}
        for name in self.FIELDS:
            out[name] = getattr(self, name)
        return out

    def load(self, raw: dict[str, Any]) -> None:
        for name in self.FIELDS:
            if name not in raw:
                continue
            value = raw[name]
            if name in ("empty_since",):
                self.empty_since = float(value) if value is not None else None
            elif name in ("armed_empty", "watcher_armed", "disk_armed",
                          "results_armed", "drained_seen"):
                setattr(self, name, bool(value))
            elif name in ("stall_armed", "silent_armed", "oom_armed", "restart_armed",
                          "watcher_restarted"):
                setattr(self, name, {str(k): bool(v) for k, v in (value or {}).items()})
            elif name in ("watcher_alive", "drained_by", "superseded"):
                setattr(self, name, {str(k): bool(v) for k, v in (value or {}).items()})
            elif name in ("eta_started",):
                self.eta_started = {str(k): str(v) for k, v in (value or {}).items()}
            elif name == "eta_armed":
                self.eta_armed = {str(k): bool(v) for k, v in (value or {}).items()}
            elif name == "early_armed":
                self.early_armed = {str(k): {"started_at": str(v.get("started_at", "")),
                                             "patterns": [str(p) for p in v.get("patterns", [])]}
                                    for k, v in (value or {}).items()}
            elif name == "log_ts":
                self.log_ts = {str(k): float(v) for k, v in (value or {}).items()}
            elif name == "log_size":
                self.log_size = {str(k): int(v) for k, v in (value or {}).items()}
            elif name == "unknown_gpus":
                self.unknown_gpus = [str(v) for v in (value or [])]
            elif name == "containers":
                self.containers = [str(v) for v in (value or [])]
            elif name == "running":
                self.running = [str(v) for v in (value or [])]
            elif name == "rule_wakes":
                self.rule_wakes = {str(k): [float(t) for t in (v or [])]
                                   for k, v in (value or {}).items()}
            elif name == "running_ids":
                self.running_ids = {str(k): str(v) for k, v in (value or {}).items()}
            elif name == "running_info":
                self.running_info = {str(k): dict(v) for k, v in (value or {}).items()
                                     if isinstance(v, dict)}


class Episodes:
    """Episode memory that outlives a single engine process.

    ``jobs/<id>/monitor.json`` dies with the job id, so a restarted engine would
    re-announce an empty queue, a stall or a dead watcher that the previous
    engine already reported.  The episode state lives in
    ``state/daemons/<project>.episodes.json`` instead, one record per
    episode-based rule:

    * ``queue_empty``  ``{"started_at", "fired", "reason", "marker"}``
    * ``watcher_dead`` ``{"key", "fired"}``
    * ``stall``        ``{container: {"key", "fired"}}``
    * ``early_error``  ``{container_id: {"started_at", "pattern", "count", "fired"}}``

    An episode ends only on a real transition (a matching container appears, a
    new log line arrives, the container id changes, the watcher is alive again).
    Until then a new engine loads the record, sees ``fired`` and stays quiet.
    """

    RULES = ("queue_empty", "queue_empty_last", "watcher_dead", "stall", "early_error",
             "checkpointed_jobs", "containers", "container_exits")

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, Any] = {}
        self._dirty = False

    def load(self) -> None:
        if self.path is None:
            return
        raw = read_json(self.path, {}) or {}
        if isinstance(raw, dict):
            self.data = {key: value for key, value in raw.items()
                         if key in self.RULES and isinstance(value, dict)}

    def get(self, rule: str, key: str = "") -> dict[str, Any] | None:
        value = self.data.get(rule)
        if not isinstance(value, dict):
            return None
        if not key:
            return value if "fired" in value else None
        entry = value.get(key)
        return entry if isinstance(entry, dict) else None

    def put(self, rule: str, key: str, entry: dict[str, Any]) -> None:
        bucket = self.data.get(rule)
        if not isinstance(bucket, dict) or "fired" in bucket:
            bucket = {}
            self.data[rule] = bucket
        bucket[key] = entry
        self._dirty = True

    def set(self, rule: str, value: dict[str, Any]) -> None:
        self.data[rule] = value
        self._dirty = True

    def drop(self, rule: str, key: str = "") -> None:
        if key:
            bucket = self.data.get(rule)
            if isinstance(bucket, dict) and key in bucket:
                del bucket[key]
                self._dirty = True
            return
        if rule in self.data:
            del self.data[rule]
            self._dirty = True

    def keep_only(self, rule: str, keys: set[str]) -> None:
        bucket = self.data.get(rule)
        if not isinstance(bucket, dict) or "fired" in bucket:
            return
        for key in list(bucket):
            if key not in keys:
                del bucket[key]
                self._dirty = True

    def touch(self) -> None:
        """Mark the record as changed after a direct edit of ``data``."""
        self._dirty = True

    def save(self) -> None:
        if self.path is None or not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, self.data)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._dirty = False


class Monitor:
    def __init__(self, config: dict[str, Any], job_id: str,
                 runner: Runner | None = None,
                 emit: Callable[[dict[str, Any]], None] | None = None,
                 clock: Callable[[], float] = None,
                 sleep: Callable[[float], None] = None,
                 die: Callable[[str], dict[str, Any] | None] | None = None,
                 skip_exit: Callable[[str], bool] | None = None,
                 exit_row: Callable[[str, str], dict[str, Any] | None] | None = None,
                 archive_exit: Callable[..., dict[str, Any]] | None = None):
        self.config = rules.normalize_rules(config)
        self.job_id = job_id
        self.runner = runner or Runner()
        self.emit = emit or self._default_emit
        self.clock = clock or _wall_clock
        self.sleep = sleep or _sleep
        # Exit codes the daemon read from ``docker events … die``: a ``--rm``
        # container is gone before ``docker inspect`` runs, but the die event
        # still carries the exit code (es750c_s0/s2, 2026-12-14).
        self.die = die or (lambda _name: None)
        # A daemon-launched row owns its close: it must archive both logs and
        # remove the container before publishing the exit.  The monitor still
        # tracks the name so queue_empty sees it, but publishes no earlier
        # container_exited without the archive.
        self.skip_exit = skip_exit or (lambda _name: False)
        # The daemon owns queue rows and their log archive.  It gives the
        # monitor these two small callbacks so the same exit emitter can use
        # the best available Docker evidence without importing the daemon
        # (which would be a cycle).  Standalone monitors leave both unset.
        self.exit_row = exit_row
        self.archive_exit = archive_exit
        # StartedAt last seen while each container was running.  A container
        # removed between polls cannot be inspected, but its start is still
        # known; together with the die event it gives the real wall time.
        self._started_by_name: dict[str, float] = {}
        self.directory = state.job_dir(job_id)
        self.state = MonitorState()
        self._load()
        self.episodes = Episodes(self._episodes_path())
        fresh = self.episodes.path is not None and not self.episodes.path.exists()
        self.episodes.load()
        if fresh:
            self._adopt_previous_episode()
        self._apply_episodes()
        self._recover_pending_exits(now=self.clock())

    def reload_config(self, config: dict[str, Any]) -> bool:
        """Replace only the rules view; keep all observed state and episodes.

        Called by the daemon at a tick boundary for the project-agent-owned
        family fields.  Never reconstruct the object here: its cursors,
        pending-exit claims and container history are what prevent a repeated
        or lost event across a config change.
        """
        normalized = rules.normalize_rules(config)
        stable = ("project", "name_regex", "exclude", "container_to_job", "target",
                  "status_file", "plan_file", "watchers", "watcher_glob",
                  "watcher_pid_file", "watcher_max_age_min", "poll")
        changed = [key for key in stable if normalized.get(key) != self.config.get(key)]
        if changed:
            raise ValueError("not hot-reloadable monitor fields: " + ", ".join(changed))
        if normalized == self.config:
            return False
        self.config = normalized
        return True

    # -- persistence -------------------------------------------------------

    def _state_path(self) -> Path:
        return self.directory / "monitor.json"

    def _episodes_path(self) -> Path | None:
        """Project-level episode memory; None for a project-less monitor."""
        project = str(self.config.get("project") or "")
        if not project:
            return None
        return state.episodes_path(project)

    def _load(self) -> None:
        self.state.load(read_json(self._state_path(), {}) or {})

    def _adopt_previous_episode(self) -> None:
        """First start after the upgrade: import the previous engine's episode.

        Engines before the episode file kept ``empty_since``/``armed_empty`` only in
        their own job dir.  If the newest of them had already announced the current
        emptiness (``armed_empty`` false) and no container ran, announcing it again
        would be a duplicate: adopt it as a fired episode instead.
        """
        project = str(self.config.get("project") or "")
        newest: tuple[float, dict[str, Any]] | None = None
        for directory in state.all_job_dirs():
            if directory == self.directory:
                continue
            meta = state.load_meta(directory)
            if str(meta.get("kind") or "") not in ("monitor", "daemon"):
                continue
            if str(meta.get("project") or "") != project:
                continue
            raw = read_json(directory / "monitor.json", {}) or {}
            started = raw.get("empty_since")
            if not isinstance(started, (int, float)):
                continue
            if raw.get("containers"):
                continue
            try:
                stamp = float(meta.get("heartbeat_at") or 0.0)
            except (TypeError, ValueError):
                stamp = 0.0
            if newest is None or stamp > newest[0]:
                newest = (stamp, {"started_at": float(started),
                                  "fired": not bool(raw.get("armed_empty", True)),
                                  "reason": "migrated"})
        if newest is None:
            return
        self.episodes.set("queue_empty", newest[1])
        self.episodes.save()

    def _apply_episodes(self) -> None:
        """A restarted engine continues the episode the previous one reported."""
        queued = self.episodes.get("queue_empty")
        if queued:
            started = queued.get("started_at")
            if isinstance(started, (int, float)):
                self.state.empty_since = float(started)
            if queued.get("fired"):
                self.state.armed_empty = False
        stalled = self.episodes.data.get("stall")
        if isinstance(stalled, dict):
            for name, entry in stalled.items():
                if not isinstance(entry, dict) or not entry.get("fired"):
                    continue
                self.state.stall_armed[str(name)] = False
                key = str(entry.get("key") or "")
                try:
                    anchor = float(key.rsplit("|", 1)[-1])
                except ValueError:
                    continue
                # The silence started before this engine did: keep the anchor so the
                # episode cannot be reported twice, and a new line still re-arms it.
                if anchor > 0:
                    self.state.log_ts.setdefault(str(name), anchor)
        early = self.episodes.data.get("early_error")
        if isinstance(early, dict):
            for cid, entry in early.items():
                if not isinstance(entry, dict):
                    continue
                self.state.early_armed[str(cid)] = {
                    "started_at": str(entry.get("started_at") or ""),
                    "patterns": [],
                    "pattern": entry.get("pattern"),
                    "count": int(entry.get("count") or 0),
                }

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
            "params": {"name_regex": self.config.get("name_regex"),
                       "exclude": self.config.get("exclude"),
                       "poll": self.config.get("poll"),
                       "rules": rules.rules_summary(self.config),
                       "cap_per_rule_per_hour": self.config.get("cap_per_rule_per_hour")},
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
        stored = events.append_stream(self.job_id, "monitor", **event)
        event.setdefault("seq", stored.get("seq"))
        event.setdefault("id", stored.get("id"))
        guard.audit("monitor-event",
                    f"id={self.job_id} label={event.get('label')} "
                    f"rule={event.get('rule')} target={event.get('target')}")

    def _emit(self, event: dict[str, Any]) -> None:
        # Routing fields belong to the emitting engine, not to individual rule
        # builders.  Overwrite empty values (the old setdefault silently kept
        # ``target=""`` from a caller that had not filled it).
        event["target"] = str(self.config.get("target") or "")
        event["project"] = str(self.config.get("project") or "")
        event.setdefault("wake_cap_per_hour", self.config.get("wake_cap_per_hour"))
        event.setdefault("monitor_id", self.job_id)
        event.setdefault("name_regex", self.config.get("name_regex", ""))
        # dsh delivery uses the digest text; the MCP consumer renders its own.
        event.setdefault("digest", digest.render_monitor_event(event))
        self.emit(event)

    def _rule(self, name: str) -> dict[str, Any] | None:
        return rules.enabled_rule(self.config, name)

    def _cap_ok(self, rule: str, now: float, container: str = "") -> bool:
        """Cap is per rule and per container: one noisy container must not silence
        the same rule for every other container in the project."""
        cap = int(float(self.config.get("cap_per_rule_per_hour") or 0))
        if cap <= 0:
            return True
        key = f"{rule}|{container}" if container else rule
        stamps = [t for t in self.state.rule_wakes.get(key, []) if t > now - CAP_WINDOW_S]
        self.state.rule_wakes[key] = stamps
        return len(stamps) < cap

    def _prepare_rule(self, rule: str, now: float, **fields: Any) -> dict[str, Any] | None:
        """Build a capped rule event, without publishing it yet."""
        evidence = fields.get("evidence") or {}
        containers = fields.get("containers") or []
        container = str(evidence.get("container") or (containers[0] if containers else ""))
        cap_container = str(evidence.get("container_id") or container)
        if not self._cap_ok(rule, now, cap_container):
            return None
        event: dict[str, Any] = {"label": rule, "rule": rule}
        event.update(fields)
        if container and not event.get("job_name"):
            # Per-job rules (log_silent, stall, early_error, ...) used to leave
            # the daemon id as the event's job.  Keep the project job name on
            # the event so wakey_note can attach the answer to that job.
            job = job_name_for(container, str(self.config.get("container_to_job") or ""))
            event["job_name"] = job
            event.setdefault("job", job)
        event.setdefault("containers", list(self.state.containers))
        event.setdefault("gpus", {})
        event.setdefault("util", {})
        event.setdefault("log_tail", [])
        return event

    def _publish_rule(self, event: dict[str, Any], now: float) -> dict[str, Any]:
        """Publish an already prepared and (where durable) claimed rule event."""
        self._emit(event)
        rule = str(event.get("rule") or event.get("label") or "")
        evidence = event.get("evidence") or {}
        containers = event.get("containers") or []
        container = str(evidence.get("container") or (containers[0] if containers else ""))
        cap_container = str(evidence.get("container_id") or container)
        key = f"{rule}|{cap_container}" if cap_container else rule
        self.state.rule_wakes.setdefault(key, []).append(now)
        return event

    def _emit_rule(self, rule: str, now: float, **fields: Any) -> dict[str, Any] | None:
        event = self._prepare_rule(rule, now, **fields)
        if event is None:
            return None
        return self._publish_rule(event, now)

    # -- one poll ----------------------------------------------------------

    @classmethod
    def _identity_key(cls, name: str, info: dict[str, Any] | None = None) -> str:
        """The run identity used by every per-container state map.

        Real Docker inspect output always carries the immutable id.  The
        ``name:`` fallback only keeps very small test doubles usable; it is
        never a licence to treat a reused name as the same run in production.
        """
        if info:
            cid = cls._id_key(str(info.get("id") or ""))
            if cid:
                return cid
        return f"name:{name}"

    def _migrate_name_keys(self, running: dict[str, dict[str, Any]]) -> None:
        """Upgrade a pre-id monitor.json in memory without losing an episode.

        Old engines keyed these maps by container name.  On the first poll with
        ids, move a still-running container's counters to its id.  This changes
        only live state; it never rewrites the event log or another job's file.
        """
        for name, info in running.items():
            key = self._identity_key(name, info)
            if key == name:
                continue
            for mapping in (self.state.stall_armed, self.state.silent_armed,
                            self.state.eta_armed, self.state.eta_started,
                            self.state.oom_armed, self.state.restart_armed,
                            self.state.log_ts, self.state.log_size):
                if name in mapping and key not in mapping:
                    mapping[key] = mapping.pop(name)

    def _die_for(self, container: str, container_id: str = "",
                 row: dict[str, Any] | None = None) -> dict[str, Any]:
        """Ask the daemon for this run's die record (id first, name for tests)."""
        cid = self._id_key(container_id)
        if not cid and isinstance(row, dict):
            cid = self._id_key(str(row.get("container_id") or ""))
        raw: Any = None
        if cid:
            try:
                raw = self.die(container, cid)
            except TypeError:
                raw = self.die(container)
        else:
            raw = self.die(container)
        return raw if isinstance(raw, dict) else {}

    def _skip_exit_for(self, name: str, container_id: str) -> bool:
        try:
            return bool(self.skip_exit(name, container_id))
        except TypeError:
            return bool(self.skip_exit(name))

    def tick(self) -> list[dict[str, Any]]:
        scoped_stop = self.directory / "STOP"
        if guard.stop_requested() or scoped_stop.exists():
            raise MonitorStopped(str(scoped_stop) if scoped_stop.exists()
                                 else guard.STOP_FILE)
        now = self.clock()
        names = container_names(self.runner)
        matching = select_containers(names, self.config.get("name_regex", ""),
                                     list(self.config.get("exclude") or []))
        self.state.containers = matching
        self.last_infos: dict[str, dict[str, Any]] = {}
        emitted: list[dict[str, Any]] = []
        infos: dict[str, dict[str, Any]] = {}
        seen_infos: dict[str, dict[str, Any]] = {}
        for name in matching:
            try:
                info = inspect_container(self.runner, name)
            except MonitorError as err:
                print(f"monitor: {err}", file=sys.stderr, flush=True)
                continue
            seen_infos[name] = info
            if info.get("running"):
                infos[name] = info
        # Compare identities, not just the names printed by docker ps.  This
        # also runs after inspect so a reused name cannot hide its predecessor.
        emitted.extend(self._check_container_exited(now, matching, seen_infos))
        running = sorted(infos)
        self._migrate_name_keys(infos)
        for name, info in infos.items():
            started = _epoch_seconds(info.get("started_at"))
            if started is not None:
                self._started_by_name[name] = started
        activity = {name: self._activity(name, info, now) for name, info in infos.items()}
        util = gpu_utilization(self.runner) if infos else {}

        for rule in ("queue_empty", "stall", "log_silent", "eta_exceeded", "oom_killed",
                     "restarting", "early_error"):
            check = getattr(self, f"_check_{rule}")
            emitted.extend(check(now, infos, util, activity, running))
        emitted.extend(self._check_watcher(now))
        emitted.extend(self._check_disk(now))
        emitted.extend(self._check_results(now))

        live_keys = {self._identity_key(name, info) for name, info in infos.items()}
        for mapping in (self.state.stall_armed, self.state.silent_armed,
                        self.state.eta_armed, self.state.eta_started,
                        self.state.oom_armed, self.state.restart_armed,
                        self.state.log_ts, self.state.log_size):
            for key in list(mapping):
                if key not in live_keys:
                    del mapping[key]
        for key in list(self.state.early_armed):
            if key not in live_keys and key not in infos:
                del self.state.early_armed[key]
        # Episodes end only on a real transition: a container disappearing ends its
        # stall/early_error episode, the queue_empty and watcher_dead episodes keep
        # their record until the transition that ends them.
        self.episodes.keep_only("stall", live_keys)
        self.episodes.keep_only("early_error", live_keys)

        # The daemon adopts rows from the same tick's inspect output (v8): the card
        # a container was launched on is what the report needs to show.
        self.last_infos = infos
        self._save(now)
        self.episodes.save()
        meta = state.load_meta(self.directory)
        if meta:
            meta["heartbeat_at"] = now
            meta["containers"] = running
            state.save_meta(self.directory, meta)
        return emitted

    def _recent_lines(self, name: str, key: str | None = None) -> list[tuple[float, str]]:
        key = key or name
        since = self.state.log_ts.get(key)
        if since is None:
            since = self.clock() - float(self.config.get("poll") or DEFAULT_POLL) * 2
        proc = self.runner.run(["docker", "logs", "--timestamps", "--since",
                                iso_utc(since), name])
        if proc.returncode != 0:
            return []
        lines: list[tuple[float, str]] = []
        for raw in _text(proc).splitlines():
            stamp = parse_log_ts(raw)
            if stamp is None:
                continue
            parts = raw.split(" ", 1)
            lines.append((stamp, parts[1] if len(parts) > 1 else ""))
        return lines

    def _activity(self, name: str, info: dict[str, Any],
                  now: float) -> dict[str, Any]:
        """New lines since the previous poll and whether the log grew."""
        key = self._identity_key(name, info)
        last = self.state.log_ts.get(key)
        lines = self._recent_lines(name, key)
        fresh = [(ts, text) for ts, text in lines if last is None or ts > last]
        active = bool(fresh)
        if lines:
            self.state.log_ts[key] = max(ts for ts, _ in lines)
        elif last is None:
            # no timestamped lines: fall back to the log file size (read-only)
            path = str(info.get("log_path") or "")
            try:
                size = os.path.getsize(path) if path else -1
            except OSError:
                size = -1
            previous = self.state.log_size.get(key, -1)
            self.state.log_size[key] = size
            if previous < 0:
                active = True
            else:
                active = size > previous
            if active:
                self.state.log_ts[key] = now
        return {"active": active, "fresh": fresh,
                "idle_min": (now - self.state.log_ts.get(key, now)) / 60.0}

    def _tail(self, name: str) -> list[str]:
        proc = self.runner.run(["docker", "logs", "--tail", str(TAIL_LINES), name])
        return _text(proc).splitlines()[-TAIL_LINES:]

    def _scan(self, name: str) -> list[str]:
        """Wider tail for a failure: the last 500 lines, capped bytes."""
        proc = self.runner.run(["docker", "logs", "--tail", str(digest.KEY_SCAN_LINES), name])
        return digest.clip_lines(_text(proc).splitlines())

    # -- rules -------------------------------------------------------------

    def _check_queue_empty(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("queue_empty")
        if cfg is None:
            return []
        watcher_running = self._running_watcher_containers(running)
        if watcher_running:
            self.state.armed_empty = True
            self.state.empty_since = None
            self.episodes.drop("queue_empty")
            if not self._queue_empty_history().get("watcher_job"):
                self._remember_queue_empty_history(watcher_job=True)
            return []
        if running:
            # A container started outside the queue watcher (a hand-run smoke) does
            # not end the empty-queue episode and must not arm a new one.  Its
            # held successes are released by max_hold_min instead.
            return []
        if self.state.empty_since is None:
            self.state.empty_since = now
        queued = self.episodes.get("queue_empty")
        if queued and abs(float(queued.get("started_at") or 0.0)
                          - float(self.state.empty_since)) > 0.5:
            queued = None  # a different emptiness stretch: the old episode ended
        if queued is None:
            queued = {"started_at": float(self.state.empty_since), "fired": False,
                      "reason": "idle"}
            self.episodes.set("queue_empty", queued)
        if queued.get("fired"):
            # A previous engine already announced this stretch; a restart must not
            # announce it again.  Only a real transition (a container appearing)
            # ends the episode.
            self.state.armed_empty = False
            return []
        idle_min = (now - self.state.empty_since) / 60.0
        if self.state.armed_empty and idle_min >= float(cfg.get("empty_min") or 10.0):
            if not self._queue_empty_allowed():
                return []
            self.state.armed_empty = False
            event = self._emit_rule("queue_empty", now, idle_min=round(idle_min, 1),
                                    drained=bool(self.state.drained_seen),
                                    evidence={"empty_min": cfg.get("empty_min"),
                                              "drained": bool(self.state.drained_seen)})
            if event:
                queued["fired"] = True
                self.episodes.set("queue_empty", queued)
                self._remember_queue_empty_history(fired_at=float(now),
                                                   watcher_job=False)
            return [event] if event else []
        return []

    def _watcher_job_names(self) -> set[str] | None:
        """Job names the queue watchers launched; None when no watcher source exists."""
        base = self._rule("watcher_dead") or {}
        try:
            configs = self._watcher_configs(base)
        except Exception:  # noqa: BLE001 - a bad watcher config must not stop the tick
            configs = []
        names: set[str] = set()
        known = False
        for cfg in configs:
            plan_key = self._plan_key(cfg)
            if plan_key:
                known = True
                names.update(plan_key.split())
            queue_log = str(cfg.get("queue_log_file") or "")
            if queue_log and os.path.exists(queue_log):
                known = True
                for line in self._tail_lines(queue_log, 4000,
                                             max_bytes=QUEUE_LOG_SCAN_BYTES):
                    match = LAUNCHED_RE.search(line)
                    if match:
                        names.add(match.group(1))
            status_file = str(cfg.get("status_file") or "")
            if status_file and os.path.exists(status_file):
                known = True
                try:
                    size = os.path.getsize(status_file)
                    with open(status_file, "rb") as handle:
                        handle.seek(max(0, size - STATUS_MAX_BYTES))
                        text = handle.read().decode("utf-8", errors="replace")
                    for row in parse_status_rows(text):
                        job = str(_pick(row, ("job", "name", "container", "run")) or "")
                        if job:
                            names.add(job)
                except OSError:
                    pass
        return names if known else None

    def _running_watcher_containers(self, running: list[str]) -> list[str]:
        base = self._rule("watcher_dead") or {}
        try:
            configured = self._watcher_configs(base)
        except Exception:  # noqa: BLE001 - a bad watcher config must not stop the tick
            configured = []
        if not configured:
            # Without an external watcher every matching container is the
            # project's own queue (mock, smoke-only).  No watcher launch log is
            # required to reset the empty timer.
            return list(running)
        names = self._watcher_job_names()
        if names is None:
            return list(running)
        strip_spec = str(self.config.get("container_to_job") or "")
        out = []
        for name in running:
            job = job_name_for(name, strip_spec)
            if job in names or name in names:
                out.append(name)
        return out

    def _queue_empty_history(self) -> dict[str, Any]:
        record = self.episodes.get("queue_empty_last", "main")
        return dict(record) if isinstance(record, dict) else {}

    def _remember_queue_empty_history(self, **fields: Any) -> None:
        record = self._queue_empty_history()
        record.update(fields)
        self.episodes.put("queue_empty_last", "main", record)

    def _drained_marker_mtime(self) -> float | None:
        best: float | None = None
        for path in self._watcher_sources("drained_file"):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if best is None or mtime > best:
                best = mtime
        return best

    def _queue_empty_allowed(self) -> bool:
        """Re-fire only for a fresh drain or after a watcher-launched job ran."""
        history = self._queue_empty_history()
        fired_at = history.get("fired_at")
        if not isinstance(fired_at, (int, float)):
            return True
        if history.get("watcher_job"):
            return True
        marker = self._drained_marker_mtime()
        return marker is not None and marker > float(fired_at)

    def _check_stall(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("stall")
        if cfg is None:
            return []
        emitted: list[dict[str, Any]] = []
        known = []
        for name in sorted(infos):
            info = infos[name]
            key = self._identity_key(name, info)
            gpus = mapped_gpus(info)
            act = activity.get(name) or {"active": False, "idle_min": 0.0}
            if act.get("active"):
                self.state.stall_armed[key] = True
                self.episodes.drop("stall", key)
            if gpus is None:
                known.append(name)
                continue
            if not gpus:
                continue  # CPU-only job: log_silent is the rule that applies
            silence_key = (f"{infos[name].get('started_at', '')}|"
                           f"{int(self.state.log_ts.get(key) or 0)}")
            episode = self.episodes.get("stall", key)
            if episode is None and key != name:
                # Legacy episode written before ids were used as keys.
                episode = self.episodes.get("stall", name)
            if episode and episode.get("key") == silence_key and episode.get("fired"):
                # The same silence a previous engine already reported.
                self.state.stall_armed[key] = False
            armed = self.state.stall_armed.get(key, True)
            idle_min = act.get("idle_min", 0.0)
            gpu_idle = all(int(util.get(gpu, 0)) == 0 for gpu in gpus)
            if armed and gpu_idle and idle_min >= float(cfg.get("stall_min") or 30.0):
                self.state.stall_armed[key] = False
                event = self._emit_rule(
                    "stall", now, idle_min=round(idle_min, 1),
                    gpus={name: gpus},
                    util={str(gpu): util.get(gpu, 0) for gpu in gpus},
                    evidence={"container": name, "gpus": gpus,
                              "container_id": key,
                              "util": {str(gpu): util.get(gpu, 0) for gpu in gpus},
                              "idle_min": round(idle_min, 1),
                              "stall_min": cfg.get("stall_min")},
                    log_tail=self._tail(name))
                if event:
                    self.episodes.put("stall", key, {"key": silence_key, "fired": True})
                    if key != name:
                        self.episodes.drop("stall", name)
                    emitted.append(event)
        self.state.unknown_gpus = known
        return emitted

    def _check_log_silent(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("log_silent")
        if cfg is None:
            return []
        emitted: list[dict[str, Any]] = []
        for name in sorted(infos):
            info = infos[name]
            key = self._identity_key(name, info)
            gpus = mapped_gpus(info)
            if gpus:
                continue  # GPU jobs are judged by stall; unknown mapping -> log_silent
            act = activity.get(name) or {"active": False, "idle_min": 0.0}
            if act.get("active"):
                self.state.silent_armed[key] = True
            armed = self.state.silent_armed.get(key, True)
            idle_min = act.get("idle_min", 0.0)
            if armed and idle_min >= float(cfg.get("silent_min") or 60.0):
                self.state.silent_armed[key] = False
                event = self._emit_rule(
                    "log_silent", now, idle_min=round(idle_min, 1),
                    evidence={"container": name, "idle_min": round(idle_min, 1),
                              "container_id": key,
                              "silent_min": cfg.get("silent_min")},
                    log_tail=self._tail(name))
                if event:
                    emitted.append(event)
        return emitted

    def _check_eta_exceeded(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("eta_exceeded")
        if cfg is None:
            return []
        expected = cfg.get("expected_min") or 120.0
        factor = float(cfg.get("factor") or 1.5)
        emitted: list[dict[str, Any]] = []
        for name in sorted(infos):
            started = parse_started_at(infos[name].get("started_at", ""))
            if started is None:
                continue
            start_key = infos[name].get("started_at", "")
            identity = self._identity_key(name, infos[name])
            if self.state.eta_started.get(identity) != start_key:
                self.state.eta_started[identity] = start_key
                self.state.eta_armed[identity] = True
            if isinstance(expected, dict):
                limit_min = float(expected.get(name, expected.get("default", 120.0)))
            else:
                limit_min = float(expected)
            limit_min *= factor
            run_min = (now - started) / 60.0
            if self.state.eta_armed.get(identity, True) and run_min > limit_min:
                self.state.eta_armed[identity] = False
                event = self._emit_rule(
                    "eta_exceeded", now,
                    evidence={"container": name, "running_min": round(run_min, 1),
                              "container_id": identity,
                              "limit_min": round(limit_min, 1), "factor": factor})
                if event:
                    emitted.append(event)
        return emitted

    def _check_early_error(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("early_error")
        if cfg is None:
            return []
        try:
            patterns = [re.compile(raw) for raw in cfg.get("patterns") or []]
        except re.error as err:
            print(f"monitor: bad early_error pattern: {err}", file=sys.stderr, flush=True)
            return []
        emitted: list[dict[str, Any]] = []
        for name in sorted(infos):
            fresh = (activity.get(name) or {}).get("fresh") or []
            if not fresh:
                continue
            cid = self._identity_key(name, infos[name])
            entry = self.episodes.get("early_error", cid)
            if entry is None:
                entry = {"started_at": str(infos[name].get("started_at") or ""),
                         "pattern": None, "count": 0, "fired": False}
                self.episodes.put("early_error", cid, entry)
            first_hit = None
            hits: list[str] = []
            for pattern in patterns:
                matched = [text for _, text in fresh if pattern.search(text)]
                if not matched:
                    continue
                entry["count"] = int(entry.get("count") or 0) + len(matched)
                if entry.get("pattern") is None:
                    entry["pattern"] = pattern.pattern
                    first_hit = pattern.pattern
                    hits = matched
            # Mirror into the in-memory counters for status output and tests.
            self.state.early_armed[cid] = {"started_at": entry.get("started_at", ""),
                                           "patterns": [], "pattern": entry.get("pattern"),
                                           "count": int(entry.get("count") or 0)}
            if first_hit is None:
                self.episodes.put("early_error", cid, entry)
                continue
            if entry.get("fired"):
                # One early_error per container lifetime: later matches only count.
                self.episodes.put("early_error", cid, entry)
                continue
            event = self._emit_rule(
                "early_error", now,
                evidence={"container": name, "pattern": first_hit,
                          "matches": hits[-TAIL_LINES:],
                          "container_id": cid,
                          "match_count": int(entry.get("count") or 0)},
                log_tail=hits[-TAIL_LINES:])
            if event:
                entry["fired"] = True
                emitted.append(event)
            self.episodes.put("early_error", cid, entry)
        return emitted

    def _check_oom_killed(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("oom_killed")
        if cfg is None:
            return []
        emitted: list[dict[str, Any]] = []
        for name in sorted(infos):
            oom = bool(infos[name].get("oom_killed"))
            key = self._identity_key(name, infos[name])
            if not oom:
                self.state.oom_armed[key] = True
                continue
            if self.state.oom_armed.get(key, True):
                self.state.oom_armed[key] = False
                event = self._emit_rule("oom_killed", now,
                                        evidence={"container": name, "oom_killed": True,
                                                  "container_id": key})
                if event:
                    emitted.append(event)
        return emitted

    def _check_restarting(self, now, infos, util, activity, running) -> list[dict[str, Any]]:
        cfg = self._rule("restarting")
        if cfg is None:
            return []
        emitted: list[dict[str, Any]] = []
        for name in sorted(infos):
            restarting = bool(infos[name].get("restarting"))
            key = self._identity_key(name, infos[name])
            if not restarting:
                self.state.restart_armed[key] = True
                continue
            if self.state.restart_armed.get(key, True):
                self.state.restart_armed[key] = False
                event = self._emit_rule("restarting", now,
                                        evidence={"container": name, "restarting": True,
                                                  "container_id": key})
                if event:
                    emitted.append(event)
        return emitted

    def _check_watcher(self, now, *unused) -> list[dict[str, Any]]:
        cfg = self._rule("watcher_dead")
        if cfg is None:
            return []
        emitted: list[dict[str, Any]] = []
        watchers = self._watcher_configs(cfg)
        live_plans = set()
        for item in watchers:
            if self._watcher_pid_alive(item):
                key = self._plan_key(item)
                if key:
                    live_plans.add(key)
        for watcher in watchers:
            event = self._check_one_watcher(now, watcher, live_plans)
            if event:
                emitted.append(event)
        return emitted

    def _watcher_configs(self, base: dict[str, Any]) -> list[dict[str, Any]]:
        """One rule config per queue watcher; the flat keys are watcher ``main``."""
        raw = self.config.get("watchers")
        if isinstance(raw, list) and raw:
            merged: list[dict[str, Any]] = []
            for index, item in enumerate(raw):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or f"watcher{index}")
                entry = {**base}
                # The project config names the paths per watcher (watcher_pid_file,
                # watcher_pattern); the rule itself uses the shorter names.
                for key, target in (("watcher_pid_file", "pid_file"),
                                    ("heartbeat_file", "heartbeat_file"),
                                    ("drained_file", "drained_file"),
                                    ("queue_log_file", "queue_log_file"),
                                    ("watcher_pattern", "process_pattern"),
                                    ("plan_file", "plan_file"),
                                    ("status_file", "status_file"),
                                    ("job_log_glob", "job_log_glob")):
                    value = item.get(key)
                    if value:
                        entry[target] = value
                entry["name"] = name
                if any(entry.get(key) for key in ("pid_file", "heartbeat_file", "drained_file",
                                                   "queue_log_file", "plan_file", "status_file",
                                                   "job_log_glob")):
                    merged.append(entry)
            if merged:
                configs = merged
            else:
                configs = []
        else:
            configs = []
        if not configs and any(base.get(key) for key in
                               ("pid_file", "heartbeat_file", "drained_file", "queue_log_file",
                                "plan_file", "status_file", "job_log_glob")):
            configs = [{"name": "main", **base}]
        seen_names = {str(cfg.get("name") or "") for cfg in configs}
        seen_pids = {str(cfg.get("pid_file") or "") for cfg in configs}
        pattern = str(self.config.get("watcher_glob") or "")
        age = float(self.config.get("watcher_max_age_min") or WATCHER_MAX_AGE_MIN)
        if pattern:
            for discovered in discover_watchers(pattern, base, now=self.clock(),
                                               max_age_min=age):
                if discovered["name"] in seen_names or discovered["pid_file"] in seen_pids:
                    continue
                seen_names.add(discovered["name"])
                seen_pids.add(discovered["pid_file"])
                configs.append(discovered)
        return configs

    def _watcher_pid_alive(self, cfg: dict[str, Any]) -> bool:
        """Fresh read of the pid file: is this watcher running right now?"""
        path = str(cfg.get("pid_file") or "")
        if not path:
            return False
        try:
            raw = Path(path).read_text(encoding="utf-8").strip()
            pid = int(raw.split()[0]) if raw else None
        except (OSError, ValueError):
            pid = None
        if pid is None or not pid_alive(pid):
            return False
        pattern = str(cfg.get("process_pattern") or "")
        if pattern and not _pid_matches(self.runner, pid, pattern):
            return False
        return True

    def _plan_key(self, cfg: dict[str, Any]) -> str:
        """The plan file as one comparable string (empty if absent)."""
        path = str(cfg.get("plan_file") or "")
        if not path:
            return ""
        try:
            return " ".join(Path(path).read_text(encoding="utf-8",
                                                 errors="replace").split())
        except OSError:
            return ""

    def _plan_jobs(self, cfg: dict[str, Any]) -> list[str]:
        key = self._plan_key(cfg)
        jobs: list[str] = []
        seen: set[str] = set()
        for token in (key.split() if key else []):
            # Same non-job tokens the shadow mirror ignores (daemon._mirror).
            if token.startswith("#") or token in ("QUEUE_EMPTY", "plan", "default"):
                continue
            if token in seen:
                continue
            seen.add(token)
            jobs.append(token)
        return jobs

    def _pending_plan_jobs(self, cfg: dict[str, Any],
                           jobs: list[str] | None = None) -> list[str]:
        """Plan jobs without a terminal recorded status, in plan order.

        Status rows come from the same tables as ``_status_lookup``.  A job
        with no row yet, or with a non-terminal state (running, ...), is still
        pending; done/failed/timed_out/cancelled/skipped/unknown are not.
        """
        pending: list[str] = []
        for job in (self._plan_jobs(cfg) if jobs is None else jobs):
            row = self._status_lookup(job) or {}
            state_text = str(row.get("state") or "").strip().lower()
            if state_text in FINISHED_STATES:
                continue
            pending.append(job)
        return pending

    def _last_status_row(self, cfg: dict[str, Any]) -> dict[str, Any] | None:
        path = str(cfg.get("status_file") or "")
        if not path:
            return None
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as handle:
                handle.seek(max(0, size - STATUS_MAX_BYTES))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        rows = parse_status_rows(text)
        if not rows:
            return None
        last = rows[-1]
        job = str(_pick(last, ("job", "name", "container", "run")) or "")
        found = status_row(rows, job) if job else None
        return {"job": job,
                "exit_code": found.get("exit_code") if found else None,
                "state": found.get("state") if found else ""}

    def _engine_started(self) -> float | None:
        """When this monitor/daemon process started (meta written before the tick)."""
        try:
            meta = state.load_meta(self.directory) or {}
            raw = meta.get("started_at")
            return float(raw) if raw is not None else None
        except (TypeError, ValueError, OSError):
            return None

    def _check_one_watcher(self, now: float, cfg: dict[str, Any],
                           live_plans: set[str] | None = None
                           ) -> dict[str, Any] | None:
        """``watcher_dead`` for one watcher (D-232 semantics, per watcher since v8)."""
        name = str(cfg.get("name") or "main")
        pid_file = str(cfg.get("pid_file") or "")
        if not pid_file:
            return None
        # Fresh read every tick: a kill-first restart replaces the pid file, so the
        # pid seen on an earlier tick proves nothing about the watcher now.
        pid: int | None = None
        try:
            raw = Path(pid_file).read_text(encoding="utf-8").strip()
            pid = int(raw.split()[0]) if raw else None
        except (OSError, ValueError):
            pid = None
        pid_gone = pid is None or not pid_alive(pid)
        pattern = str(cfg.get("process_pattern") or "")
        if not pid_gone and pattern and not _pid_matches(self.runner, pid, pattern):
            pid_gone = True
        heartbeat_file = str(cfg.get("heartbeat_file") or "")
        heartbeat_age_min: float | None = None
        heartbeat_mtime: float | None = None
        if heartbeat_file:
            try:
                heartbeat_mtime = os.path.getmtime(heartbeat_file)
                heartbeat_age_min = (now - heartbeat_mtime) / 60.0
            except OSError:
                heartbeat_age_min = None
        max_age_min = float(cfg.get("max_age_min") or 10.0)
        # A death needs both halves: the pid gone AND a heartbeat older than
        # max_age_min.  A fresh heartbeat means a new watcher already runs; the pid
        # file is just stale until the next restart rewrites it.
        heartbeat_fresh = (bool(heartbeat_file) and heartbeat_age_min is not None
                           and heartbeat_age_min <= max_age_min)
        heartbeat_old = (not heartbeat_file or heartbeat_age_min is None
                         or heartbeat_age_min > max_age_min)
        marker = self._drained_marker(cfg)
        if not pid_gone:
            self.state.watcher_alive[name] = True
            self.state.watcher_armed = True
            self.state.watcher_restarted[name] = False
            self.state.drained_by[name] = False
            self.state.superseded[name] = False
            self.episodes.drop("watcher_dead", name)
            return None
        if marker.get("consistent"):
            # D-232: the queue watcher exited after draining the queue.  That is a
            # normal end, not a failure: it feeds queue_empty once per transition.
            self.state.watcher_alive[name] = True
            self.state.watcher_armed = True
            self.state.watcher_restarted[name] = False
            self.episodes.drop("watcher_dead", name)
            if not self.state.drained_by.get(name):
                self.state.drained_by[name] = True
                self.state.drained_seen = True
                self._feed_queue_empty(now)
            return None
        # A discovered watcher has no history here, so a fresh heartbeat with a
        # dead pid is its death, not a restart in progress.  An explicit watcher
        # keeps the D-232 reading: a kill-first restart looks the same.
        seen_before = bool(self.state.watcher_alive.get(name)) or not cfg.get("discovered")
        if heartbeat_fresh and not heartbeat_old and seen_before:
            # Kill-first restart: the pid is gone from the file we just read while
            # the heartbeat is still fresh.  Not a death; log it, wake nobody.
            self.state.watcher_alive[name] = True
            self.state.watcher_armed = True
            self.state.drained_by[name] = False
            if not self.state.watcher_restarted.get(name):
                self.state.watcher_restarted[name] = True
                print(f"monitor: watcher {name} restarted (pid {pid} gone from {pid_file}, "
                      f"heartbeat {round(heartbeat_age_min, 1)} min fresh)", file=sys.stderr,
                      flush=True)
            return None
        self.state.watcher_restarted[name] = False
        self.state.drained_by[name] = False
        plan_key = self._plan_key(cfg)
        if plan_key and plan_key in (live_plans or set()):
            # A dead dir whose plan is exactly a live watcher's plan is a leftover
            # of an earlier setup (runlogs_e5l vs runlogs_wa2): log, never wake.
            self.state.watcher_armed = False
            self.episodes.drop("watcher_dead", name)
            if not self.state.superseded.get(name):
                self.state.superseded[name] = True
                print(f"monitor: watcher {name} superseded (dead; plan matches a "
                      f"live watcher); no wake", file=sys.stderr, flush=True)
            return None
        self.state.superseded[name] = False
        death_key = f"{pid or 0}|{int(heartbeat_mtime) if heartbeat_mtime is not None else 0}"
        dead_episode = self.episodes.get("watcher_dead", name)
        if dead_episode and dead_episode.get("key") == death_key \
                and dead_episode.get("fired"):
            # Same death a previous engine already reported: stay quiet until the
            # watcher actually comes back (alive) or dies again with a new pid.
            self.state.watcher_armed = False
            return None
        self.state.watcher_alive[name] = False
        self.state.watcher_armed = False
        plan_jobs = self._plan_jobs(cfg)
        pending_jobs = self._pending_plan_jobs(cfg, plan_jobs)
        event = self._emit_rule(
            "watcher_dead", now,
            evidence={"watcher": name, "pid_file": pid_file, "pid": pid, "alive": False,
                      "heartbeat_age_min": (round(heartbeat_age_min, 1)
                                            if heartbeat_age_min is not None else None),
                      "heartbeat_at": (iso_utc(heartbeat_mtime)
                                       if heartbeat_mtime is not None else None),
                      "dead_before_started": bool(
                          heartbeat_mtime is not None
                          and self._engine_started() is not None
                          and heartbeat_mtime < self._engine_started()),
                      "plan_jobs": plan_jobs,
                      "pending_jobs": pending_jobs[:digest.WATCHER_PENDING_SHOWN],
                      "pending_count": len(pending_jobs),
                      "last_job": self._last_status_row(cfg),
                      "max_age_min": cfg.get("max_age_min"),
                      "process_pattern": pattern,
                      "drained_marker": marker,
                      "queue_log_tail": self._tail_lines(
                          str(cfg.get("queue_log_file") or ""), 5)})
        if event:
            self.episodes.put("watcher_dead", name,
                              {"key": death_key, "fired": True, "pid": pid,
                               "pid_file": pid_file})
        return event

    def _drained_marker(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """README D-232: a drained-exit marker, consistent with heartbeat/queue log.

        The marker alone is not enough: it must match the last heartbeat
        (``marker mtime >= heartbeat mtime - 60 s``) or the last non-empty line of
        the queue log must be ``QUEUE_EMPTY``.  Anything else is reported as an
        arbitrary watcher death.
        """
        info: dict[str, Any] = {"present": False, "mtime": None, "consistent": False}
        path = str(cfg.get("drained_file") or "")
        marker_mtime: float | None = None
        if path and Path(path).exists():
            info["present"] = True
            try:
                marker_mtime = os.path.getmtime(path)
            except OSError:
                marker_mtime = None
            if marker_mtime is not None:
                info["mtime"] = iso_utc(marker_mtime)
        heartbeat_file = str(cfg.get("heartbeat_file") or "")
        if marker_mtime is not None and heartbeat_file:
            try:
                if marker_mtime >= os.path.getmtime(heartbeat_file) - 60.0:
                    info["consistent"] = True
                    info["consistent_by"] = "heartbeat"
            except OSError:
                pass
        if not info["consistent"]:
            tail = self._tail_lines(str(cfg.get("queue_log_file") or ""), 1)
            if tail and tail[-1].strip() == "QUEUE_EMPTY":
                info["consistent"] = True
                info["consistent_by"] = "queue_log"
        return info

    def _tail_lines(self, path: str, count: int,
                    max_bytes: int = digest.KEY_SCAN_BYTES) -> list[str]:
        """Read-only tail of a log path named by the rules file."""
        if not path:
            return []
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as handle:
                handle.seek(max(0, size - max_bytes))
                data = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return []
        lines = [line.rstrip() for line in data.splitlines() if line.strip()]
        return lines[-count:]

    def _job_log(self, job: str) -> str:
        if not job:
            return ""
        for pattern in self._watcher_sources("job_log_glob"):
            path = pattern.replace("{job}", job)
            if os.path.isfile(path):
                return path
        return ""

    def _watcher_sources(self, key: str) -> list[str]:
        """The project-wide path plus one per watcher, without duplicates."""
        paths = [str(self.config.get(key) or "")]
        base = self._rule("watcher_dead") or {}
        for cfg in self._watcher_configs(base):
            paths.append(str(cfg.get(key) or ""))
        return [path for path in dict.fromkeys(paths) if path]

    def _status_lookup(self, job: str) -> dict[str, Any] | None:
        row, _path = self._status_lookup_path(job)
        return row

    def _status_lookup_path(self, job: str) -> tuple[dict[str, Any] | None, str]:
        if not job:
            return None, ""
        for path in self._watcher_sources("status_file"):
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as handle:
                    handle.seek(max(0, size - STATUS_MAX_BYTES))
                    text = handle.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            row = status_row(parse_status_rows(text), job)
            if row:
                return row, path
        return None, ""

    def _die_code(self, name: str) -> int | None:
        """Exit code recorded by ``docker events … die`` for a container name."""
        try:
            record = self.die(name) or {}
        except Exception:  # noqa: BLE001 - a lookup must not stop the tick
            return None
        raw = record.get("exit") if isinstance(record, dict) else None
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _die_at(self, name: str) -> float | None:
        """Actual ``docker events … die`` time, distinct from the poll tick."""
        try:
            record = self.die(name) or {}
        except Exception:  # noqa: BLE001 - a lookup must not stop the tick
            return None
        return _epoch_seconds(record.get("at")) if isinstance(record, dict) else None

    def _expect_min(self, job: str) -> float:
        """The job family's expected wall time, for the "finished too fast" note."""
        if not job:
            return 0.0
        from wakey import project as project_mod

        try:
            family, _matched = project_mod.family_for_name(self.config, job)
        except Exception:  # noqa: BLE001 - a bad name must not stop the tick
            return 0.0
        entry = (self.config.get("families") or {}).get(family) or {}
        try:
            return float(entry.get("expect_min") or 0.0)
        except (TypeError, ValueError):
            return 0.0


    def _feed_queue_empty(self, now: float) -> None:
        """A drained watcher proves the queue is empty: let queue_empty fire once."""
        cfg = self._rule("queue_empty")
        if cfg is None or self.state.containers:
            return
        queued = self.episodes.get("queue_empty")
        if queued and queued.get("fired"):
            return  # a previous engine already reported this empty stretch
        span = float(cfg.get("empty_min") or 10.0)
        self.state.empty_since = now - span * 60.0
        self.state.armed_empty = True
        self.episodes.set("queue_empty", {"started_at": float(self.state.empty_since),
                                          "fired": False, "reason": "drained"})

    def _check_disk(self, now, *unused) -> list[dict[str, Any]]:
        cfg = self._rule("disk_low")
        if cfg is None:
            return []
        path = str(cfg.get("path") or "/")
        threshold = float(cfg.get("min_free_gb") or 50.0)
        try:
            free = df_free_gb(self.runner, path)
        except MonitorError as err:
            print(f"monitor: {err}", file=sys.stderr, flush=True)
            return []
        if free >= threshold:
            self.state.disk_armed = True
            return []
        if not self.state.disk_armed:
            return []
        self.state.disk_armed = False
        event = self._emit_rule(
            "disk_low", now,
            evidence={"path": path, "free_gb": round(free, 1),
                      "min_free_gb": threshold})
        return [event] if event else []

    def _check_results(self, now, *unused) -> list[dict[str, Any]]:
        cfg = self._rule("results_ready")
        if cfg is None:
            return []
        matches: list[str] = []
        for pattern in cfg.get("globs") or []:
            matches.extend(sorted(globmod.glob(str(pattern), recursive=True)))
        matches = sorted(set(matches))
        if not matches:
            self.state.results_armed = True
            return []
        if not self.state.results_armed:
            return []
        self.state.results_armed = False
        event = self._emit_rule(
            "results_ready", now,
            evidence={"globs": list(cfg.get("globs") or []),
                      "matched": matches[:TAIL_LINES],
                      "count": len(matches)})
        return [event] if event else []

    def _exit_ledger(self) -> dict[str, dict[str, Any]]:
        """Project-level one-exit ledger, keyed by Docker's container id."""
        bucket = self.episodes.data.get("container_exits")
        if not isinstance(bucket, dict) or "fired" in bucket:
            bucket = {}
            self.episodes.data["container_exits"] = bucket
        return bucket

    @staticmethod
    def _id_key(container_id: str) -> str:
        """Use the full id when Docker gave one; a name is only a last resort."""
        value = str(container_id or "").strip().lower()
        if value.startswith("sha256:"):
            value = value[len("sha256:"):]
        return value or ""

    # The daemon uses the same normalisation for queue and exit identities.

    def _exit_key(self, container: str, *, info: dict[str, Any] | None = None,
                  die_id: str = "", row: dict[str, Any] | None = None) -> str:
        raw = ""
        if info:
            raw = str(info.get("id") or "")
        if not raw:
            raw = str(die_id or "")
        if not raw and row:
            raw = str(row.get("container_id") or "")
        key = self._id_key(raw)
        return key if key else f"name:{container}"

    @staticmethod
    def _stream_text(value: Any) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value or "")

    @staticmethod
    def _finish_exit_claim(record: dict[str, Any], event: dict[str, Any]) -> None:
        """Mark a persisted claim done once its event was handed to the writer."""
        record["status"] = "done"
        record["seq"] = event.get("seq")
        if event.get("id"):
            record["id"] = event.get("id")
        record.pop("pending_event", None)

    def _recover_pending_exits(self, *, now: float | None = None) -> None:
        """Resolve exit claims left pending by a crash between save and append.

        A pending claim already in ``events.jsonl`` (matched by its unique
        ``exit_claim`` marker) is only marked done.  One without a matching line
        is published now, using the payload saved before the crash.  Thus the
        claim-before-append ordering is at-least-once across a crash, while the
        durable event log makes the retry once-only.
        """
        ledger = self._exit_ledger()
        pending: dict[str, tuple[dict[str, Any], dict[str, Any] | None, bool]] = {}
        for entry in ledger.values():
            if not isinstance(entry, dict):
                continue
            event = entry.get("pending_event")
            entry_token = str(entry.get("claim_id") or "")
            if (entry.get("status") == "pending" and entry_token
                    and isinstance(event, dict)):
                pending[entry_token] = (entry, None, False)
            correction = entry.get("correction")
            correction_token = (str(correction.get("claim_id") or "")
                                if isinstance(correction, dict) else "")
            if (isinstance(correction, dict) and correction.get("status") == "pending"
                    and correction_token
                    and isinstance(correction.get("pending_event"), dict)):
                pending[correction_token] = (correction, entry, True)
        if not pending:
            return

        found: dict[str, dict[str, Any]] = {}
        try:
            with open(state.stream_path(), "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    try:
                        seen = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(seen, dict):
                        continue
                    token = str(seen.get("exit_claim") or "")
                    if token in pending and token not in found:
                        found[token] = seen
                        if len(found) == len(pending):
                            break
        except OSError:
            pass

        for token, (record, parent, correcting) in pending.items():
            event = found.get(token)
            if event is None:
                # The saved payload predates digest/default enrichment and is a
                # fresh dict after JSON load; publishing mutates only this copy.
                event = self._publish_rule(record["pending_event"],
                                           float(record.get("pending_at")
                                                 or record.get("emitted_at")
                                                 or now or self.clock()))
            else:
                # Do not publish: the previous process died after the durable
                # append but before it could flip the ledger to done.
                pass
            self._finish_exit_claim(record, event)
            if correcting and parent is not None:
                record["at"] = float(record.get("pending_at") or now or self.clock())
                record["label"] = str(event.get("label") or parent.get("label") or "")
                record.pop("pending_at", None)
            self.episodes.touch()
            self.episodes.save()

    def emit_container_exit(self, now: float, container: str, job: str = "", *,
                            info: dict[str, Any] | None = None,
                            probe: bool = True,
                            status: dict[str, Any] | None = None,
                            status_path: str | None = None,
                            die_code: int | None = None,
                            die_at: Any = None,
                            die_id: str = "",
                            started_at: Any = None,
                            scan: list[str] | None = None,
                            streams: tuple[Any, Any, Any] | None = None,
                            row: dict[str, Any] | None = None,
                            note: str = "", source: str = "",
                            label: str | None = None,
                            correction_of: Any = _MISSING,
                            previous: str = "",
                            extra: dict[str, Any] | None = None
                            ) -> dict[str, Any] | None:
        """The only publisher of ``container_exited``.

        Reconcile, the live monitor, daemon close and a late correction all
        enter here.  If Docker still has the container we inspect it and read
        both log streams; die/TSV/job-log evidence is used only after inspect
        says the container is gone.  The durable ledger lives in the project's
        episode file and is keyed by the Docker container id, so a restart
        cannot turn the same exit into a second wake.
        """
        job = str(job or "")
        if not job:
            job = job_name_for(container, str(self.config.get("container_to_job") or ""))
        if info is None and probe:
            try:
                info = inspect_container(self.runner, container)
            except Exception:  # noqa: BLE001 - optional probe; gone is a valid answer
                info = None
        if info is not None and info.get("running"):
            return None
        try:
            raw_die = self._die_for(
                container, str((info or {}).get("id") or die_id or ""), row)
        except Exception:  # noqa: BLE001 - a lookup must not stop the exit path
            raw_die = {}
        if not isinstance(raw_die, dict):
            raw_die = {}
        if die_code is None:
            die_code = _as_int(raw_die.get("exit"))
        if die_at is None:
            die_at = _epoch_seconds(raw_die.get("at"))
        if not die_id:
            die_id = str(raw_die.get("id") or "")
        if row is None and self.exit_row is not None:
            try:
                try:
                    row = self.exit_row(
                        container, job,
                        str((info or {}).get("id") or die_id or ""))
                except TypeError:
                    row = self.exit_row(container, job)
            except Exception:  # noqa: BLE001 - a broken queue row cannot stop a wake
                row = None
        started_at = started_at or (info.get("started_at") if info else None) \
            or self._started_by_name.get(container)
        job_log = self._job_log(job)
        if status is None and (info is None or info.get("exit_code") is None):
            status, status_path = self._status_lookup_path(job)
        elif status is not None and status_path is None:
            status_path = str(self.config.get("status_file") or "")
        status_path = status_path or ""
        status = status or {}

        # Logs are part of the inspect evidence: only read them from Docker
        # while the container exists.  A daemon row is archived before its
        # container is removed; an adopted row is archived here as well.
        log_error = ""
        archive = row.get("container_logs") if isinstance(row, dict) else None
        archive_error = str((row or {}).get("container_logs_error") or "")
        if info is not None and not archive and not archive_error:
            if row is not None and self.archive_exit is not None:
                if streams is None:
                    proc = self.runner.run(["docker", "logs", container])
                    streams = (proc.returncode, proc.stdout, proc.stderr)
                rc, stdout, stderr = streams
                out_text = self._stream_text(stdout)
                err_text = self._stream_text(stderr)
                if rc != 0:
                    log_error = (f"docker logs rc={rc}: "
                                 f"{' '.join((err_text or out_text).split())[-240:]}")
                else:
                    scan = digest.clip_lines((out_text + err_text).splitlines())
                    self.archive_exit(row, 0, stdout, stderr)
                    archive = row.get("container_logs")
                    archive_error = str(row.get("container_logs_error") or "")
            elif scan is None:
                scan = self._scan(container)
        if info is None:
            scan = scan if scan is not None else (
                self._tail_lines(job_log, digest.KEY_SCAN_LINES) if job_log else [])
        else:
            scan = list(scan or [])

        resolved = resolve_finished(
            container, job, info=info, die_code=die_code,
            status=status if status else None, status_path=status_path,
            scan=scan, job_log=job_log, removed=info is None,
            started_at=started_at, die_at=die_at, tick=now)
        key = self._exit_key(container, info=info, die_id=die_id, row=row)
        ledger = self._exit_ledger()
        correcting = correction_of is not _MISSING
        existing = ledger.get(key)
        if correcting and existing is None:
            # Upgrade path: an unknown emitted just before the ledger existed
            # can still be corrected once, without opening a second ordinary
            # exit event for that container.
            matches = [entry for entry in ledger.values()
                       if isinstance(entry, dict)
                       and str(entry.get("container") or "") == container
                       and str(entry.get("job") or "") == job]
            existing = matches[-1] if matches else None
            if existing is not None:
                key = str(next(k for k, v in ledger.items() if v is existing))
        if correcting:
            if existing is not None and existing.get("correction"):
                return None
        elif existing is not None:
            return None

        evidence: dict[str, Any] = {
            "container": container, "job": job,
            "exit_code": resolved["exit_code"], "status": resolved["state"],
            "source": resolved["source"] or source,
        }
        immutable_id = "" if key.startswith("name:") else key
        if immutable_id:
            evidence["container_id"] = immutable_id
        if info is not None:
            evidence.update({"started_at": info.get("started_at"),
                             "finished_at": info.get("finished_at")})
            if info.get("oom_killed"):
                evidence["oom_killed"] = True
        if resolved["exit_source"]:
            evidence["exit_source"] = resolved["exit_source"]
        if resolved["status_time_utc"]:
            evidence["status_time_utc"] = resolved["status_time_utc"]
        if resolved["duration_s"] is not None:
            evidence["duration_s"] = resolved["duration_s"]
        if resolved["ended_at"] is not None:
            evidence["ended_at"] = resolved["ended_at"]
        if resolved["note"] and not note:
            evidence["note"] = resolved["note"]
        elif note:
            evidence["note"] = note
        if early := self.state.early_armed.pop(
                self._id_key(str((info or {}).get("id") or "")) or "", None):
            count = int((early or {}).get("count") or 0)
            if count:
                evidence["early_error_matches"] = count
        if isinstance(archive, dict):
            evidence.update(archive)
        if archive_error:
            evidence["logs_error"] = archive_error
        if log_error:
            evidence["logs_error"] = log_error
        if extra:
            evidence.update({k: v for k, v in extra.items() if v is not None})
        expect = self._expect_min(job)
        if not expect and isinstance(row, dict):
            try:
                expect = float(row.get("expect_min") or 0.0)
            except (TypeError, ValueError):
                expect = 0.0
        if expect:
            evidence["expect_min"] = expect
        out_label = label or resolved["label"]
        if correcting:
            evidence.update({"correction": True, "correction_of": correction_of,
                             "previous": previous or "unknown",
                             "note": note or "correction: previously reported unknown"})

        claim_id = os.urandom(16).hex()
        prepared = self._prepare_rule(
            "container_exited", now, label=out_label, job=job,
            job_name=job, log=job_log or "", evidence=evidence,
            source=resolved["source"] or source,
            log_tail=resolved["scan"][-TAIL_LINES:], log_scan=resolved["scan"],
            exit_claim=claim_id)
        if prepared is None:
            return None

        entry = {"container_id": "" if key.startswith("name:") else key,
                 "container": container, "job": job, "emitted_at": float(now),
                 "label": out_label, "source": resolved["source"] or source,
                 "claim_id": "" if correcting else claim_id,
                 "status": "done" if correcting else "pending",
                 "pending_event": None if correcting else prepared}
        corr_record: dict[str, Any] | None = None
        dest: dict[str, Any] | None = None
        if correcting:
            dest = existing if existing is not None else {}
            corr_record = {"pending_at": float(now), "of": correction_of,
                           "label": out_label, "status": "pending",
                           "claim_id": claim_id, "pending_event": prepared}
            dest["correction"] = corr_record
            if existing is None:
                dest.update(entry)
                ledger[key] = dest
        else:
            ledger[key] = entry
        self.episodes.touch()
        # Durable claim: the event payload is saved before the append.  A crash
        # before or after the append is resolved on the next start by checking
        # events.jsonl for this claim's unique marker.
        self.episodes.save()

        # No rollback on an emit exception: the durable pending claim is what
        # lets the next start finish the append that did not happen.
        event = self._publish_rule(prepared, now)
        if correcting and dest is not None and corr_record is not None:
            self._finish_exit_claim(corr_record, event)
            corr_record["at"] = float(now)
            corr_record["label"] = out_label
            corr_record.pop("pending_at", None)
            dest["correction"] = corr_record
        else:
            self._finish_exit_claim(entry, event)
        self.episodes.touch()
        self.episodes.save()
        return event

    def emit_status_exit(self, now: float, container: str, job: str,
                         status: dict[str, Any] | None = None, *,
                         source: str = "", note: str = "",
                         started_at: Any = None,
                         die_at: Any = None,
                         die_code: int | None = None,
                         die_id: str = "",
                         row: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Status-file entry point; the shared emitter upgrades it to inspect."""
        return self.emit_container_exit(
            now, container, job, status=status, source=source, note=note,
            started_at=started_at, die_code=die_code, die_at=die_at,
            die_id=die_id, row=row)

    def _check_container_exited(self, now: float, matching: list[str],
                                seen: dict[str, dict[str, Any]] | None = None
                                ) -> list[dict[str, Any]]:
        """Publish exits by container id, including same-name replacements.

        ``docker ps`` only exposes a name.  The inspect snapshots taken right
        after it carry the id.  Compare both with last poll: a name now owned by
        a different id means the old run ended, even though the name never
        disappeared from ``docker ps``.
        """
        previous = list(self.state.running)
        previous_ids = {str(k): self._id_key(str(v or ""))
                        for k, v in dict(self.state.running_ids or {}).items()}
        previous_info = {str(k): dict(v) for k, v in dict(self.state.running_info or {}).items()
                         if isinstance(v, dict)}
        observed = seen if seen is not None else {}
        running = {name: info for name, info in observed.items() if info.get("running")}
        observed_ids = {name: self._identity_key(name, info)
                        for name, info in observed.items()}
        current_ids = {name: self._identity_key(name, info)
                       for name, info in running.items()}
        # Names are display labels.  A Docker rename must not end a live id.
        live_id_set = set(current_ids.values())
        self.state.running = list(running)
        self.state.running_ids = dict(current_ids)
        self.state.running_info = {
            cid: dict(running[name]) for name, cid in current_ids.items()
        }
        if self._rule("container_exited") is None:
            return []
        strip_spec = str(self.config.get("container_to_job") or "")
        emitted: list[dict[str, Any]] = []
        for name in previous:
            old_cid = previous_ids.get(name, "")
            if old_cid and name not in observed:
                # The name vanished from docker ps.  One inspect distinguishes a
                # stopped container that is still the recorded id from a name
                # reused by a newcomer (the latter was already in docker ps).
                try:
                    prober = inspect_container(self.runner, name)
                    if self._identity_key(name, prober) == old_cid:
                        observed[name] = prober
                except MonitorError:
                    pass
            info = running.get(name)
            new_cid = current_ids.get(name, "")
            if old_cid and old_cid in live_id_set:
                # Same immutable id (possibly renamed): still the same run.
                continue
            if not old_cid and info is not None:
                # Upgrade from a monitor.json written before ids were kept.
                old_cid = self._identity_key(name, info)
                if new_cid == old_cid:
                    continue
            if self._skip_exit_for(name, old_cid or new_cid):
                continue
            job = job_name_for(name, strip_spec)
            exit_info: dict[str, Any] | None = None
            if (old_cid and observed.get(name) is not None
                    and self._identity_key(name, observed[name]) == old_cid):
                exit_info = dict(observed[name])
                started = self._started_by_name.get(name)
                event = self.emit_container_exit(
                    now, name, job, info=exit_info,
                    started_at=(exit_info.get("started_at")
                                or (iso_utc(started) if started else None)))
            elif old_cid:
                prior = previous_info.get(old_cid)
                started = self._started_by_name.get(name)
                # Never hand the replacement's inspect data to the old row, and
                # do not pretend this is a still-inspectable container: Docker
                # accepted it under an old alias only.  With info=None the
                # emitter uses status/die/job-log evidence and never probes the
                # newcomer's logs merely because the display name was reused.
                event = self.emit_container_exit(
                    now, name, job, info=None, probe=False, die_id=old_cid,
                    started_at=((prior or {}).get("started_at")
                                or (iso_utc(started) if started else None)))
            elif info is not None or (seen is not None and name in seen):
                event = self.emit_container_exit(
                    now, name, job, info=observed.get(name), probe=False)
            else:
                event = self.emit_container_exit(now, name, job)
            if event:
                emitted.append(event)
            elif not old_cid and name not in running:
                # inspect may have raced docker ps: keep tracking it if it is
                # a live container, not merely a duplicate of an old exit.
                try:
                    info_now = inspect_container(self.runner, name)
                    if info_now.get("running"):
                        self.state.running.append(name)
                        self.state.running_ids[name] = self._identity_key(name, info_now)
                        self.state.running_info[self.state.running_ids[name]] = dict(info_now)
                except MonitorError:
                    pass
        return emitted

    def _report_vanished(self, now: float, name: str, job: str,
                         job_log: str, *, die_code: int | None = None,
                         status: dict[str, Any] | None = None,
                         status_path: str = "") -> list[dict[str, Any]]:
        """Compatibility wrapper: a removed container also uses the emitter."""
        del job_log
        event = self.emit_container_exit(
            now, name, job, probe=False, die_code=die_code, die_at=self._die_at(name),
            status=status, status_path=status_path)
        return [event] if event else []

    # -- loop --------------------------------------------------------------

    def run(self) -> int:
        previous: Any = None
        if threading.current_thread() is threading.main_thread():
            try:
                previous = signal.signal(signal.SIGTERM, _handle_sigterm)
            except (ValueError, OSError):
                previous = None
        try:
            self._start_meta()
            guard.audit("monitor-start",
                        f"id={self.job_id} target={self.config.get('target')} "
                        f"rules={rules.rules_summary(self.config)}")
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
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)


def _handle_sigterm(signum: int, frame: Any) -> None:  # noqa: ARG001
    """Turn SIGTERM into a clean exit so the monitor meta is finalised."""
    raise MonitorStopped("SIGTERM")


def _pid_matches(runner: Runner, pid: int | None, pattern: str) -> bool:
    if pid is None:
        return False
    proc = runner.run(["ps", "-p", str(pid), "-o", "args="])
    if proc.returncode != 0:
        return False
    return bool(pattern) and pattern in _text(proc)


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
    """Human-readable status: running/stopped monitors, per-rule wake counts."""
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
        wakes = data.get("rule_wakes") or {}
        totals: dict[str, int] = {}
        for name, stamps in wakes.items():
            totals[name.split("|", 1)[0]] = totals.get(name.split("|", 1)[0], 0) + len(stamps or [])
        fired = ", ".join(f"{name}={count}" for name, count in sorted(totals.items())
                          if count)
        rows.append(f"monitor {meta['id']} status={status} "
                    f"target={meta.get('target', '')} "
                    f"regex={(meta.get('params') or {}).get('name_regex', '')} "
                    f"rules={(meta.get('params') or {}).get('rules', '')} "
                    f"containers={len(data.get('containers') or [])}"
                    + (f" wakes[{fired}]" if fired else "") + note)
    return "\n".join(rows) if rows else "no monitors"


def finalize(job_id: str, status: str = "stopped", reason: str = "") -> dict[str, Any]:
    """Mark a monitor's meta final after its process is gone.

    Used by ``wakey monitor --finalize`` (and the remote form) to repair a meta
    left at ``status=running`` by a hard exit.  It appends no wake event: a stale
    meta is bookkeeping, not a result.  Refuses when the process still lives.
    """
    directory = state.job_dir(job_id)
    meta = state.load_meta(directory)
    if not meta:
        raise MonitorError(f"unknown monitor {job_id}")
    if meta.get("kind") != "monitor":
        raise MonitorError(f"{job_id} is not a monitor")
    if pid_alive(meta.get("pid"), meta.get("pid_start")):
        raise MonitorError(f"monitor {job_id} is still running (pid {meta.get('pid')})")
    now = _wall_clock()
    meta.update({"status": status, "heartbeat_at": now, "ended_at": now})
    state.save_meta(directory, meta)
    guard.audit("monitor-stop", f"id={job_id} status={status} reason={reason or 'finalize'}")
    return meta


def find_running_monitor(target: str, name_regex: str) -> dict[str, Any] | None:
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


def running_engine(project_name: str, kind: str) -> dict[str, Any] | None:
    """A live rules engine (``monitor`` or ``daemon``) for one project."""
    if not project_name:
        return None
    try:
        directories = sorted(state.jobs_dir().iterdir())
    except OSError:
        return None
    for directory in directories:
        if not (directory / "meta.json").is_file():
            continue
        meta = state.load_meta(directory) or {}
        if str(meta.get("kind") or "") != kind:
            continue
        if str(meta.get("project") or "") != project_name:
            continue
        if str(meta.get("status") or "") != "running":
            continue
        if pid_alive(meta.get("pid"), meta.get("pid_start")):
            return meta
    return None


def run(monitor_ref: str, *, name_regex: str = "", exclude: list[str] | None = None,
        empty_min: float = 10.0, stall_min: float = 30.0, poll: float = 60.0,
        target: str = "", project: str = "", rules_path: str = "") -> int:
    """Entry point used by ``wakey monitor`` on the server."""
    if rules_path:
        try:
            config = rules.load_rules_file(rules_path)
        except rules.RulesError as err:
            print(f"monitor: {err}", file=sys.stderr)
            return 3
    else:
        config = {"name_regex": name_regex, "exclude": list(exclude or []),
                  "empty_min": float(empty_min), "stall_min": float(stall_min),
                  "poll": float(poll), "target": target, "project": project}
    project_name = str(config.get("project") or project or "")
    engine = running_engine(project_name, "daemon")
    if engine is not None:
        print(f"monitor: project {project_name!r} already has a daemon running as "
              f"{engine.get('id')}; one rules engine per project (stop the daemon first)",
              file=sys.stderr)
        return 3
    existing = find_running_monitor(config.get("target", ""), config.get("name_regex", ""))
    if existing is not None and existing.get("id") != monitor_ref:
        print(f"monitor: a monitor for target={config.get('target')} "
              f"regex={config.get('name_regex')} already runs as {existing.get('id')}; "
              f"only one monitor per project is allowed", file=sys.stderr)
        return 3
    return Monitor(config, monitor_ref).run()


_id_key = Monitor._id_key
