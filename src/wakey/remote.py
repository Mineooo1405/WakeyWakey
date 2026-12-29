"""Laptop side of a remote (lab) wakey installation, over plain ssh.

This module is only imported lazily by the CLI (``wakey remote ...`` and
``wakey install --remote ...``); the core never imports it.

Transport model:

* every remote is one ssh target (an ssh alias, or ``user@host[:port]``);
* the remote runs the *same* zipapp this repository builds, under
  ``<dir>/wakey.pyz`` with state in ``<dir>/state`` (``WAKEY_HOME``);
* nothing is ever deleted on the remote: a replaced pyz is moved into
  ``<dir>/.trash/``.

Configuration lives in ``<WAKEY_HOME>/remotes.json`` (path overridable with
``WAKEY_REMOTES_FILE``)::

    {"remotes": {"lab": {"name": "lab", "ssh": "lab", "port": null,
                         "dir": "/data/michael/wakeywakey",
                         "python": "python3",
                         "pyz": "/data/michael/wakeywakey/wakey.pyz",
                         "home": "/data/michael/wakeywakey/state"}}}

Tests replace :func:`ssh_shell` and :func:`ssh_exec` with a fake transport
that executes the wakey command locally against a temporary state directory.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from wakey import rules, state
from wakey.guard import parse_sha256sum, sha256_bytes
from wakey.util import read_json, write_json

DEFAULT_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ControlPath=none",
                       "-o", "ConnectTimeout=10"]
ENV_REMOTES_FILE = "WAKEY_REMOTES_FILE"
MIN_PYTHON = (3, 10)
TRASH = ".trash"
PYZ_NAME = "wakey.pyz"
STATE_NAME = "state"
STOP_NAME = "STOP"
AUDIT_NAME = "audit.log"
# every shell line sent to the server starts with this (AGENTS.md 6.1/6.6)
UMASK = "umask 077; "
CLIENT_HOST = socket.gethostname()
REPO_ROOT = Path(__file__).resolve().parents[2]


class RemoteError(RuntimeError):
    """A remote operation failed; the message says which step and why."""


# ---------------------------------------------------------------------------
# host specs and the remotes store
# ---------------------------------------------------------------------------

def parse_host(spec: str) -> dict[str, Any]:
    """``lab`` -> alias; ``user@host``; ``user@host:2222``; ``host:2222``."""
    spec = spec.strip()
    if not spec:
        raise RemoteError("empty remote host")
    user = ""
    hostspec = spec
    if "@" in spec:
        user, hostspec = spec.split("@", 1)
        user += "@"
    if hostspec.startswith("["):  # [IPv6]:port
        raise RemoteError(f"IPv6 host specs are not supported: {spec!r}")
    port = None
    if ":" in hostspec:
        host, maybe_port = hostspec.rsplit(":", 1)
        if not maybe_port.isdigit():
            raise RemoteError(f"bad port in host spec {spec!r}")
        port = int(maybe_port)
        hostspec = host
    if not hostspec:
        raise RemoteError(f"bad host spec {spec!r}")
    return {"ssh": user + hostspec, "port": port}


def remotes_file(home: Path | None = None) -> Path:
    raw = os.environ.get(ENV_REMOTES_FILE)
    if raw:
        return Path(raw)
    return Path(home if home else state.home()) / "remotes.json"


def load_remotes(home: Path | None = None) -> dict[str, dict[str, Any]]:
    path = remotes_file(home)
    data = read_json(path, {}) or {}
    if isinstance(data, dict) and isinstance(data.get("remotes"), dict):
        items = data["remotes"]
    elif isinstance(data, dict) and isinstance(data.get("remotes"), list):
        items = {str(item["name"]): item for item in data["remotes"] if isinstance(item, dict)}
    else:
        items = data if isinstance(data, dict) else {}
    result: dict[str, dict[str, Any]] = {}
    for name, item in items.items():
        if isinstance(item, dict) and item.get("name"):
            result[str(name)] = item
    return result


def save_remotes(home: Path | None, remotes: dict[str, dict[str, Any]]) -> None:
    write_json(remotes_file(home), {"remotes": remotes})


def get(name: str, home: Path | None = None) -> dict[str, Any]:
    remotes = load_remotes(home)
    if name not in remotes:
        known = ", ".join(sorted(remotes)) or "none"
        raise RemoteError(f"unknown remote {name!r} (configured: {known})")
    return remotes[name]


def add_remote(home: Path | None, record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    remotes = load_remotes(home)
    remotes[str(record["name"])] = record
    save_remotes(home, remotes)
    return remotes


def remove_remote(home: Path | None, name: str) -> dict[str, dict[str, Any]]:
    remotes = load_remotes(home)
    if name not in remotes:
        raise RemoteError(f"unknown remote {name!r}")
    del remotes[name]
    save_remotes(home, remotes)
    return remotes


# ---------------------------------------------------------------------------
# command construction
# ---------------------------------------------------------------------------

def read_cmd_file(path: str | Path) -> list[str]:
    """Read server argv from a file: a JSON list or one argv per line.

    This exists so a PowerShell-split string never reaches the server: the
    laptop reads real argv tokens and :func:`ssh_exec` quotes them itself.
    """
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        raise RemoteError(f"command file {path} is empty")
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError as err:
            raise RemoteError(f"command file {path} is not valid JSON: {err}") from err
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise RemoteError(f"command file {path} must hold a JSON list of strings")
        return list(data)
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")]


def run_args(command: list[str], job_name: str = "", cwd: str | None = None,
             test: bool = False, session: str = "",
             expect: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """The exact ``wakey.pyz`` argv used for ``remote run`` (shared with tests)."""
    args = ["run"]
    if job_name:
        args += ["--name", job_name]
    if test:
        args += ["--test"]
    if session:
        args += ["--session", session]
    if cwd:
        args += ["--cwd", cwd]
    for pattern in (expect or []):
        args += ["--expect", str(pattern)]
    args += ["--", *command]
    return args


def stream_once_args(after: int) -> list[str]:
    """The exact ``wakey.pyz`` argv used for one ``--once`` stream poll."""
    return ["stream", "--once", "--after", str(int(after)),
            "--client-host", CLIENT_HOST]


def ssh_argv(remote: dict[str, Any]) -> list[str]:
    port = remote.get("port")
    argv = ["ssh", *[str(item) for item in DEFAULT_SSH_OPTIONS]]
    if port:
        argv += ["-p", str(int(port))]
    argv.append(str(remote["ssh"]))
    return argv


def _umask(script: str) -> str:
    """Server shell lines never rely on the login umask."""
    return script if script.startswith(UMASK) else UMASK + script


def remote_command(remote: dict[str, Any], args: list[str]) -> str:
    """Shell-safe env + ``python pyz args...`` for the remote shell.

    ``WAKEY_SERVER=1`` switches on the server-side guardrails; ``WAKEY_DIR`` is
    the allowlisted root; ``WAKEY_OWNER`` is used for the docker name prefix.
    """
    owner = str(remote.get("owner") or "").strip()
    owner_expr = shlex.quote(owner) if owner else "$(id -un)"
    parts = [f"WAKEY_HOME={shlex.quote(str(remote['home']))}",
             "WAKEY_SERVER=1",
             f"WAKEY_DIR={shlex.quote(str(remote['dir']))}",
             f"WAKEY_OWNER={owner_expr}"]
    session = os.environ.get("DSH_SESSION_ID") or ""
    if session:
        parts.append(f"DSH_SESSION_ID={shlex.quote(session)}")
    parts.extend([shlex.quote(str(remote.get("python") or "python3")),
                  shlex.quote(str(remote["pyz"]))])
    parts.extend(shlex.quote(str(item)) for item in args)
    return _umask(" ".join(parts))


def stream_argv(remote: dict[str, Any], after: int, keepalive: float = 15.0) -> list[str]:
    return [*ssh_argv(remote),
            remote_command(remote, ["stream", "--after", str(int(after)),
                                    "--keepalive", str(int(keepalive)),
                                    "--client-host", CLIENT_HOST])]


def job_id_from(stdout: str) -> str | None:
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("job: "):
            return line.split(":", 1)[1].strip()
    return None


# ---------------------------------------------------------------------------
# transport seams (tests replace these two functions)
# ---------------------------------------------------------------------------

def ssh_shell(remote: dict[str, Any], script: str, *, data: bytes | None = None,
              timeout: float = 120.0) -> subprocess.CompletedProcess:
    """Run *script* on the remote login shell; stdin is *data* when given."""
    return subprocess.run([*ssh_argv(remote), _umask(script)],
                          input=data if data is not None else None,
                          capture_output=True, text=data is None, timeout=timeout)


def ssh_exec(remote: dict[str, Any], args: list[str], *,
             timeout: float = 120.0) -> subprocess.CompletedProcess:
    """Run ``wakey <args>`` on the remote."""
    return subprocess.run([*ssh_argv(remote), remote_command(remote, args)],
                          capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------------------
# remote probes
# ---------------------------------------------------------------------------

def ping(remote: dict[str, Any], timeout: float = 20.0) -> None:
    proc = ssh_shell(remote, "true", timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode(errors="replace") if isinstance(proc.stderr, bytes) else (proc.stderr or "")
        raise RemoteError(f"ssh to {remote['ssh']!r} failed (exit {proc.returncode}): "
                          f"{detail.strip()[-400:]}")


def server_owner(remote: dict[str, Any]) -> str:
    """The server-side login name (used for the docker prefix and audit owner)."""
    proc = ssh_shell(remote, "id -un", timeout=30.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    who = out.strip()
    if proc.returncode != 0 or not who:
        raise RemoteError(f"could not read the remote user name on {remote['ssh']!r}")
    return who


def python_version(remote: dict[str, Any]) -> tuple[int, ...]:
    script = ("python3 -c 'import sys; print(\"%d.%d\" % sys.version_info[:2])'")
    proc = ssh_shell(remote, script, timeout=30.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
    if proc.returncode != 0:
        raise RemoteError(f"python3 on {remote['ssh']!r} failed: {(err or out).strip()[-400:]}")
    try:
        major, minor = out.strip().split(".")[:2]
        return (int(major), int(minor))
    except ValueError as exc:
        raise RemoteError(f"could not parse remote python version {out!r}") from exc


def resolve_dir(remote: dict[str, Any]) -> str:
    """Pick ``/data/$USER/wakeywakey`` when writable, else ``$HOME/.wakeywakey``."""
    script = (
        'if [ -w "/data/$(id -un)" ]; then echo "/data/$(id -un)/wakeywakey"; '
        'else echo "$HOME/.wakeywakey"; fi'
    )
    proc = ssh_shell(remote, script, timeout=30.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    path = out.strip().splitlines()[-1] if out.strip() else ""
    if proc.returncode != 0 or not path:
        raise RemoteError(f"could not resolve the remote wakey directory (exit {proc.returncode})")
    if not (path.startswith("/") or Path(path).is_absolute()):
        raise RemoteError(f"unexpected remote directory {path!r}")
    return path


def _clear_stop_script(directory: str) -> str:
    """If ``<dir>/STOP`` exists, move it into ``.trash/<ts>/`` and audit it.

    An install owns the directory from this point, so an old STOP (left by an
    uninstall) must not make the first run refuse. Runs before every other
    action, both in ``make_dir`` and at the top of the upload.
    """
    stop = shlex.quote(_join(directory, STOP_NAME))
    trash = _join(directory, TRASH)
    audit = shlex.quote(_join(directory, AUDIT_NAME))
    mv_target = '"' + _join(directory, TRASH, STOP_NAME + ".$(date +%s)") + '"'
    return (f"if [ -e {stop} ]; then "
            f"mkdir -p {shlex.quote(trash)}; "
            f"printf '%s session=install action=clear-stop target=%s\\n' "
            f"\"$(date -u +%FT%TZ)\" {stop} >> {audit}; "
            f"mv {stop} {mv_target}; fi; ")


def make_dir(remote: dict[str, Any], directory: str) -> None:
    script = (_clear_stop_script(directory)
              + f"mkdir -p {shlex.quote(directory)} {shlex.quote(_join(directory, TRASH))} "
                f"{shlex.quote(_join(directory, STATE_NAME))}")
    proc = ssh_shell(remote, script, timeout=30.0)
    if proc.returncode != 0:
        raise RemoteError(f"mkdir {directory} on {remote['ssh']!r} failed")


def build_pyz() -> Path:
    """Build the local zipapp, then return its path."""
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "build_pyz.py")],
                          capture_output=True, text=True, cwd=REPO_ROOT)
    if proc.returncode != 0:
        raise RemoteError(f"building the zipapp failed: {(proc.stderr or proc.stdout).strip()[-600:]}")
    path = REPO_ROOT / "dist" / PYZ_NAME
    if not path.is_file():
        raise RemoteError(f"zipapp was not produced at {path}")
    return path


def _join(directory: str, *parts: str) -> str:
    return directory.rstrip("/\\").replace("\\", "/") + "/" + "/".join(parts)


def _upload_script(directory: str) -> str:
    target = _join(directory, PYZ_NAME)
    tmp = _join(directory, PYZ_NAME + ".tmp")
    audit = _join(directory, AUDIT_NAME)
    # double quotes so the remote shell expands $(date +%s); never single-quote it
    trash = '"' + _join(directory, TRASH, PYZ_NAME + ".$(date +%s)") + '"'
    return (_clear_stop_script(directory)
            + f"mkdir -p {shlex.quote(_join(directory, TRASH))}; "
              f"printf '%s session=install action=upload target=%s\\n' "
              f"\"$(date -u +%FT%TZ)\" {shlex.quote(target)} >> {shlex.quote(audit)}; "
              f"if [ -f {shlex.quote(target)} ]; then "
              f"mv {shlex.quote(target)} {trash}; "
              f"fi; "
              f"cat > {shlex.quote(tmp)} && mv {shlex.quote(tmp)} {shlex.quote(target)}")


def upload_command(remote: dict[str, Any], directory: str) -> str:
    """Display form of the upload (``local | ssh ... cat > ...``)."""
    script = _umask(_upload_script(directory))
    return f"cat <local>/{PYZ_NAME} | " + " ".join(shlex.quote(part) for part in [*ssh_argv(remote), script])


def permissions_command(directory: str) -> str:
    paths = [directory] + [_join(directory, name) for name in (AUDIT_NAME, STATE_NAME, PYZ_NAME)]
    return "stat -c '%a %U %n' " + " ".join(shlex.quote(path) for path in paths)


def check_permissions(remote: dict[str, Any], directory: str, owner: str) -> list[str]:
    """Verify the wakey dir and its files are michael-only (700/600)."""
    expected = [0o700, 0o600, 0o700, 0o600]
    names = [directory] + [_join(directory, name) for name in (AUDIT_NAME, STATE_NAME, PYZ_NAME)]
    proc = ssh_shell(remote, permissions_command(directory), timeout=30.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    if proc.returncode != 0:
        raise RemoteError(f"cannot stat {directory} on {remote['ssh']!r}: {out.strip()[-300:]}")
    lines = [line for line in out.splitlines() if line.strip()]
    problems: list[str] = []
    if len(lines) < len(names):
        problems.append(f"stat returned {len(lines)} lines, expected {len(names)}")
    for line, mode, name in zip(lines, expected, names):
        parts = line.split()
        if len(parts) < 3:
            problems.append(f"unparsable stat line {line!r}")
            continue
        try:
            actual = int(parts[0], 8)
        except ValueError:
            problems.append(f"unparsable mode {parts[0]!r} for {name}")
            continue
        if actual != mode:
            problems.append(f"{name} is {actual:03o}, expected {mode:03o}")
        if parts[1] != owner:
            problems.append(f"{name} owned by {parts[1]}, expected {owner}")
    if problems:
        raise RemoteError("unsafe permissions after install: " + "; ".join(problems))
    return lines


def _uninstall_script(directory: str) -> str:
    """STOP the install, then move the pyz and state into ``.trash/<ts>/``.

    The wakey dir itself is never deleted (AGENTS.md 6.2): it keeps STOP,
    audit.log and the dated trash folder for the user to review.
    """
    trash_base = shlex.quote(_join(directory, TRASH))
    pyz = shlex.quote(_join(directory, PYZ_NAME))
    state_dir = shlex.quote(_join(directory, "state"))
    stop = shlex.quote(_join(directory, "STOP"))
    audit = shlex.quote(_join(directory, "audit.log"))
    return (f'ts=$(date +%s); mkdir -p {trash_base}/"$ts"; '
            f'printf \'%s session=uninstall action=stop target=%s\\n\' '
            f'"$(date -u +%FT%TZ)" {shlex.quote(directory)} >> {audit}; '
            f'touch {stop}; '
            f'for f in {pyz} {state_dir}; do '
            f'if [ -e "$f" ]; then mv "$f" {trash_base}/"$ts"/; fi; done; true')


def uninstall_command(remote: dict[str, Any]) -> str:
    return " ".join(shlex.quote(part) for part in
                    [*ssh_argv(remote), _umask(_uninstall_script(str(remote["dir"])))])


def upload_pyz(remote: dict[str, Any], directory: str, data: bytes) -> None:
    target = _join(directory, PYZ_NAME)
    proc = ssh_shell(remote, _upload_script(directory), data=data, timeout=180.0)
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"upload to {target} failed: {err.strip()[-400:]}")
    expected = sha256_bytes(data)
    check = ssh_shell(remote, f"sha256sum {shlex.quote(target)}", timeout=30.0)
    out = check.stdout if isinstance(check.stdout, str) else check.stdout.decode(errors="replace")
    actual = parse_sha256sum(out)
    if check.returncode != 0 or actual != expected:
        # keep the bad upload, do not delete it
        bad = _join(directory, TRASH, PYZ_NAME + ".bad.$(date +%s)")
        ssh_shell(remote, f"mv {shlex.quote(target)} \"{bad}\"", timeout=30.0)
        raise RemoteError(f"sha256 mismatch after upload to {target}: expected {expected}, got {actual or 'nothing'}")


def _project_config_script(directory: str, project_name: str) -> str:
    """Upload ``state/projects/<project>.json``; the old file goes to .trash."""
    root = _join(directory, STATE_NAME, "projects")
    target = _join(root, f"{project_name}.json")
    tmp = target + ".tmp"
    audit = _join(directory, AUDIT_NAME)
    trash = '"' + _join(directory, TRASH, f"{project_name}.json.$(date +%s)") + '"'
    return (f"mkdir -p {shlex.quote(root)} {shlex.quote(_join(directory, TRASH))}; "
            f"printf '%s session=- action=project-config target=%s\\n' "
            f"\"$(date -u +%FT%TZ)\" {shlex.quote(target)} >> {shlex.quote(audit)}; "
            f"if [ -f {shlex.quote(target)} ]; then mv {shlex.quote(target)} {trash}; fi; "
            f"cat > {shlex.quote(tmp)} && mv {shlex.quote(tmp)} {shlex.quote(target)}")


def project_config_command(remote: dict[str, Any], directory: str,
                           project_name: str) -> str:
    """Display form of the project-config upload."""
    script = _umask(_project_config_script(directory, project_name))
    return "cat <local> | " + " ".join(shlex.quote(part) for part in
                                       [*ssh_argv(remote), script])


def upload_project_config(name: str, project_name: str, data: bytes) -> dict[str, Any]:
    """Write one validated project config on the server, sha256-verified."""
    remote = get(name)
    directory = str(remote["dir"])
    target = _join(directory, STATE_NAME, "projects", f"{project_name}.json")
    proc = ssh_shell(remote, _project_config_script(directory, project_name),
                     data=data, timeout=120.0)
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"config upload to {target} failed: {err.strip()[-400:]}")
    expected = sha256_bytes(data)
    check = ssh_shell(remote, f"sha256sum {shlex.quote(target)}", timeout=30.0)
    out = check.stdout if isinstance(check.stdout, str) else check.stdout.decode(errors="replace")
    actual = parse_sha256sum(out)
    if check.returncode != 0 or actual != expected:
        raise RemoteError(f"sha256 mismatch after config upload to {target}: "
                          f"expected {expected}, got {actual or 'nothing'}")
    return {"remote": remote["name"], "path": target, "sha256": actual}


def fetch_project_config(name: str, project_name: str) -> bytes | None:
    """Read the server's exact project-config bytes; None if it is not there yet."""
    remote = get(name)
    target = _join(str(remote["dir"]), STATE_NAME, "projects", f"{project_name}.json")
    script = (f"if [ -f {shlex.quote(target)} ]; then cat {shlex.quote(target)}; "
              "else exit 44; fi")
    # data=b"" keeps ssh_shell in bytes mode, so Windows newlines/encoding cannot
    # alter the digest or the bytes later passed back to upload_project_config.
    proc = ssh_shell(remote, script, data=b"", timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, bytes) else str(proc.stdout).encode()
    err = proc.stderr if isinstance(proc.stderr, bytes) else str(proc.stderr).encode()
    if proc.returncode == 44:
        return None
    if proc.returncode != 0:
        raise RemoteError(
            f"cannot read project config for {project_name!r} on {remote['name']}: "
            f"{err.decode(errors='replace').strip()[-400:]}")
    return out


def audit_agent_call(name: str, action: str, project: str, session: str = "") -> str:
    """Append one project-agent call to the server audit log (never secrets)."""
    remote = get(name)
    audit = _join(str(remote["dir"]), AUDIT_NAME)
    who = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in (session or "-"))
    act = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in action)
    target = "project:" + "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in project)
    fields = f"session={who} action={act} target={target}"
    script = (f"printf '%s %s\\n' \"$(date -u +%FT%TZ)\" {shlex.quote(fields)} "
              f">> {shlex.quote(audit)}")
    proc = ssh_shell(remote, script, timeout=30.0)
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else str(proc.stderr)
        raise RemoteError(f"remote audit append failed: {err.strip()[-300:]}")
    return audit


# ---------------------------------------------------------------------------
# operations
# ---------------------------------------------------------------------------

def run_command(name: str, command: list[str], job_name: str = "",
                cwd: str | None = None, test: bool = False,
                expect: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    remote = get(name)
    session = os.environ.get(state.ENV_SESSION) or ""
    args = run_args(command, job_name=job_name, cwd=cwd, test=test, session=session,
                    expect=expect)
    proc = ssh_exec(remote, args)
    job_id = job_id_from(proc.stdout)
    if proc.returncode != 0 or job_id is None:
        raise RemoteError(
            f"remote run failed on {remote['name']} (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '').strip()[-800:]}")
    return {"remote": remote["name"], "job_id": job_id,
            "stdout": proc.stdout, "stderr": proc.stderr}


def watch_server_args(container: str = "", job_name: str = "") -> list[str]:
    """Server-side argv for ``wakey watch`` on a container (no session)."""
    args: list[str] = []
    if container:
        args += ["--container", container]
    if job_name:
        args += ["--name", job_name]
    return args


def watch_command(name: str, server_args: list[str]) -> dict[str, Any]:
    """Run ``wakey watch`` on the server with *server_args* (session appended)."""
    remote = get(name)
    args = ["watch", *server_args]
    session = os.environ.get(state.ENV_SESSION) or ""
    if session:
        args += ["--session", session]
    proc = ssh_exec(remote, args)
    return {"remote": remote["name"], "job_id": job_id_from(proc.stdout),
            "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


# ---------------------------------------------------------------------------
# project monitor: one long-running process per project on the server
# ---------------------------------------------------------------------------

def new_monitor_id() -> str:
    return "m" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def monitor_rules_path(remote: dict[str, Any], project: str) -> str:
    return _join(str(remote["dir"]), "state", "rules", f"{project}.json")


def rules_upload_script(remote: dict[str, Any], project: str, text: str) -> str:
    """Upload the local rules JSON to state/rules/<project>.json (one ssh line)."""
    path = monitor_rules_path(remote, project)
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return (f"mkdir -p {shlex.quote(_join(str(remote['dir']), 'state', 'rules'))}; "
            f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(path)}")


def load_rules_text(rules_path: str) -> tuple[str, str]:
    """Read and validate a local rules file; returns (project, text)."""
    try:
        text = Path(rules_path).read_text(encoding="utf-8")
    except OSError as err:
        raise RemoteError(f"cannot read rules file {rules_path}: {err}") from err
    try:
        config = json.loads(text)
    except ValueError as err:
        raise RemoteError(f"rules file {rules_path} is not valid JSON: {err}") from err
    if not isinstance(config, dict):
        raise RemoteError(f"rules file {rules_path} must contain a JSON object")
    try:
        config = rules.normalize_rules(config)
    except rules.RulesError as err:
        raise RemoteError(f"rules file {rules_path}: {err}") from err
    project = str(config.get("project") or "").strip()
    if not project:
        raise RemoteError(f"rules file {rules_path} needs a \"project\" name")
    return project, json.dumps(config, ensure_ascii=False, indent=2)


def monitor_args(monitor_ref: str, *, name_regex: str, exclude: list[str] | None = None,
                 empty_min: float = 10.0, stall_min: float = 30.0, poll: float = 60.0,
                 target: str = "", project: str = "", rules_path: str = "") -> list[str]:
    """The exact ``wakey.pyz monitor`` argv (shared with tests and the dry-run)."""
    args = ["monitor", "--id", monitor_ref, "--name-regex", name_regex,
            "--empty-min", str(float(empty_min)), "--stall-min", str(float(stall_min)),
            "--poll", str(float(poll)), "--target", target]
    for item in exclude or []:
        args += ["--exclude", item]
    if project:
        args += ["--project", project]
    if rules_path:
        args += ["--rules", rules_path]
    return args


def monitor_log_path(remote: dict[str, Any], monitor_ref: str) -> str:
    return _join(str(remote["home"]), "logs", f"monitor-{monitor_ref}.log")


def monitor_script(remote: dict[str, Any], monitor_ref: str, args: list[str]) -> str:
    """Detached launch line: setsid + redirects, so it survives the laptop ssh.

    Every line still starts with ``umask 077`` (via the transport seam) and the
    env carries ``WAKEY_SERVER=1`` so the server guardrails and audit apply.
    """
    owner = str(remote.get("owner") or "").strip()
    owner_expr = shlex.quote(owner) if owner else "$(id -un)"
    logdir = _join(str(remote["home"]), "logs")
    log = monitor_log_path(remote, monitor_ref)
    server = " ".join(shlex.quote(str(item)) for item in args)
    return (f"mkdir -p {shlex.quote(logdir)}; cd {shlex.quote(str(remote['dir']))} || exit 1; "
            f"{UMASK}setsid env "
            f"WAKEY_HOME={shlex.quote(str(remote['home']))} WAKEY_SERVER=1 "
            f"WAKEY_DIR={shlex.quote(str(remote['dir']))} WAKEY_OWNER={owner_expr} "
            f"{shlex.quote(str(remote.get('python') or 'python3'))} "
            f"{shlex.quote(str(remote['pyz']))} {server} "
            f"</dev/null >> {shlex.quote(log)} 2>&1 & echo {shlex.quote('job: ' + monitor_ref)}")


def monitor_dry_run(name: str, *, name_regex: str, exclude: list[str] | None = None,
                    empty_min: float = 10.0, stall_min: float = 30.0, poll: float = 60.0,
                    target: str = "", project: str = "", monitor_ref: str | None = None,
                    rules_path: str = "") -> dict[str, Any]:
    """Build the exact launch commands without touching the network (AGENTS 6.6)."""
    remote = get(name)
    ref = monitor_ref or new_monitor_id()
    upload = ""
    server_rules = ""
    if rules_path:
        project, text = load_rules_text(rules_path)
        upload = rules_upload_script(remote, project, text)
        server_rules = monitor_rules_path(remote, project)
    args = monitor_args(ref, name_regex=name_regex, exclude=exclude, empty_min=empty_min,
                        stall_min=stall_min, poll=poll, target=target, project=project,
                        rules_path=server_rules)
    script = monitor_script(remote, ref, args)
    return {"remote": remote["name"], "job_id": ref, "args": args, "script": _umask(script),
            "rules_upload": _umask(upload) if upload else "", "rules_path": server_rules,
            "python": str(remote.get("python") or "python3"),
            "pyz": str(remote["pyz"]), "dir": str(remote["dir"]),
            "home": str(remote["home"]), "log": monitor_log_path(remote, ref)}


def start_monitor(name: str, *, name_regex: str, exclude: list[str] | None = None,
                  empty_min: float = 10.0, stall_min: float = 30.0, poll: float = 60.0,
                  target: str = "", project: str = "", monitor_ref: str | None = None,
                  rules_path: str = "") -> dict[str, Any]:
    """Launch one detached monitor on the server; returns its id and argv."""
    plan = monitor_dry_run(name, name_regex=name_regex, exclude=exclude, empty_min=empty_min,
                           stall_min=stall_min, poll=poll, target=target, project=project,
                           monitor_ref=monitor_ref, rules_path=rules_path)
    remote = get(name)
    if plan["rules_upload"]:
        up = ssh_shell(remote, plan["rules_upload"], timeout=60.0)
        if up.returncode != 0:
            err = up.stderr if isinstance(up.stderr, str) else up.stderr.decode(errors="replace")
            raise RemoteError(
                f"uploading the rules file to {remote['name']} failed "
                f"(exit {up.returncode}): {str(err).strip()[-500:]}")
    proc = ssh_shell(remote, plan["script"], timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
    if proc.returncode != 0 or f"job: {plan['job_id']}" not in out:
        raise RemoteError(
            f"remote monitor failed to start on {remote['name']} (exit {proc.returncode}): "
            f"{(err or out).strip()[-600:]}")
    return plan


def monitor_status_remote(name: str) -> str:
    remote = get(name)
    proc = ssh_exec(remote, ["monitor-status"], timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"remote monitor status failed: {(err or out).strip()[-400:]}")
    return out.strip()


def queue_rows(name: str, project: str = "") -> list[dict[str, Any]]:
    """The project's queue rows on the remote, read-only, as JSON.

    Used to accept a note for a job whose only trace is a row on the lab
    (``pn_k4_s1``): the laptop has no job dir and no wake for it, but it is still
    a job of this project.
    """
    remote = get(name)
    args = ["queue", "list", "--json"]
    if project:
        args += ["--project", project]
    proc = ssh_exec(remote, args, timeout=120.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"remote queue list failed: {(err or out).strip()[-400:]}")
    try:
        data = json.loads(out or "{}")
    except ValueError as err:
        raise RemoteError(f"remote queue list returned invalid JSON: {err}") from err
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("rows", "jobs"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def finalize_monitor(name: str, job_id: str, *, reason: str = "stale meta") -> str:
    """Mark a stale monitor meta stopped through wakey's own finalize path."""
    remote = get(name)
    proc = ssh_exec(remote, ["monitor", "--finalize", job_id, "--reason", reason],
                    timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"remote monitor finalize failed: {(err or out).strip()[-400:]}")
    return out.strip()


def poll_event(remote: dict[str, Any], *, after: int, job_id: str,
               timeout: float = 40.0) -> dict[str, Any] | None:
    """Poll the remote stream until *job_id*'s event shows up (or timeout)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = ssh_exec(remote, stream_once_args(after), timeout=30.0)
        for line in (proc.stdout or "").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "cursor-reset":
                after = int(event.get("max_seq") or 0)
                continue
            if event.get("job") == job_id:
                return event
            if isinstance(event.get("seq"), int) and event["seq"] > after:
                after = event["seq"]
        time.sleep(0.5)
    return None


def smoke_args(remote: dict[str, Any], session: str, name: str) -> list[str]:
    """``wakey run ... -- python -c 'burn five CPU seconds'``."""
    burn = ("import time; t=time.process_time(); "
            "exec(\"while time.process_time()-t < 5: pass\")")
    args = ["run"]
    if name:
        args += ["--name", name]
    if session:
        args += ["--session", session]
    args += ["--", remote.get("python") or "python3", "-c", burn]
    return args


def smoke_command(remote: dict[str, Any], session: str, name: str) -> str:
    return remote_command(remote, smoke_args(remote, session, name))


def smoke(remote: dict[str, Any], *, session: str = "", timeout: float = 90.0,
          log=print) -> dict[str, Any]:
    """Launch a CPU smoke job and wait until its event is readable locally."""
    name = "smoke-" + time.strftime("%H%M%S")
    proc = ssh_exec(remote, stream_once_args(999999999), timeout=30.0)
    cursor = 0
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "cursor-reset":
            cursor = int(event.get("max_seq") or 0)

    log(f"  smoke command: {smoke_command(remote, session, name)}")
    started = ssh_exec(remote, smoke_args(remote, session, name), timeout=60.0)
    job_id = job_id_from(started.stdout)
    if started.returncode != 0 or not job_id:
        raise RemoteError(f"smoke job did not start: {(started.stderr or started.stdout).strip()[-400:]}")
    log(f"  smoke job: {job_id} (waiting for its event on this machine)")
    event = poll_event(remote, after=cursor, job_id=job_id, timeout=timeout)
    if event is None:
        raise RemoteError(f"smoke job {job_id} ran but its event never reached this machine")
    log(f"  smoke event reached this machine: {job_id} {event.get('type')} exit={event.get('exit_code')}")
    return {"job_id": job_id, "event": event}


def describe(name: str) -> str:
    remote = get(name)
    return (f"remote {remote['name']}: ssh {remote['ssh']} dir {remote['dir']} "
            f"python {remote.get('python', 'python3')} home {remote['home']}")


def stream_foreground(name: str, after: int, keepalive: float = 15.0) -> int:
    remote = get(name)
    proc = subprocess.Popen(stream_argv(remote, after, keepalive))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 130


# ---------------------------------------------------------------------------
# project daemon (phase 3a, shadow)
# ---------------------------------------------------------------------------

def new_daemon_id() -> str:
    return "d" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def daemon_args(daemon_ref: str, *, project: str, shadow: bool = True,
                poll: float | None = None, mode: str = "") -> list[str]:
    """The exact ``wakey.pyz daemon run`` argv.

    No ``--rules``: the daemon derives its rules from the project config, so a
    hand-kept rules file can never drift from the config that launches jobs.
    """
    args = ["daemon", "run", "--project", project, "--id", daemon_ref]
    if mode and mode != "shadow":
        args += ["--mode", mode]
    elif shadow:
        args.append("--shadow")
    if poll is not None:
        args += ["--poll", str(float(poll))]
    return args


def daemon_log_path(remote: dict[str, Any], daemon_ref: str) -> str:
    return _join(str(remote["home"]), "logs", f"daemon-{daemon_ref}.log")


def daemon_script(remote: dict[str, Any], daemon_ref: str, args: list[str]) -> str:
    owner = str(remote.get("owner") or "").strip()
    owner_expr = shlex.quote(owner) if owner else "$(id -un)"
    logdir = _join(str(remote["home"]), "logs")
    log = daemon_log_path(remote, daemon_ref)
    server = " ".join(shlex.quote(str(item)) for item in args)
    return (f"mkdir -p {shlex.quote(logdir)}; cd {shlex.quote(str(remote['dir']))} || exit 1; "
            f"{UMASK}setsid env "
            f"WAKEY_HOME={shlex.quote(str(remote['home']))} WAKEY_SERVER=1 "
            f"WAKEY_DIR={shlex.quote(str(remote['dir']))} WAKEY_OWNER={owner_expr} "
            f"{shlex.quote(str(remote.get('python') or 'python3'))} "
            f"{shlex.quote(str(remote['pyz']))} {server} "
            f"</dev/null >> {shlex.quote(log)} 2>&1 & echo {shlex.quote('job: ' + daemon_ref)}")


def daemon_dry_run(name: str, *, project: str, shadow: bool = True,
                   poll: float | None = None, mode: str = "",
                   daemon_ref: str | None = None) -> dict[str, Any]:
    """Build the exact launch commands without touching the network (AGENTS 6.6)."""
    remote = get(name)
    ref = daemon_ref or new_daemon_id()
    window = window_script(remote, project)
    args = daemon_args(ref, project=project, shadow=shadow, poll=poll, mode=mode)
    script = daemon_script(remote, ref, args)
    return {"remote": remote["name"], "job_id": ref, "args": args,
            "script": _umask(script), "window": _umask(window),
            "python": str(remote.get("python") or "python3"),
            "pyz": str(remote["pyz"]), "dir": str(remote["dir"]),
            "home": str(remote["home"]), "log": daemon_log_path(remote, ref)}


def window_script(remote: dict[str, Any], project: str) -> str:
    """Tell the daemon where the watcher's plan and status table live (read-only)."""
    base = str(remote["dir"])
    return (f"test -d {shlex.quote(base)} && "
            f"ls -la {shlex.quote(_join(base, 'state'))} >/dev/null")


def start_daemon(name: str, *, project: str, shadow: bool = True,
                 poll: float | None = None, mode: str = "",
                 daemon_ref: str | None = None) -> dict[str, Any]:
    """Launch one detached shadow daemon on the server; returns its id and argv."""
    plan = daemon_dry_run(name, project=project, shadow=shadow, poll=poll, mode=mode,
                          daemon_ref=daemon_ref)
    remote = get(name)
    proc = ssh_shell(remote, plan["script"], timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
    if proc.returncode != 0 or f"job: {plan['job_id']}" not in out:
        raise RemoteError(
            f"remote daemon failed to start on {remote['name']} (exit {proc.returncode}): "
            f"{(err or out).strip()[-600:]}")
    return plan


def daemon_status_remote(name: str) -> str:
    remote = get(name)
    proc = ssh_exec(remote, ["daemon", "status"], timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise RemoteError(f"remote daemon status failed: {(err or out).strip()[-400:]}")
    return out.strip()


def daemon_status_rows(name: str, project: str = "") -> list[dict[str, Any]]:
    """Structured heartbeat rows (including reload generation and liveness)."""
    remote = get(name)
    args = ["daemon", "status", "--json"]
    if project:
        args += ["--project", project]
    proc = ssh_exec(remote, args, timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
    if proc.returncode != 0:
        raise RemoteError(f"remote daemon status failed: {(err or out).strip()[-400:]}")
    try:
        rows = json.loads(out.strip() or "[]")
    except ValueError as exc:
        raise RemoteError(f"remote daemon status was not JSON: {(err or out).strip()[-300:]}") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RemoteError("remote daemon status returned an unexpected JSON shape")
    return rows


def stop_daemon(name: str, daemon_ref: str) -> str:
    """Stop one shadow daemon through its own job-scoped STOP file (no signals)."""
    remote = get(name)
    path = _join(str(remote["home"]), "jobs", daemon_ref, "STOP")
    script = (f"mkdir -p {shlex.quote(_join(str(remote['home']), 'jobs', daemon_ref))} && "
              f"printf 'stop\\n' > {shlex.quote(path)}")
    proc = ssh_shell(remote, script, timeout=60.0)
    out = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode(errors="replace")
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
    if proc.returncode != 0:
        raise RemoteError(f"remote daemon stop failed: {(err or out).strip()[-400:]}")
    return path


if __name__ == "__main__":  # pragma: no cover - manual helper
    if len(sys.argv) > 2:
        sys.exit(stream_foreground(sys.argv[1], int(sys.argv[2])))
    sys.exit(2)
