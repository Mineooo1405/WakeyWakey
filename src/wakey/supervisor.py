"""Detached supervisor: run a command, log it, watch for stall/timeout/exit."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from wakey import events, state
from wakey.classify import classify
from wakey.digest import build_digest, capture_env, render_digest
from wakey.util import (FileLock, file_size, iso, kill_proc, pid_state, spawn_detached,
                        terminate_pid, tail_lines)

CREATE_NEW_PROCESS_GROUP = 0x00000200
TAIL_FOR_CLASSIFY = 200


def build_spec(argv: list[str], name: str, cwd: str, stall_min: float, timeout_s: float,
               mode: str, pid: int | None = None) -> dict[str, Any]:
    argv = [str(item) for item in argv]
    cwd = str(Path(cwd).resolve())
    return {
        "argv": argv,
        "name": name,
        "cwd": cwd,
        "loop_key": loop_key_for(name, argv, cwd),
        "stall_min": float(stall_min or 0.0),
        "timeout_s": float(timeout_s or 0.0),
        "mode": mode,
        "pid": pid,
        "session": os.environ.get(state.ENV_SESSION) or "",
        "env": capture_env(),
        "created_at": iso(),
    }


def start_job(argv: list[str], name: str = "", cwd: str | None = None,
              stall_min: float = 10.0, timeout_s: float = 0.0) -> dict[str, Any]:
    """Create the job and spawn its detached supervisor; returns immediately."""
    if not argv:
        raise ValueError("empty command")
    cwd = str(Path(cwd).resolve()) if cwd else os.getcwd()
    directory = state.make_job_dir()
    spec = build_spec(argv, name, cwd, stall_min, timeout_s, mode="spawn")
    state.save_spec(directory, spec)
    state.log_path(directory).touch()
    meta = {
        "id": directory.name,
        "name": name,
        "command": " ".join(spec["argv"]),
        "cwd": cwd,
        "status": "starting",
        "started_at": time.time(),
        "created_at": iso(),
        "pid": None,
        "log": str(state.log_path(directory)),
        "mode": "spawn",
        "loop_key": spec["loop_key"],
        "session": spec["session"],
    }
    state.save_meta(directory, meta)
    supervisor = [sys.executable, "-m", "wakey", "_supervise", str(directory)]
    supervisor_pid = spawn_detached(supervisor, out_path=directory / "supervisor.log")
    meta["supervisor_pid"] = supervisor_pid
    state.save_meta(directory, meta)
    return {
        "job_id": directory.name,
        "dir": str(directory),
        "log": str(state.log_path(directory)),
        "supervisor_pid": supervisor_pid,
    }


def start_watch(pid: int, log: str, name: str = "", stall_min: float = 10.0,
                timeout_s: float = 0.0) -> Path:
    """Register a process started elsewhere; the caller then monitors it."""
    directory = state.make_job_dir()
    spec = build_spec(["<watch>", log], name or f"pid-{pid}", os.getcwd(), stall_min,
                      timeout_s, mode="watch", pid=pid)
    spec["log"] = str(Path(log).resolve())
    state.save_spec(directory, spec)
    meta = {
        "id": directory.name,
        "name": name or f"pid-{pid}",
        "command": f"watch pid {pid}",
        "cwd": os.getcwd(),
        "status": "running",
        "started_at": time.time(),
        "created_at": iso(),
        "pid": pid,
        "log": spec["log"],
        "mode": "watch",
        "loop_key": spec["loop_key"],
        "session": spec["session"],
    }
    state.save_meta(directory, meta)
    return directory


def supervise(directory: Path) -> int:
    """Body of the detached supervisor process."""
    directory = Path(directory)
    spec = state.load_spec(directory)
    meta = state.load_meta(directory)
    mode = spec.get("mode", "spawn")

    log_path = state.log_path(directory)
    proc = None
    if mode == "spawn":
        argv = spec.get("argv") or []
        if not argv:
            _finalize(directory, meta, None, "unknown_failure", "missing argv", 1, 0.0)
            return 2
        kwargs: dict[str, Any] = dict(
            cwd=spec.get("cwd") or None,
            stdin=subprocess.DEVNULL,
            stdout=open(log_path, "ab"),
            stderr=subprocess.STDOUT,
            close_fds=True,
        )
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        meta["pid"] = proc.pid
    else:
        meta["pid"] = spec.get("pid")

    meta["status"] = "running"
    meta["started_at"] = meta.get("started_at") or time.time()
    meta["heartbeat_at"] = time.time()
    state.save_meta(directory, meta)
    events.append(directory, "started", name=meta.get("name") or "",
                  pid=meta.get("pid"), command=" ".join(spec.get("argv") or []),
                  session=spec.get("session") or "")

    return _monitor(directory, spec, meta, proc=proc, pid=meta.get("pid"))


def _monitor(directory: Path, spec: dict[str, Any], meta: dict[str, Any],
             proc: subprocess.Popen | None, pid: int | None) -> int:
    log_path = state.log_path(directory) if spec.get("mode", "spawn") == "spawn" \
        else Path(spec.get("log") or state.log_path(directory))
    started = float(meta.get("started_at") or time.time())
    stall_seconds = float(spec.get("stall_min") or 0.0) * 60.0
    timeout_s = float(spec.get("timeout_s") or 0.0)

    last_size = file_size(log_path)
    last_progress = time.time()
    last_beat = 0.0
    stall_active = False
    timed_out = False
    exit_code: int | None = None

    while True:
        if proc is not None:
            code = proc.poll()
            alive = code is None
            if code is not None:
                exit_code = code
        else:
            alive, code = pid_state(int(pid or 0))
            if not alive:
                exit_code = code
        now = time.time()
        if now - last_beat >= 2.0:
            meta["heartbeat_at"] = now
            try:
                state.save_meta(directory, meta)
            except OSError:
                pass  # a missed beat only delays the reaper, never kills the job
            last_beat = now
        size = file_size(log_path)
        if size != last_size:
            last_size = size
            last_progress = now
            stall_active = False
        if alive and stall_seconds > 0 and not stall_active and now - last_progress >= stall_seconds:
            stall_active = True
            text = "\n".join(tail_lines(log_path, TAIL_FOR_CLASSIFY))
            label, line, hint = classify(text, None, "stall")
            meta["status"] = "stalled"
            meta["label"] = label
            meta["error_line"] = line
            meta["hint"] = hint
            state.save_meta(directory, meta)
            events.append(directory, "stall", label=label, error_line=line, hint=hint,
                          idle_s=round(now - last_progress, 1))
            _stream(directory, spec, "stall", status="stalled", label=label,
                    error_line=line, hint=hint, duration=now - started)
        if alive and timeout_s > 0 and now - started >= timeout_s:
            timed_out = True
            if proc is not None:
                kill_proc(proc)
            else:
                terminate_pid(int(pid or 0))
            break
        if not alive:
            break
        time.sleep(0.2)

    now = time.time()
    if timed_out:
        text = "\n".join(tail_lines(log_path, TAIL_FOR_CLASSIFY))
        label, line, hint = classify(text, None, "timeout")
        meta["status"] = "timeout"
        if proc is not None:
            exit_code = proc.poll()
        else:
            alive_now, killed_code = pid_state(int(pid or 0))
            exit_code = None if alive_now else killed_code
        events.append(directory, "timeout", label=label, error_line=line, hint=hint,
                      timeout_s=timeout_s)
        _finalize(directory, meta, exit_code, label, line, hint, now - started,
                  status="timeout")
        return 0

    text = "\n".join(tail_lines(log_path, TAIL_FOR_CLASSIFY))
    label, line, hint = classify(text, exit_code, "finished")
    status = "success" if exit_code == 0 else "failed"
    _finalize(directory, meta, exit_code, label, line, hint, now - started, status=status)
    return 0


def _finalize(directory: Path, meta: dict[str, Any], exit_code: int | None, label: str,
              line: str, hint: str, duration: float, status: str = "failed") -> None:
    now = time.time()
    with FileLock(directory / ".finalize.lock"):
        existing = events.read_all(directory)
        if any(ev.get("type") in ("finished", "lost") for ev in existing):
            return
        meta.update({
            "status": status,
            "exit_code": exit_code,
            "label": label,
            "error_line": line,
            "hint": hint,
            "ended_at": now,
            "heartbeat_at": now,
            "duration_s": round(max(0.0, duration), 1),
        })
        state.save_meta(directory, meta)
        events.append(directory, "finished", status=status, exit_code=exit_code, label=label,
                      error_line=line, hint=hint, duration_s=round(max(0.0, duration), 1))
    _stream(directory, state.load_spec(directory), "finished", status=status, label=label,
            error_line=line, hint=hint, duration=duration)


def _stream(directory: Path, spec: dict[str, Any], event_type: str, *, status: str,
            label: str, error_line: str, hint: str, duration: float) -> None:
    """Publish a wake-worthy event (with its rendered digest) to the host stream."""
    loop_key = str(spec.get("loop_key") or "")
    repeat_of = 0
    if event_type == "finished" and status != "success":
        repeat_of = events.repeats(loop_key, label, error_line)
    try:
        digest = render_digest(build_digest(directory))
    except Exception:  # a digest failure must never lose the event
        digest = ""
    if repeat_of:
        digest = f"{digest}\nsame failure as the previous {repeat_of} run(s)"
    events.append_stream(directory.name, event_type,
                         session=str(spec.get("session") or ""),
                         loop_key=loop_key, repeat_of=repeat_of,
                         status=status, label=label, error_line=error_line, hint=hint,
                         duration_s=round(max(0.0, duration), 1), digest=digest)

def loop_key_for(name: str, argv: list[str], cwd: str) -> str:
    """Stable identity for "the same job run again", used by the wake cap.

    A named job keeps its name; an unnamed one hashes its command and cwd, so a
    rerun loop (new job id every time) still shares one cap key.
    """
    if name:
        return name
    seed = " ".join(str(item).strip() for item in argv) + "\n" + str(Path(cwd).resolve()).lower()
    return "cmd-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

