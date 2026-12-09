"""Remote install / uninstall orchestration (S3).

Imported lazily by ``wakey install --remote`` / ``wakey uninstall --remote`` /
``wakey doctor`` so the core never imports the ssh transport.

Ordered install, stopping at the first failure with a message that names the
step:

1. ssh reachable (BatchMode);
2. python3 >= 3.10 on the server;
3. remote dir: ``/data/$USER/wakeywakey`` when ``/data/$USER`` is writable,
   else ``~/.wakeywakey``;
4. upload ``wakey.pyz`` (the replaced copy is moved to ``<dir>/.trash/``);
5. add the remote to the plugin config (``<WAKEY_HOME>/remotes.json``);
6. run a 5 s CPU smoke job and wait for its event to reach this machine.

``--dry-run`` performs only the read-only probes (1-3), then prints the exact
upload command, config diff and smoke command without changing anything.
"""
from __future__ import annotations

import difflib
import json
import os
import time
from pathlib import Path
from typing import Any

from wakey import remote, state

TOTAL_STEPS = 6


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _join(directory: str, *parts: str) -> str:
    """Join remote paths with forward slashes (works for posix and fake local dirs)."""
    return directory.rstrip("/\\").replace("\\", "/") + "/" + "/".join(parts)


def remotes(host: str) -> str:
    """Display name for a host spec: ``user@host:port`` -> ``host``."""
    spec = remote.parse_host(host)
    return spec["ssh"].rsplit("@", 1)[-1]


def _json_diff(before: dict[str, Any], after: dict[str, Any], path: Path) -> str:
    old = json.dumps({"remotes": before}, indent=2, sort_keys=True).splitlines()
    new = json.dumps({"remotes": after}, indent=2, sort_keys=True).splitlines()
    return "\n".join(difflib.unified_diff(
        old, new, fromfile=f"{path} (current)", tofile=f"{path} (after)", lineterm=""))


def install(host: str, *, dry_run: bool, log=print) -> int:
    """Install wakey on *host*; returns a shell exit code."""
    name = remotes(host)
    mode = " [dry-run]" if dry_run else ""
    log(f"remote install {name!r} -> {host}{mode}")
    log(f"local remotes file: {remote.remotes_file()}")
    step = 0
    try:
        step = 1
        log("[1/6] ssh reachable (BatchMode)")
        remote.ping(remote.parse_host(host), timeout=20.0)
        log(f"  OK: ssh {remote.parse_host(host)['ssh']} works")

        record: dict[str, Any] = {"name": name, **remote.parse_host(host),
                                  "added_at": _now()}
        step = 2
        log("[2/6] python3 >= 3.10 on the server")
        version = remote.python_version(remote.parse_host(host))
        if version < remote.MIN_PYTHON:
            raise remote.RemoteError(
                f"python3 is {'.'.join(map(str, version))}; 3.10 or newer is required")
        log(f"  OK: python3 {'.'.join(map(str, version))}")

        step = 3
        log("[3/6] pick the remote directory")
        directory = remote.resolve_dir(remote.parse_host(host))
        if dry_run:
            log(f"  remote dir: {directory} (would be created with mkdir -p)")
        else:
            remote.make_dir(remote.parse_host(host), directory)
            log(f"  OK: {directory}")
        record.update({"dir": directory, "python": "python3",
                       "pyz": _join(directory, remote.PYZ_NAME),
                       "home": _join(directory, "state")})

        step = 4
        log("[4/6] upload wakey.pyz")
        pyz = remote.build_pyz()
        data = pyz.read_bytes()
        log(f"  upload: {remote.upload_command(remote.parse_host(host), directory)}")
        if dry_run:
            log(f"  would upload {len(data)} bytes from {pyz}")
        else:
            remote.upload_pyz(remote.parse_host(host), directory, data)
            log(f"  OK: {directory}/{remote.PYZ_NAME} ({len(data)} bytes)")

        step = 5
        log("[5/6] add the remote to the plugin config")
        before = remote.load_remotes()
        after = dict(before)
        after[name] = record
        diff = _json_diff(before, after, remote.remotes_file())
        log("\n".join("  " + line for line in diff.splitlines()) or "  (no change)")
        if dry_run:
            log(f"  would write {remote.remotes_file()}")
        else:
            remote.add_remote(None, record)
            log(f"  OK: wrote {remote.remotes_file()}")

        step = 6
        log("[6/6] smoke job: 5 s CPU on the server, event back here")
        if dry_run:
            log(f"  smoke command: {remote.smoke_command(record, '', 'smoke-HHMMSS')}")
            log("  would start it and wait for its event to reach this machine")
            log("dry-run: nothing was changed")
            return 0
        remote.smoke(record,
                     session=os.environ.get(state.ENV_SESSION) or "",
                     log=lambda line: log(line))
        log("install complete. Restart dsh (or reload the profile) so the plugin "
            "picks up the new remote.")
        return 0
    except remote.RemoteError as exc:
        log(f"stopped at step {step}/{TOTAL_STEPS}: {exc}")
        return 1


def uninstall(host: str, *, dry_run: bool, log=print) -> int:
    """Forget *host* locally and move its remote pyz into ``.trash/``."""
    name = remotes(host)
    mode = " [dry-run]" if dry_run else ""
    log(f"remote uninstall {name!r} ({host}){mode}")
    step = 0
    try:
        step = 1
        log("[1/3] ssh reachable (BatchMode)")
        record = remote.get(name)
        remote.ping(remote.parse_host(host), timeout=20.0)
        log("  OK")

        step = 2
        log("[2/3] move the remote zipapp to .trash")
        pyz = record.get("pyz") or _join(record.get("dir", ""), remote.PYZ_NAME)
        trash = _join(record.get("dir", ""), remote.TRASH,
                      f"{remote.PYZ_NAME}.$(date +%s)")
        log(f"  move: {pyz} -> {trash}")
        if not dry_run:
            proc = remote.ssh_shell(remote.parse_host(host),
                                    f"if [ -f {pyz} ]; then mv {pyz} {trash}; fi",
                                    timeout=30.0)
            if proc.returncode != 0:
                raise remote.RemoteError("could not move the remote zipapp to .trash")

        step = 3
        log("[3/3] remove the remote from the plugin config")
        before = remote.load_remotes()
        after = dict(before)
        after.pop(name, None)
        diff = _json_diff(before, after, remote.remotes_file())
        log("\n".join("  " + line for line in diff.splitlines()) or "  (no change)")
        if dry_run:
            log("dry-run: nothing was changed")
            return 0
        remote.remove_remote(None, name)
        log("uninstall complete. Restart dsh so the plugin stops the ssh stream.")
        return 0
    except remote.RemoteError as exc:
        log(f"stopped at step {step}/3: {exc}")
        return 1


def doctor_remotes(log=print) -> list[str]:
    """Probe every configured remote; return human-readable failures."""
    failures: list[str] = []
    try:
        configured = remote.load_remotes()
    except Exception as exc:  # noqa: BLE001 - a broken file must not hide the rest
        failures.append(f"remotes.json unreadable: {exc}")
        return failures
    if not configured:
        log("remote: none configured (fine)")
        return failures
    for name, record in sorted(configured.items()):
        try:
            spec = {"name": name, **{k: record[k] for k in ("ssh", "port") if k in record}}
            remote.ping(spec, timeout=15.0)
            version = remote.python_version(spec)
            proc = remote.ssh_shell(spec, f"test -f {record['pyz']}")
            if proc.returncode != 0:
                raise remote.RemoteError(f"pyz missing at {record['pyz']}")
            log(f"remote {name}: OK ssh {record['ssh']} python "
                f"{'.'.join(map(str, version))} pyz present")
        except Exception as exc:  # noqa: BLE001
            line = f"remote {name}: FAIL {exc}"
            log(line)
            failures.append(line)
    return failures
