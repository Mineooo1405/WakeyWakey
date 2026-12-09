"""Laptop side of a remote (lab) wakey installation, over plain ssh.

The remote runs the same zipapp the laptop ships; this module only builds the
ssh command lines and reads the ``job:`` line back. Configuration lives in
``<WAKEY_HOME>/remotes.json``::

    {"remotes": [{"name": "lab", "ssh": "lab",
                  "home": "/data/michael/wakeywakey/.wakey",
                  "python": "python3",
                  "pyz": "/data/michael/wakeywakey/wakey.pyz"}]}

The dsh plugin carries the same list in its own config and spawns the stream
itself; this module is what the user (and the tests) use.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from wakey import state
from wakey.util import read_json

DEFAULT_OPTIONS = ["-o", "BatchMode=yes", "-o", "ControlPath=none"]


def _normalise(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise ValueError("remotes must be a list of objects")
    result = []
    for item in items:
        if not isinstance(item, dict) or not item.get("name"):
            raise ValueError("every remote needs a name")
        result.append(item)
    return result


def load_remotes(home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Named remotes from ``remotes.json`` (or ``WAKEY_REMOTES`` JSON)."""
    raw = os.environ.get("WAKEY_REMOTES")
    if raw:
        data = json.loads(raw)
    else:
        data = read_json((Path(home) if home else state.home()) / "remotes.json", {}) or {}
    items = data.get("remotes") if isinstance(data, dict) else data
    return {str(item["name"]): item for item in _normalise(items)}


def get(name: str, home: Path | None = None) -> dict[str, Any]:
    remotes = load_remotes(home)
    if name not in remotes:
        known = ", ".join(sorted(remotes)) or "none"
        raise KeyError(f"unknown remote {name!r} (configured: {known})")
    return remotes[name]


def ssh_argv(remote: dict[str, Any]) -> list[str]:
    options = [str(item) for item in (remote.get("options") or DEFAULT_OPTIONS)]
    return ["ssh", *options, str(remote["ssh"])]


def remote_command(remote: dict[str, Any], args: list[str]) -> str:
    """One shell-safe command string for the remote login shell."""
    parts = [f"WAKEY_HOME={shlex.quote(str(remote['home']))}"]
    parts.append(shlex.quote(str(remote.get("python") or "python3")))
    parts.append(shlex.quote(str(remote["pyz"])))
    parts.extend(shlex.quote(str(item)) for item in args)
    return " ".join(parts)


def stream_argv(remote: dict[str, Any], after: int, keepalive: float = 15.0) -> list[str]:
    command = remote_command(remote, ["stream", "--after", str(int(after)),
                                      "--keepalive", str(int(keepalive))])
    return [*ssh_argv(remote), command]


def run_ssh(remote: dict[str, Any], args: list[str], timeout: float = 120.0
            ) -> subprocess.CompletedProcess:
    return subprocess.run([*ssh_argv(remote), remote_command(remote, args)],
                          capture_output=True, text=True, timeout=timeout)


def job_id_from(stdout: str) -> str | None:
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("job: "):
            return line.split(":", 1)[1].strip()
    return None


def _launch_args(name: str, session: str, cwd: str | None, extra: list[str],
                 command: list[str] | None = None) -> list[str]:
    args = list(extra)
    if name:
        args += ["--name", name]
    if session:
        args += ["--session", session]
    if cwd:
        args += ["--cwd", cwd]
    if command is not None:
        args += ["--", *command]
    return args


def run(name: str, command: list[str], job_name: str = "", cwd: str | None = None,
        remote_name: str | None = None) -> dict[str, Any]:
    """Launch a detached job on the remote; returns its id when printed."""
    remote = get(remote_name or name)
    session = os.environ.get(state.ENV_SESSION) or ""
    args = _launch_args(job_name, session, cwd, ["run"], command)
    proc = run_ssh(remote, args)
    job_id = job_id_from(proc.stdout)
    if proc.returncode != 0 or job_id is None:
        raise RuntimeError(
            f"remote run failed on {remote['name']} (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '').strip()[-800:]}")
    return {"remote": remote["name"], "job_id": job_id,
            "stdout": proc.stdout, "stderr": proc.stderr}


def watch(name: str, container: str, job_name: str = "", remote_name: str | None = None
          ) -> dict[str, Any]:
    remote = get(remote_name or name)
    session = os.environ.get(state.ENV_SESSION) or ""
    args = ["watch", "--container", container]
    if job_name:
        args += ["--name", job_name]
    if session:
        args += ["--session", session]
    proc = run_ssh(remote, args)
    job_id = job_id_from(proc.stdout)
    return {"remote": remote["name"], "job_id": job_id,
            "stdout": proc.stdout, "stderr": proc.stderr, "returncode": proc.returncode}


def stream(name: str, after: int, keepalive: float = 15.0) -> int:
    """Passthrough of the remote stream to this process's stdout (debugging)."""
    remote = get(name)
    proc = subprocess.Popen(stream_argv(remote, after, keepalive))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 130


def describe(name: str) -> str:
    remote = get(name)
    return (f"remote {remote['name']}: ssh {remote['ssh']} home {remote['home']} "
            f"python {remote.get('python', 'python3')} pyz {remote['pyz']}")


if __name__ == "__main__":  # pragma: no cover - manual helper
    sys.exit(stream(sys.argv[1], int(sys.argv[2])) if len(sys.argv) > 2 else 2)
