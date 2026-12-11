"""The ``.trash`` helper container: the only way to move root-owned job output.

Job containers run as root, so their outputs belong to root and ``michael`` cannot
move them from the host.  The helper is a labelled container of the project's own
image that performs exactly one ``mv``:

* the source must live inside one of the project's **read-write** mounts (never a
  read-only mount, never the mount root itself, never the wakey dir or anything
  that contains it);
* the destination must be under ``<project root>/.trash/<timestamp>/`` — the same
  rule as AGENTS.md §6.2, only the mover is inside the container because the host
  user has no permission;
* nothing else is mounted and no shell is composed from untrusted text: every path
  is quoted and refused when it contains a control character.

The helper never deletes: it moves.  Emptying ``.trash`` stays a manual step.
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Callable

from wakey import project

Shell = Callable[[str], "tuple[int, str, str]"]

SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./@+,:=% -]+$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
TS_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")


class TrashError(Exception):
    """The helper refuses this move."""


def _bad(path: str, why: str) -> None:
    raise TrashError(f"refusing to move {path!r}: {why}")


def _check_path(path: str, *, what: str = "path") -> str:
    if not path or not path.startswith("/"):
        _bad(path, f"{what} must be an absolute server path")
    if CONTROL_RE.search(path):
        _bad(path, "control characters in a path")
    if ".." in path.split("/"):
        _bad(path, "a path with a '..' component")
    if not SAFE_PATH_RE.match(path):
        _bad(path, "a path with unexpected characters")
    return path.rstrip("/") or "/"


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def rw_mounts(config: dict[str, Any]) -> list[dict[str, str]]:
    return [dict(spec) for spec in config["mounts"]["rw"]]


def project_root_host(config: dict[str, Any]) -> str:
    """Host path of the project repo (``workdir`` mapped back through the mounts)."""
    root = project.host_path(config, config["workdir"])
    if root is None:
        raise TrashError(f"workdir {config['workdir']} is not visible through any mount")
    return _check_path(root, what="project root")


def check_source(config: dict[str, Any], path: str, *, wakey_dir: str) -> dict[str, str]:
    """The mount that holds *path*; refuses anything the helper must not touch."""
    source = _check_path(path)
    wakey = _check_path(wakey_dir, what="wakey dir")
    if _under(source, wakey) or _under(wakey, source):
        _bad(source, "it is the wakey dir or contains it")
    for spec in rw_mounts(config):
        host = _check_path(spec["host"], what="mount host")
        if source == host:
            _bad(source, "it is a read-write mount root, not a path inside one")
        if _under(source, host):
            return spec
    raise TrashError(
        f"refusing to move {source!r}: only paths inside the project's read-write "
        f"mounts may be moved ({', '.join(s['host'] for s in rw_mounts(config)) or 'none'})")


def trash_root(config: dict[str, Any]) -> str:
    return f"{project_root_host(config)}/.trash"


def check_target(config: dict[str, Any], target: str) -> str:
    """The destination must sit under ``<project root>/.trash/``, and not be it."""
    destination = _check_path(target)
    root = trash_root(config)
    if not _under(destination, root) or destination == root.rstrip("/"):
        _bad(destination, f"the destination must be under {root}/<timestamp>/")
    return destination


def plan(config: dict[str, Any], path: str, *, ts: str, wakey_dir: str,
         dest: str | None = None) -> dict[str, str]:
    """Resolve one move: source, mount, destination (no command yet)."""
    if not TS_RE.match(ts or ""):
        raise TrashError(f"bad trash timestamp {ts!r}; expected yyyyThhmmssZ")
    spec = check_source(config, path, wakey_dir=wakey_dir)
    source = _check_path(path)
    relative = source[len(spec["host"].rstrip("/")) + 1:]
    target = dest or f"{trash_root(config)}/{ts}/{relative}"
    target = check_target(config, target)
    return {"source": source, "target": target, "mount": spec["host"],
            "mode": spec.get("mode", "rw")}


def helper_argv(config: dict[str, Any], path: str, *, ts: str, wakey_dir: str,
                image: str | None = None, name: str = "", dest: str | None = None) -> list[str]:
    """The exact ``docker run --rm`` argv that performs the move."""
    move = plan(config, path, ts=ts, wakey_dir=wakey_dir, dest=dest)
    root = project_root_host(config)
    prefix = project.name_prefix(config)
    container = name or f"{prefix}trash-{ts}"
    argv = ["run", "--rm", "--name", container,
            "--label", f"wakey.owner={config['owner']}",
            "--label", f"wakey.project={config['project']}",
            "--label", "wakey.role=trash",
            "--pull=never"]
    seen = {root}
    argv += ["-v", f"{root}:{root}:rw"]
    for spec in rw_mounts(config):
        host = _check_path(spec["host"], what="mount host")
        if host in seen:
            continue
        seen.add(host)
        argv += ["-v", f"{host}:{host}:rw"]
    argv += ["-w", root, image or project.image_for(config, config["default_family"])]
    script = (f"mkdir -p {shlex.quote(move['target'].rsplit('/', 1)[0])} && "
              f"mv -- {shlex.quote(move['source'])} {shlex.quote(move['target'])}")
    argv += ["sh", "-c", script]
    return argv


def run(shell: Shell, config: dict[str, Any], path: str, *, ts: str, wakey_dir: str,
        image: str | None = None, name: str = "") -> dict[str, Any]:
    """Run the helper on the server through the shell seam and report the result."""
    argv = helper_argv(config, path, ts=ts, wakey_dir=wakey_dir, image=image, name=name)
    command = "docker " + " ".join(shlex.quote(part) for part in argv)
    rc, out, err = shell(command)
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")
    return {"ok": int(rc) == 0, "command": command, "stdout": out or "",
            "stderr": err or ""}
