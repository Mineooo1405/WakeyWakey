"""Reap jobs whose supervisor vanished (app closed, supervisor killed).

Measured on Windows: a normal Host quit cleans up every process spawned from
its shell tool (python, a renamed python copy and a cmd loop all died at the
same second), so a long job loses its supervisor when the app closes and its
meta stays ``running`` forever — nothing ever wakes anyone. The reaper turns
that invisible state into exactly one ``lost`` event on the normal wake path,
keyed by a heartbeat the supervisor refreshes every couple of seconds (so a
recycled pid cannot make a dead job look alive).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from wakey import events, state
from wakey.digest import build_digest, render_digest
from wakey.util import FileLock, pid_state

STALE_SECONDS = 120.0
ERROR_LINE = "supervisor disappeared (job never reported a result)"
HINT = ("the app closed or the supervisor was killed; that worker is gone. "
        "rerun with --name so the wake cap keeps counting this loop")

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


def _alive(pid: Any) -> bool:
    return isinstance(pid, int) and pid > 0 and pid_state(pid)[0]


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
        if not _alive(meta.get("supervisor_pid")) and not _alive(meta.get("pid")):
            result.append(directory)
            continue
        beat = _heartbeat(meta, directory)
        if beat is None or now - beat < stale_s:
            continue
        result.append(directory)
    return result


def reap(directory: Path) -> dict[str, Any] | None:
    """Mark one vanished job ``lost`` and publish one wake event, or None.

    Idempotent: a second call finds the ``lost``/``finished`` event and does
    nothing. Serialized against the supervisor's own finalization through the
    same ``.finalize.lock`` file, so a job never produces two wake events.
    """
    directory = Path(directory)
    meta = state.load_meta(directory)
    if not meta:
        return None
    now = time.time()
    with FileLock(directory / _FINALIZE_LOCK):
        meta = state.load_meta(directory)
        if meta.get("status") not in ("starting", "running"):
            return None
        existing = events.read_all(directory)
        if any(ev.get("type") in ("finished", "lost") for ev in existing):
            return None
        supervisor_pid = meta.get("supervisor_pid")
        hung = False
        if isinstance(supervisor_pid, int) and supervisor_pid > 0:
            hung = pid_state(supervisor_pid)[0]
        started = float(meta.get("started_at") or now)
        duration = max(0.0, now - started)
        session = str(meta.get("session") or "")
        if not session:
            # Older metas did not carry the session; the spec always does.
            spec = state.load_spec(directory) or {}
            session = str(spec.get("session") or "")
        meta.update({
            "status": "lost",
            "exit_code": None,
            "label": "supervisor_lost",
            "error_line": ERROR_LINE,
            "hint": HINT,
            "lost_at": now,
            "ended_at": now,
            "duration_s": round(duration, 1),
        })
        if hung:
            meta["supervisor_state"] = "alive-but-silent"
        state.save_meta(directory, meta)
        try:
            digest = render_digest(build_digest(directory))
        except Exception:  # a digest failure must never lose the event
            digest = ""
        events.append(directory, "lost", label="supervisor_lost", error_line=ERROR_LINE,
                      hint=HINT, duration_s=round(duration, 1),
                      supervisor_alive=hung)
        events.append_stream(directory.name, "lost",
                             session=session,
                             loop_key=str(meta.get("loop_key") or ""),
                             repeat_of=0, status="lost", label="supervisor_lost",
                             error_line=ERROR_LINE, hint=HINT,
                             duration_s=round(duration, 1), digest=digest)
    return meta


def reap_all(now: float | None = None,
             stale_s: float = STALE_SECONDS) -> list[dict[str, Any]]:
    """Reap every stale job; return the metas that were marked lost."""
    reaped = []
    for directory in stale_jobs(now=now, stale_s=stale_s):
        meta = reap(directory)
        if meta is not None:
            reaped.append(meta)
    return reaped
