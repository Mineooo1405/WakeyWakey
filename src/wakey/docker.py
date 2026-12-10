"""Thin docker CLI helpers (stdlib only): inspect a container, tail its logs.

Containers are the lab workload unit: the daemon owns them, so they survive the
laptop and the ssh session. ``wakey watch --container NAME`` reads state here
instead of a pid, and the reaper does the same for jobs whose meta says
``container``.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Any

from wakey import guard

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

# States that still mean "the job can make progress".
LIVE_STATES = ("created", "running", "paused", "restarting")


def valid_name(name: str) -> bool:
    return bool(name) and bool(_NAME.match(name))


def available() -> bool:
    return shutil.which("docker") is not None


def _run(args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def inspect(name: str, timeout: float = 10.0) -> dict[str, Any] | None:
    """``docker inspect`` state for a container, or None if it does not exist."""
    if not valid_name(name):
        return None
    proc = _run(["inspect", "-f", "{{json .State}}", name], timeout=timeout)
    if proc is None or proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def status(name: str) -> str:
    data = inspect(name)
    if data is None:
        return "missing"
    return str(data.get("Status") or "unknown")


def logs(name: str, tail: int = 200, timeout: float = 30.0) -> str:
    """Last ``tail`` lines, timestamps included; stdout+stderr, in order-ish."""
    if not valid_name(name):
        return ""
    proc = _run(["logs", "--timestamps", "--tail", str(max(1, int(tail))), name], timeout=timeout)
    if proc is None:
        return ""
    return (proc.stdout or "") + (proc.stderr or "")


def stop(name: str, timeout: float = 60.0) -> bool:
    guard.check_docker(name)
    proc = _run(["stop", name], timeout=timeout)
    return bool(proc is not None and proc.returncode == 0)


def full_name(name: str) -> str:
    """Prefix a short name with ``wakey-<owner>-`` (docker.run accepts either)."""
    who = guard.owner()
    prefix = guard.DOCKER_PREFIX.format(owner=who)
    return name if name.startswith(prefix) else prefix + name


def remove(name: str, timeout: float = 60.0) -> bool:
    """Remove our own container; refuses anything without prefix+label."""
    full = full_name(name)
    guard.check_docker(full)
    proc = _run(["rm", "-f", full], timeout=timeout)
    return bool(proc is not None and proc.returncode == 0)


def launch(image: str, command: list[str], *, name: str,
           mounts: list[tuple[str, str]] | None = None,
           timeout: float = 60.0) -> str:
    """Start one constrained test container; returns its full name.

    Always ``--cpus 1 --memory 512m --pull=never``, label + name prefix, no
    ``--gpus``, and only bind mounts under the wakey dir (guard builds the argv).
    """
    args = guard.docker_run_args(image=image, command=command, name=name, mounts=mounts)
    proc = _run(args, timeout=timeout)
    if proc is None or proc.returncode != 0:
        detail = "" if proc is None else ((proc.stderr or "") + (proc.stdout or "")).strip()
        raise RuntimeError(f"docker run failed: {detail[-400:]}")
    full = args[args.index("--name") + 1]
    guard.audit("docker-run", full)
    return full


def exit_code(state: dict[str, Any] | None) -> int | None:
    if not state:
        return None
    raw = state.get("ExitCode")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
