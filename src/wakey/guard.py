"""Server-side guardrails for the shared lab server (AGENTS.md section 6).

The same zipapp runs on the laptop and on the server. Server mode is switched on
by the remote transport, which prefixes every command with::

    WAKEY_SERVER=1 WAKEY_DIR=<wakey dir> WAKEY_OWNER=<server user>

In server mode this module enforces, in code:

* refuse to run as root, or if ``WAKEY_DIR`` is not owned by the current user;
* every write/move target must realpath inside ``WAKEY_DIR`` or
  ``/tmp/wakey-<owner>-*``; symlinks are resolved first, so an escaping symlink
  is refused;
* there is no delete: discarding means moving into ``<dir>/.trash/<ts>/``;
* a process may only be signalled if its pid is recorded in the job meta, its
  owner is the current user, and its kernel start time matches the record;
* a container may only be stopped/removed if its name starts with
  ``wakey-<owner>-`` and its label ``wakey.owner`` equals the owner;
* ``<dir>/STOP`` makes streams and supervisors exit without touching jobs;
* at most four running jobs (test containers) at a time;
* ``umask 077`` so other users cannot read our state, logs or audit;
* one line in ``<dir>/audit.log`` for every action.

Nothing here runs on the laptop (``WAKEY_SERVER`` unset).
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

try:  # POSIX only; Windows (local tests) has no pwd
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None  # type: ignore[assignment]

from wakey import state
from wakey.util import iso, pid_alive, proc_start

ENV_SERVER = "WAKEY_SERVER"
ENV_DIR = "WAKEY_DIR"
ENV_OWNER = "WAKEY_OWNER"
ENV_SESSION = state.ENV_SESSION
TRASH = ".trash"
STOP_FILE = "STOP"
AUDIT_FILE = "audit.log"
MAX_RUNNING_JOBS = 4
DOCKER_PREFIX = "wakey-{owner}-"
DOCKER_OWNER_LABEL = "wakey.owner"
DOCKER_CPUS = "1"
DOCKER_MEMORY = "512m"


class Refused(RuntimeError):
    """A server-side action was refused by the guardrails."""


# ---------------------------------------------------------------------------
# identity and mode
# ---------------------------------------------------------------------------

def _build_default_server_guard() -> bool:
    """True for a zipapp built normally (``scripts/build_pyz.py`` defaults to on).

    The flag lives in a generated ``wakey/_build.py`` inside the archive; a
    source checkout has no such module, so the laptop stays unguarded unless the
    transport sets ``WAKEY_SERVER=1``. Building with ``--no-server-guard`` is an
    explicit opt-out and is never used for the lab artifact.
    """
    try:
        from wakey import _build  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - absent in a source checkout
        return False
    return bool(getattr(_build, "DEFAULT_SERVER_GUARD", False))


def active() -> bool:
    value = os.environ.get(ENV_SERVER)
    if value is None or value == "":
        return _build_default_server_guard()
    return value == "1"


def euid() -> int:
    try:
        return os.geteuid()  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - Windows (tests only)
        return 0


def owner() -> str:
    explicit = os.environ.get(ENV_OWNER, "").strip()
    if explicit:
        return explicit
    if pwd is None:  # pragma: no cover - Windows
        return os.environ.get("USER") or os.environ.get("USERNAME") or ""
    try:
        return pwd.getpwuid(euid()).pw_name
    except KeyError:  # pragma: no cover
        return os.environ.get("USER") or ""


def root() -> Path:
    raw = os.environ.get(ENV_DIR, "").strip()
    if raw:
        return Path(os.path.realpath(raw))
    return Path(os.path.realpath(state.home()))


def session_id() -> str:
    return os.environ.get(ENV_SESSION) or ""


# ---------------------------------------------------------------------------
# entry checks
# ---------------------------------------------------------------------------

def enter() -> None:
    """First call in every server command: identity, umask, ownership, audit."""
    if not active():
        return
    if euid() == 0:
        raise Refused("refusing to run wakey as root on the lab server")
    base = root()
    if not base.is_dir():
        raise Refused(f"wakey dir {base} does not exist")
    try:
        st = base.stat()
    except OSError as exc:
        raise Refused(f"cannot stat wakey dir {base}: {exc}") from exc
    if st.st_uid != euid():
        raise Refused(f"wakey dir {base} is not owned by {owner()} (uid {st.st_uid})")
    _apply_umask()
    audit("session-start", str(base))


def _apply_umask() -> None:
    """Others on the shared server must not read our state, logs or audit."""
    os.umask(0o077)


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------

def audit(action: str, target: str = "", session: str | None = None) -> None:
    """Append one line to ``<dir>/audit.log`` (mode 0600); never raises.

    ``session`` overrides the ``DSH_SESSION_ID`` field; a stream passes the
    laptop hostname here because one ssh stream is not tied to one session.
    """
    if not active():
        return
    path = root() / AUDIT_FILE
    who = session or session_id() or "-"
    line = f"{iso()} session={who} action={action} target={target}\n"
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# path allowlist
# ---------------------------------------------------------------------------

def _in_tmp(path: str, who: str) -> bool:
    pattern = f"/tmp/wakey-{who}-*"
    parts = Path(path).parts
    for i in range(1, len(parts) + 1):
        candidate = "/".join(parts[:i]) or "/"
        if fnmatch.fnmatchcase(candidate, pattern):
            return True
    return False


def check_target(path: Path | str) -> Path:
    """Resolve *path* and refuse unless it stays inside the wakey dir or /tmp/wakey-<me>-*."""
    if not active():
        return Path(path)
    resolved = Path(os.path.realpath(str(path)))
    base = root()
    inside = resolved == base or base in resolved.parents
    if not inside and not _in_tmp(str(resolved), owner()):
        raise Refused(f"refusing to write {path} -> {resolved}: outside {base} and /tmp/wakey-{owner()}-*")
    audit("write", str(resolved))
    return resolved


def check_move(src: Path | str, dst: Path | str) -> tuple[Path, Path]:
    if not active():
        return Path(src), Path(dst)
    source = Path(os.path.realpath(str(src)))
    base = root()
    if not (source == base or base in source.parents):
        raise Refused(f"refusing to move {src}: source is outside {base}")
    target = check_target(dst)
    return source, target


def trash_dir() -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    directory = root() / TRASH / stamp
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def discard(path: Path | str) -> Path:
    """move *path* into ``<dir>/.trash/<ts>/``; refuses sources outside the dir."""
    if not active():
        raise Refused("discard() is only used in server mode")
    source = Path(os.path.realpath(str(path)))
    base = root()
    if not (source == base or base in source.parents):
        raise Refused(f"refusing to discard {path}: outside {base}")
    if source == base:
        raise Refused("refusing to discard the wakey dir itself")
    target = trash_dir() / source.name
    os.replace(source, target)
    audit("trash", f"{source} -> {target}")
    return target


# ---------------------------------------------------------------------------
# STOP file
# ---------------------------------------------------------------------------

def stop_requested() -> bool:
    return active() and (root() / STOP_FILE).exists()


def check_stop() -> None:
    if stop_requested():
        raise Refused(f"{root() / STOP_FILE} exists: wakey is stopping")


# ---------------------------------------------------------------------------
# signals: only our pids, right owner, right start time
# ---------------------------------------------------------------------------

def _proc_uid(pid: int) -> int:
    return Path(f"/proc/{int(pid)}").stat().st_uid


def _proc_start(pid: int) -> int | None:
    return proc_start(int(pid))


def recorded_pids(meta: dict[str, Any]) -> set[int]:
    out: set[int] = set()
    for key in ("pid", "supervisor_pid"):
        value = meta.get(key)
        if isinstance(value, int) and value > 0:
            out.add(value)
    return out


def check_pid(pid: int, meta: dict[str, Any]) -> None:
    """Refuse unless *pid* is ours: in meta, owned by us, same start time."""
    if not active():
        return
    pid = int(pid)
    if pid <= 0:
        raise Refused(f"refusing to signal invalid pid {pid}")
    if pid not in recorded_pids(meta):
        raise Refused(f"refusing to signal pid {pid}: not recorded in this job's meta")
    try:
        actual_uid = _proc_uid(pid)
    except OSError as exc:
        raise Refused(f"refusing to signal pid {pid}: cannot read owner ({exc})") from exc
    if actual_uid != euid():
        raise Refused(f"refusing to signal pid {pid}: owned by uid {actual_uid}, not us")
    recorded = meta.get("pid_start")
    actual = _proc_start(pid)
    if recorded is not None and actual is not None and int(recorded) != int(actual):
        raise Refused(f"refusing to signal pid {pid}: start time {actual} != recorded {recorded}")


def signal_pid(pid: int, meta: dict[str, Any], *, grace: float = 5.0) -> None:
    """Checked terminate: guard first, then the platform helper."""
    check_pid(pid, meta)
    audit("signal", f"pid={pid}")
    from wakey.util import terminate_pid

    terminate_pid(int(pid), grace=grace)


# ---------------------------------------------------------------------------
# docker
# ---------------------------------------------------------------------------

def _docker_inspect_label(name: str) -> str:
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f",
             '{{index .Config.Labels "%s"}}' % DOCKER_OWNER_LABEL, name],
            capture_output=True, text=True, timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def check_docker(name: str) -> None:
    """Refuse unless *name* has our prefix and our label."""
    if not active():
        return
    who = owner()
    prefix = DOCKER_PREFIX.format(owner=who)
    if not name.startswith(prefix):
        raise Refused(f"refusing docker action on {name!r}: name must start with {prefix}")
    label = _docker_inspect_label(name)
    if label != who:
        raise Refused(f"refusing docker action on {name!r}: label {DOCKER_OWNER_LABEL}={label!r}, not {who!r}")
    audit("docker", name)


def docker_run_args(*, image: str, command: list[str], name: str,
                    mounts: list[tuple[str, str]] | None = None) -> list[str]:
    """Build constrained ``docker run`` argv for a test container.

    ``--pull=never`` (images already on the server), no ``--gpus``, one CPU,
    512 MiB, label + name prefix, and every bind mount must live under the
    wakey dir. Returns just the argv; the caller runs it (after approval).
    """
    who = owner()
    base = root()
    full_name = name if name.startswith(DOCKER_PREFIX.format(owner=who)) else DOCKER_PREFIX.format(owner=who) + name
    args = ["run", "-d", "--name", full_name, "--label", f"{DOCKER_OWNER_LABEL}={who}",
            "--cpus", DOCKER_CPUS, "--memory", DOCKER_MEMORY, "--pull=never"]
    for host, target in (mounts or []):
        host_path = Path(os.path.realpath(host))
        if not (host_path == base or base in host_path.parents):
            raise Refused(f"refusing mount {host}: outside {base}")
        args += ["-v", f"{host_path}:{target}"]
    args += [image, *command]
    return args


# ---------------------------------------------------------------------------
# concurrency cap
# ---------------------------------------------------------------------------

def is_test_job(meta: dict[str, Any]) -> bool:
    """A test job is ``--test`` or a ``smoke-*`` job; real jobs are never capped."""
    return bool(meta.get("test")) or str(meta.get("name") or "").startswith("smoke-")


def running_jobs() -> list[Path]:
    """Job dirs whose meta says running and whose recorded process is alive."""
    out: list[Path] = []
    for directory in state.all_job_dirs():
        try:
            meta = state.load_meta(directory)
        except OSError:
            continue
        if str(meta.get("status") or "") not in ("starting", "running", "stalled"):
            continue
        alive = pid_alive(meta.get("pid"), meta.get("pid_start")) or pid_alive(
            meta.get("supervisor_pid"), meta.get("supervisor_start"))
        if alive:
            out.append(directory)
    return out


def running_test_jobs() -> list[Path]:
    out: list[Path] = []
    for directory in running_jobs():
        try:
            meta = state.load_meta(directory)
        except OSError:
            continue
        if is_test_job(meta):
            out.append(directory)
    return out


def check_concurrency(limit: int = MAX_RUNNING_JOBS) -> None:
    """Cap only test jobs (``--test`` / ``smoke-*``); real jobs are not limited."""
    if not active():
        return
    running = running_test_jobs()
    if len(running) >= limit:
        names = ", ".join(path.name for path in running)
        raise Refused(f"refusing to start a test job: {len(running)} already running "
                      f"(limit {limit}: {names})")


# ---------------------------------------------------------------------------
# checksum for uploads
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_sha256sum(output: str) -> str:
    """First 64-hex token in ``sha256sum`` output."""
    match = re.search(r"\b[0-9a-fA-F]{64}\b", output or "")
    return match.group(0).lower() if match else ""
