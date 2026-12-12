"""Detached supervisor: run a command, log it, watch for stall/timeout/exit."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from wakey import docker, events, guard, state
from wakey.classify import classify
from wakey.digest import build_digest, capture_env, render_digest
from wakey.util import (CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, FileLock,
                        file_size, iso, kill_proc, pid_state, proc_start,
                        spawn_detached, terminate_pid, tail_lines)

TAIL_FOR_CLASSIFY = 200
TAIL_FOR_CONTAINER = 500


def supervisor_argv(directory: Path) -> list[str]:
    """Command that re-enters this code as ``_supervise``.

    Works from an installed package (``-m wakey``) and from the lab zipapp,
    where ``-m wakey`` is not importable and the archive must be invoked again.
    """
    source = str(Path(__file__).resolve())
    marker = ".pyz"
    if marker in source:
        archive = source.split(marker, 1)[0] + marker
        return [sys.executable, archive, "_supervise", str(directory)]
    return [sys.executable, "-m", "wakey", "_supervise", str(directory)]


def build_spec(argv: list[str], name: str, cwd: str, stall_min: float, timeout_s: float,
               mode: str, pid: int | None = None,
               expect: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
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
        "expect": [str(item).strip() for item in (expect or []) if str(item).strip()],
        "session": os.environ.get(state.ENV_SESSION) or "",
        "env": capture_env(),
        "created_at": iso(),
    }


def start_job(argv: list[str], name: str = "", cwd: str | None = None,
              stall_min: float = 10.0, timeout_s: float = 0.0,
              session: str | None = None, test: bool = False,
              expect: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    """Create the job and spawn its detached supervisor; returns immediately."""
    if not argv:
        raise ValueError("empty command")
    guard.enter()
    guard.check_concurrency()
    cwd = str(Path(cwd).resolve()) if cwd else os.getcwd()
    directory = state.make_job_dir()
    spec = build_spec(argv, name, cwd, stall_min, timeout_s, mode="spawn", expect=expect)
    if session is not None:
        spec["session"] = session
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
        "test": bool(test) or name.startswith("smoke-"),
        "loop_key": spec["loop_key"],
        "session": spec["session"],
    }
    state.save_meta(directory, meta)
    supervisor = supervisor_argv(directory)
    supervisor_pid = spawn_detached(supervisor, out_path=directory / "supervisor.log")
    meta["supervisor_pid"] = supervisor_pid
    meta["supervisor_start"] = proc_start(supervisor_pid)
    state.save_meta(directory, meta)
    return {
        "job_id": directory.name,
        "dir": str(directory),
        "log": str(state.log_path(directory)),
        "supervisor_pid": supervisor_pid,
    }


def start_watch(pid: int, log: str, name: str = "", stall_min: float = 10.0,
                timeout_s: float = 0.0, session: str | None = None,
                expect: list[str] | tuple[str, ...] | None = None) -> Path:
    """Register a process started elsewhere; the caller then monitors it."""
    directory = state.make_job_dir()
    spec = build_spec(["<watch>", log], name or f"pid-{pid}", os.getcwd(), stall_min,
                      timeout_s, mode="watch", pid=pid, expect=expect)
    spec["log"] = str(Path(log).resolve())
    if session is not None:
        spec["session"] = session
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


def make_container_job(container: str, name: str = "", stall_min: float = 10.0,
                       timeout_s: float = 0.0, session: str | None = None) -> Path:
    """Register a container job without spawning anything (used by watch)."""
    if not docker.valid_name(container):
        raise ValueError(f"invalid container name: {container!r}")
    guard.check_docker(container)
    if docker.inspect(container) is None:
        raise ValueError(f"no such container: {container}")
    directory = state.make_job_dir()
    spec = build_spec(["<container>", container], name or container, os.getcwd(), stall_min,
                      timeout_s, mode="container")
    spec["container"] = container
    if session is not None:
        spec["session"] = session
    state.save_spec(directory, spec)
    meta = {
        "id": directory.name,
        "name": spec["name"],
        "command": f"docker container {container}",
        "cwd": os.getcwd(),
        "status": "starting",
        "started_at": time.time(),
        "created_at": iso(),
        "pid": None,
        "mode": "container",
        "container": container,
        "loop_key": spec["loop_key"],
        "session": spec["session"],
        "log": str(state.log_path(directory)),
    }
    state.save_meta(directory, meta)
    return directory


def start_container_watch(container: str, name: str = "", stall_min: float = 10.0,
                          timeout_s: float = 0.0, session: str | None = None) -> dict[str, Any]:
    """Watch a container that lives in the docker daemon (no pid of our own)."""
    directory = make_container_job(container, name=name, stall_min=stall_min,
                                   timeout_s=timeout_s, session=session)
    meta = state.load_meta(directory)
    supervisor_pid = spawn_detached(supervisor_argv(directory),
                                    out_path=directory / "supervisor.log")
    meta["supervisor_pid"] = supervisor_pid
    meta["supervisor_start"] = proc_start(supervisor_pid)
    state.save_meta(directory, meta)
    return {
        "job_id": directory.name,
        "dir": str(directory),
        "log": str(state.log_path(directory)),
        "supervisor_pid": supervisor_pid,
        "container": container,
    }


def supervise(directory: Path) -> int:
    """Body of the detached supervisor process."""
    directory = Path(directory)
    spec = state.load_spec(directory)
    if spec.get("mode") == "container":
        return supervise_container(directory)
    meta = state.load_meta(directory)
    mode = spec.get("mode", "spawn")

    guard.enter()
    if guard.stop_requested():
        meta["status"] = "stopped"
        meta["error_line"] = f"{guard.STOP_FILE} present; supervisor exited without touching the job"
        state.save_meta(directory, meta)
        guard.audit("stop", directory.name)
        return 0

    log_path = state.log_path(directory)
    proc = None
    if mode == "spawn":
        argv = spec.get("argv") or []
        if not argv:
            finalize(directory, None, "unknown_failure", "missing argv",
                     "the command was empty", 0.0, spec=spec, meta=meta)
            return 2
        kwargs: dict[str, Any] = dict(
            cwd=spec.get("cwd") or None,
            stdin=subprocess.DEVNULL,
            stdout=open(log_path, "ab"),
            stderr=subprocess.STDOUT,
            close_fds=True,
        )
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        meta["pid"] = proc.pid
        meta["pid_start"] = proc_start(proc.pid)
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


def supervise_container(directory: Path) -> int:
    """Body of a container supervisor: poll docker, then publish like a job.

    No pid of ours: the daemon owns the container, so app-quit, ssh drops and
    laptop sleep cannot kill it — only ``docker stop`` / ``rm`` or a reboot.
    """
    directory = Path(directory)
    spec = state.load_spec(directory)
    meta = state.load_meta(directory)
    container = str(spec.get("container") or meta.get("container") or "")
    guard.enter()
    guard.check_docker(container)
    if guard.stop_requested():
        meta["status"] = "stopped"
        meta["error_line"] = f"{guard.STOP_FILE} present; supervisor exited without touching the job"
        state.save_meta(directory, meta)
        guard.audit("stop", directory.name)
        return 0
    log_path = state.log_path(directory)
    started = float(meta.get("started_at") or time.time())
    timeout_s = float(spec.get("timeout_s") or 0.0)

    meta.update({"status": "running", "started_at": started, "heartbeat_at": time.time(),
                 "pid": None, "mode": "container", "container": container,
                 "log": str(log_path)})
    state.save_meta(directory, meta)
    events.append(directory, "started", name=meta.get("name") or "", pid=None,
                  command=f"docker container {container}",
                  session=spec.get("session") or "", container=container)

    last_beat = 0.0
    timed_out = False
    final_state: dict[str, Any] | None = None
    while True:
        now = time.time()
        if guard.stop_requested():
            meta["status"] = "stopped"
            meta["error_line"] = f"{guard.STOP_FILE} present; supervisor exited, container untouched"
            state.save_meta(directory, meta)
            guard.audit("stop", directory.name)
            return 0
        if now - last_beat >= 2.0:
            meta["heartbeat_at"] = now
            try:
                state.save_meta(directory, meta)
            except OSError:
                pass
            last_beat = now
        final_state = docker.inspect(container)
        if final_state is None:
            finalize(directory, None, "container_missing",
                     "container disappeared (docker rm / daemon restart)",
                     "the workload is gone; rerun with --name so the loop cap keeps counting",
                     0.0, status="lost", event_type="lost", spec=spec, meta=meta)
            return 0
        if str(final_state.get("Status")) not in docker.LIVE_STATES:
            break
        if timeout_s > 0 and now - started >= timeout_s:
            timed_out = True
            docker.stop(container)
            break
        time.sleep(2.0)

    try:
        with open(log_path, "ab") as fh:
            fh.write(docker.logs(container, tail=TAIL_FOR_CONTAINER).encode("utf-8", "replace"))
    except OSError:
        pass
    duration = max(0.0, time.time() - started)
    code = docker.exit_code(final_state)
    if timed_out:
        meta["status"] = "timeout"
        finalize(directory, code, "timeout", f"job timed out after {timeout_s:.0f}s",
                 "the container was stopped at the timeout", duration, status="timeout",
                 event_type="timeout", spec=spec, meta=meta)
        return 0
    text = "\n".join(tail_lines(log_path, TAIL_FOR_CLASSIFY))
    label, line, hint = classify(text, code, "finished")
    if final_state and final_state.get("OOMKilled"):
        label, line = "oom_killed", "container was OOM-killed"
        hint = "lower the batch size or the memory limit"
    status = "success" if code == 0 else "failed"
    finalize(directory, code, label, line, hint, duration, status=status, spec=spec, meta=meta)
    return 0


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
        if guard.stop_requested():
            meta["status"] = "stopped"
            meta["error_line"] = f"{guard.STOP_FILE} present; supervisor exited, job untouched"
            state.save_meta(directory, meta)
            guard.audit("stop", directory.name)
            return 0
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
                guard.signal_pid(int(pid or 0), meta)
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
        # The job event above records the timeout; finalize records the job's
        # terminal "finished" event (with status "timeout").
        finalize(directory, exit_code, label, line, hint, now - started,
                 status="timeout", spec=spec, meta=meta)
        return 0

    text = "\n".join(tail_lines(log_path, TAIL_FOR_CLASSIFY))
    label, line, hint = classify(text, exit_code, "finished")
    status = "success" if exit_code == 0 else "failed"
    finalize(directory, exit_code, label, line, hint, now - started, status=status,
             spec=spec, meta=meta)
    return 0


def finalize(directory: Path, exit_code: int | None, label: str, line: str, hint: str,
             duration: float, status: str = "failed", event_type: str = "finished",
             spec: dict[str, Any] | None = None, meta: dict[str, Any] | None = None) -> None:
    now = time.time()
    with FileLock(directory / ".finalize.lock"):
        existing = events.read_all(directory)
        if any(ev.get("type") in ("finished", "lost") for ev in existing):
            return
        target = meta if meta is not None else state.load_meta(directory)
        target.update({
            "status": status,
            "exit_code": exit_code,
            "label": label,
            "error_line": line,
            "hint": hint,
            "ended_at": now,
            "heartbeat_at": now,
            "duration_s": round(max(0.0, duration), 1),
        })
        state.save_meta(directory, target)
        events.append(directory, event_type, status=status, exit_code=exit_code, label=label,
                      error_line=line, hint=hint, duration_s=round(max(0.0, duration), 1))
        guard.audit("finalize", directory.name)
    _stream(directory, spec or state.load_spec(directory), event_type, status=status, label=label,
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

