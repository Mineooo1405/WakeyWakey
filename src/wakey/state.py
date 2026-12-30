"""State directory layout: jobs, logs, events, cursors."""
from __future__ import annotations

import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from wakey.util import read_json, write_json

ENV_HOME = "WAKEY_HOME"
DEFAULT_HOME = ".wakey"
# Overrides the install-home lookup below (tests, or a copy installed elsewhere).
ENV_INSTALL_HOME = "WAKEY_INSTALL_HOME"

ENV_MAX_WAIT = "WAKEY_MAX_WAIT"
DEFAULT_MAX_WAIT = 50.0

# The harness session that launched the job (recorded at launch time). The dsh
# plugin routes events back to exactly this session.
ENV_SESSION = "DSH_SESSION_ID"


def install_home() -> Path:
    """The home recorded next to the installed executable.

    ``WAKEY_HOME`` is set by the launcher on the server and by the dsh plugin on
    the laptop; a bare ``wakey.exe ...`` run from any working directory has no
    such variable.  Falling back to ``./.wakey`` then resolves against that
    directory (a DenseAnalysis session ran ``wakey remote daemon lab`` from
    ``D:\\workspace\\CD-QueryPredict`` and got ``unknown remote 'lab'``), so the
    fallback is the checkout the executable lives in, never the cwd.
    """
    override = os.environ.get(ENV_INSTALL_HOME)
    if override:
        return Path(os.path.expanduser(override)).resolve()
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if (parent / "pyproject.toml").is_file():
            return (parent / DEFAULT_HOME).resolve()
    return (Path.home() / DEFAULT_HOME).resolve()


def home() -> Path:
    raw = os.environ.get(ENV_HOME) or str(install_home())
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def jobs_dir() -> Path:
    return home() / "jobs"


def cursors_dir() -> Path:
    return home() / "cursors"


def job_dir(job_id: str) -> Path:
    return jobs_dir() / job_id


def log_path(directory: Path) -> Path:
    return Path(directory) / "job.log"


def events_path(directory: Path) -> Path:
    return Path(directory) / "events.jsonl"


def stream_path() -> Path:
    """Host-wide event stream: one JSON line per wake-worthy event, all jobs."""
    return home() / "events.jsonl"


def stream_lock_path() -> Path:
    return home() / ".events-stream.lock"


def streams_dir() -> Path:
    """Server-side stream leases: at most one live stream per laptop."""
    return home() / "streams"


def lease_path(client_host: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (client_host or "").strip()) or "unknown"
    return streams_dir() / f"{safe}.lease"


def stream_seq_path() -> Path:
    """Dense, host-wide sequence number for the event stream (duplicate detection)."""
    return home() / "events.seq"


def daemons_dir() -> Path:
    """Per-project daemon heartbeats: one file, rewritten every tick."""
    return home() / "daemons"


def daemon_path(project: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (project or "").strip()) or "unknown"
    return daemons_dir() / f"{safe}.json"


def episodes_path(project: str) -> Path:
    """Episode memory of the project engine, shared across restarts.

    The per-job ``monitor.json`` dies with the job id.  Episode state has to
    outlive it: a restarted engine must not announce an empty queue, a stall or
    a dead watcher that the previous engine already reported for the same
    episode.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (project or "").strip()) or "unknown"
    return daemons_dir() / f"{safe}.episodes.json"


def pending_unknown_path(project: str) -> Path:
    """Rows closed as unknown, per project, shared across daemon restarts.

    The daemon re-checks these for a few ticks: a container that was removed
    before its status row appeared can still be explained by the watcher's
    table a tick later (es750c_s0/s2, 2026-12-14), and that correction must
    survive a restart.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (project or "").strip()) or "unknown"
    return daemons_dir() / f"{safe}.unknown.json"


def read_daemons(now: float | None = None) -> list[dict[str, Any]]:
    """Read every heartbeat; ``age_s`` is None when the tick time is missing."""
    from wakey.util import pid_alive

    stamp = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    directory = daemons_dir()
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.json")):
        data = read_json(path, {}) or {}
        if not isinstance(data, dict) or not data.get("project"):
            continue
        last = data.get("last_tick_at")
        age = round(max(0.0, stamp - float(last)), 1) if isinstance(last, (int, float)) else None
        pid = data.get("pid")
        pid_start = data.get("pid_start")
        alive = (pid_alive(int(pid), int(pid_start))
                 if isinstance(pid, int) and isinstance(pid_start, int)
                 else pid_alive(int(pid)) if isinstance(pid, int) else None)
        from wakey import archives
        build = archives.running_build_id(int(pid)) if alive is True else ""
        out.append({
            "project": str(data.get("project")),
            "id": str(data.get("id") or ""),
            "status": str(data.get("status") or ""),
            "mode": str(data.get("mode") or ""),
            "shadow": bool(data.get("shadow")),
            "poll_s": data.get("poll_s"),
            "pid": pid,
            # A heartbeat survives a reboot, a pid does not identify the same
            # process afterwards.  Linux pid_start closes that reuse gap; it is
            # None on Windows, where pid_alive falls back to the pid alone.
            "pid_alive": alive,
            "build": build,
            "started_at": data.get("started_at"),
            "age_s": age,
            "target": str(data.get("target") or ""),
            "last_tick_at": last,
            "ticks": data.get("ticks"),
            "config_sha256": str(data.get("config_sha256") or ""),
            "config_generation": data.get("config_generation"),
            "reload_error": str(data.get("reload_error") or ""),
            "idle_since": data.get("idle_since"),
        })
    return out


def write_daemon_heartbeat(project: str, **fields: Any) -> Path:
    path = daemon_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(fields)
    payload.setdefault("project", project)
    payload["written_at"] = iso_now()
    write_json(path, payload)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def meta_path(directory: Path) -> Path:
    return Path(directory) / "meta.json"


def spec_path(directory: Path) -> Path:
    return Path(directory) / "spec.json"


def new_job_id() -> str:
    return "j" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def make_job_dir() -> Path:
    directory = job_dir(new_job_id())
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def load_meta(directory: Path) -> dict[str, Any]:
    return read_json(meta_path(directory), {}) or {}


def save_meta(directory: Path, meta: dict[str, Any]) -> None:
    write_json(meta_path(directory), meta)


def load_spec(directory: Path) -> dict[str, Any]:
    return read_json(spec_path(directory), {}) or {}


def save_spec(directory: Path, spec: dict[str, Any]) -> None:
    write_json(spec_path(directory), spec)


def all_job_dirs() -> list[Path]:
    root = jobs_dir()
    if not root.is_dir():
        return []
    dirs = [p for p in root.iterdir() if p.is_dir()]
    dirs.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    return dirs


def max_wait_default() -> float:
    raw = os.environ.get(ENV_MAX_WAIT)
    if not raw:
        return DEFAULT_MAX_WAIT
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_MAX_WAIT
