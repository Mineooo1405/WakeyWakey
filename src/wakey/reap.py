"""Reap jobs that can no longer make progress (app closed, container gone).

Measured on Windows: a normal Host quit cleans up every process spawned from
its shell tool (python, a renamed python copy and a cmd loop all died at the
same second), so a long job loses its supervisor when the app closes and its
meta stays ``running`` forever — nothing ever wakes anyone. The reaper turns
that invisible state into exactly one wake event on the normal wake path,
keyed by a heartbeat the supervisor refreshes every couple of seconds (so a
recycled pid cannot make a dead job look alive).

On the lab the same code runs against ``/proc`` (with a start-time guard) and
``docker inspect``: a container that exited publishes its real result if the
supervisor missed it; a container that vanished is ``lost``.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from wakey import docker, events, state, supervisor
from wakey.classify import classify
from wakey.digest import build_digest, render_digest
from wakey.util import FileLock, pid_alive, tail_lines

STALE_SECONDS = 120.0
ERROR_LINE = "supervisor disappeared (job never reported a result)"
HINT = ("the app closed or the supervisor was killed; that worker is gone. "
        "rerun with --name so the wake cap keeps counting this loop")
CONTAINER_LOST_LINE = "container disappeared (docker rm / daemon restart)"
CONTAINER_LOST_HINT = ("the workload is gone; rerun with --name so the wake cap "
                       "keeps counting this loop")

_FINALIZE_LOCK = ".finalize.lock"


def _heartbeat(meta: dict[str, Any], directory: Path) -> float | None:
    raw = meta.get("heartbeat_at") or meta.get("started_at")
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None
    try:
        return directory.stat().st_mtime
    except OSError:
        return None


def _supervisor_alive(meta: dict[str, Any]) -> bool:
    return pid_alive(meta.get("supervisor_pid"), meta.get("supervisor_start"))


def _worker_alive(meta: dict[str, Any]) -> bool:
    return pid_alive(meta.get("pid"), meta.get("pid_start"))


def _container_state(meta: dict[str, Any]) -> dict[str, Any] | None:
    name = str(meta.get("container") or "")
    return docker.inspect(name) if name else None


def stale_jobs(now: float | None = None, stale_s: float = STALE_SECONDS) -> list[Path]:
    """Jobs still marked running that are provably gone or stopped heartbeating.

    Dead supervisor *and* dead worker means the job cannot make progress, so it
    is reaped immediately — a quick app restart (heartbeat only seconds old)
    would otherwise leave it ``running`` forever. Heartbeat age only matters
    when some pid is alive, where it doubles as the pid-reuse guard.
    """
    now = time.time() if now is None else now
    result: list[Path] = []
    for directory in state.all_job_dirs():
        meta = state.load_meta(directory)
        if meta.get("status") not in ("starting", "running"):
            continue
        if meta.get("container"):
            container = _container_state(meta)
            if container is None or str(container.get("Status")) not in docker.LIVE_STATES:
                result.append(directory)
            continue
        if not _supervisor_alive(meta) and not _worker_alive(meta):
            result.append(directory)
            continue
        beat = _heartbeat(meta, directory)
        if beat is None or now - beat < stale_s:
            continue
        result.append(directory)
    return result


def _lost(directory: Path, meta: dict[str, Any], error_line: str, hint: str,
          label: str = "supervisor_lost") -> dict[str, Any]:
    now = time.time()
    started = float(meta.get("started_at") or now)
    duration = max(0.0, now - started)
    if _supervisor_alive(meta):
        meta["supervisor_state"] = "alive-but-silent"
    supervisor.finalize(directory, None, label, error_line, hint, duration,
                        status="lost", event_type="lost", meta=meta)
    return state.load_meta(directory)


def reap(directory: Path) -> dict[str, Any] | None:
    """Mark one vanished job (or missed container result) terminal, exactly once.

    Idempotent: a second call finds the ``lost``/``finished`` event and does
    nothing. Serialized against the supervisor's own finalization through the
    same ``.finalize.lock`` file, so a job never produces two wake events.
    """
    directory = Path(directory)
    meta = state.load_meta(directory)
    if not meta:
        return None
    with FileLock(directory / _FINALIZE_LOCK):
        meta = state.load_meta(directory)
        if meta.get("status") not in ("starting", "running"):
            return None
        existing = events.read_all(directory)
        if any(ev.get("type") in ("finished", "lost") for ev in existing):
            return None
        if meta.get("container"):
            return _reap_container(directory, meta)
        if not _supervisor_alive(meta) and not _worker_alive(meta):
            return _lost(directory, meta, ERROR_LINE, HINT)
        beat = _heartbeat(meta, directory)
        if beat is None or time.time() - beat < STALE_SECONDS:
            return None
        return _lost(directory, meta, ERROR_LINE, HINT)


def _reap_container(directory: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """A container job whose supervisor is gone: publish its real exit, or lost."""
    container = str(meta.get("container") or "")
    started = float(meta.get("started_at") or time.time())
    duration = max(0.0, time.time() - started)
    state_ = docker.inspect(container)
    if state_ is None:
        return _lost(directory, meta, CONTAINER_LOST_LINE, CONTAINER_LOST_HINT,
                     label="container_lost")
    if str(state_.get("Status")) in docker.LIVE_STATES:
        return _lost(directory, meta, ERROR_LINE, HINT, label="supervisor_lost")
    log_path = state.log_path(directory)
    try:
        with open(log_path, "ab") as fh:
            fh.write(docker.logs(container, tail=supervisor.TAIL_FOR_CONTAINER)
                     .encode("utf-8", "replace"))
    except OSError:
        pass
    code = docker.exit_code(state_)
    text = "\n".join(tail_lines(log_path, supervisor.TAIL_FOR_CLASSIFY))
    label, line, hint = classify(text, code, "finished")
    status = "success" if code == 0 else "failed"
    supervisor.finalize(directory, code, label, line, hint, duration, status=status,
                        meta=meta)
    return state.load_meta(directory)


def reap_all(now: float | None = None,
             stale_s: float = STALE_SECONDS) -> list[dict[str, Any]]:
    """Reap every stale job; return the metas that were marked terminal."""
    reaped = []
    for directory in stale_jobs(now=now, stale_s=stale_s):
        meta = reap(directory)
        if meta is not None:
            reaped.append(meta)
    return reaped
