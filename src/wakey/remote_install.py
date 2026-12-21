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
``--upload-only`` stops after step 4 (sha256-verified upload; the replaced copy
is moved to ``.trash/``): it leaves ``remotes.json`` untouched and runs no
smoke job.
"""
from __future__ import annotations

import difflib
import json
import os
import shlex
import time
from pathlib import Path
from typing import Any

from wakey import guard, remote, state

TOTAL_STEPS = 6

# An orphan is an event with neither a dsh session nor a delivery target: nothing
# can receive it.  Monitor events carry target=..., so they are not orphans.
_ORPHAN_CODE = "\n".join([
    "import json, sys",
    "n = 0",
    'for line in open(sys.argv[1], encoding="utf-8"):',
    "    try:",
    "        event = json.loads(line)",
    "    except ValueError:",
    "        continue",
    '    if not event.get("session") and not event.get("target"):',
    "        n += 1",
    "print(n)",
])
_ORPHAN_PROBE = "python3 -c '" + _ORPHAN_CODE + "' "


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


def install(host: str, *, dry_run: bool, upload_only: bool = False, log=print) -> int:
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
        owner = remote.server_owner(remote.parse_host(host))
        log(f"  OK: ssh {remote.parse_host(host)['ssh']} works as {owner}")

        record: dict[str, Any] = {"name": name, **remote.parse_host(host), "owner": owner,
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
        log(f"  clear a leftover STOP first, then upload: "
            f"{remote.upload_command(remote.parse_host(host), directory)}")
        if dry_run:
            log(f"  would upload {len(data)} bytes from {pyz}")
            log(f"  would verify: {remote.permissions_command(directory)}")
        else:
            remote.upload_pyz(remote.parse_host(host), directory, data)
            log(f"  OK: {directory}/{remote.PYZ_NAME} ({len(data)} bytes)")
            for line in remote.check_permissions(remote.parse_host(host), directory, owner):
                log(f"  perms: {line}")

        if upload_only:
            log("[5/6] skipped: --upload-only leaves the local remote config untouched")
            log("[6/6] skipped: --upload-only runs no smoke job")
            log(f"upload complete: {directory}/{remote.PYZ_NAME} in place (sha256 verified)")
            return 0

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
        session = os.environ.get(state.ENV_SESSION) or ""
        if dry_run:
            log(f"  smoke command: {remote.smoke_command(record, session, 'smoke-HHMMSS')}")
            if not session:
                log("  no DSH_SESSION_ID: transport-only check (the smoke event will be orphan)")
            log("  would start it and wait for its event to reach this machine")
            log("dry-run: nothing was changed")
            return 0
        if not session:
            log("  no DSH_SESSION_ID in this shell: transport-only (the event will be orphan)")
        remote.smoke(record, session=session, log=lambda line: log(line))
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
        log("[2/3] create STOP and move the pyz + state to .trash")
        log(f"  command: {remote.uninstall_command(record)}")
        if not dry_run:
            proc = remote.ssh_shell(record,
                                    remote._uninstall_script(str(record.get("dir", ""))),
                                    timeout=60.0)
            if proc.returncode != 0:
                raise remote.RemoteError("could not move the remote pyz/state to .trash")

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


def doctor_remotes(log=print, *, stats: dict[str, int] | None = None) -> list[str]:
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
    local_pyz = remote.REPO_ROOT / "dist" / "wakey.pyz"
    local_sha = ""
    if local_pyz.is_file():
        try:
            local_sha = guard.sha256_bytes(local_pyz.read_bytes())
        except OSError:
            local_sha = ""
    for name, record in sorted(configured.items()):
        try:
            spec = {"name": name, **{k: record[k] for k in ("ssh", "port") if k in record}}
            remote.ping(spec, timeout=15.0)
            version = remote.python_version(spec)
            proc = remote.ssh_shell(spec, f"test -f {record['pyz']}")
            if proc.returncode != 0:
                raise remote.RemoteError(f"pyz missing at {record['pyz']}")
            pyz_sha = ""
            try:
                sha_proc = remote.ssh_shell(spec, f"sha256sum {shlex.quote(str(record['pyz']))}")
                pyz_sha = guard.parse_sha256sum((sha_proc.stdout or "").strip())
            except Exception:  # noqa: BLE001 - sha is advisory
                pyz_sha = ""
            orphans = 0
            home = str(record.get("home") or "")
            if home:
                try:
                    grep_proc = remote.ssh_shell(
                        spec,
                        _ORPHAN_PROBE + shlex.quote(home + "/events.jsonl"))
                    text = (grep_proc.stdout or "").strip()
                    orphans = int(text) if text.isdigit() else 0
                except Exception:  # noqa: BLE001
                    orphans = 0
            log(f"remote {name}: OK ssh {record['ssh']} python "
                f"{'.'.join(map(str, version))} pyz present "
                f"sha {pyz_sha[:12] or '?'} orphans {orphans}")
            if local_sha and pyz_sha and local_sha != pyz_sha:
                log(f"remote {name}: WARN server pyz differs from "
                    f"{local_pyz} (run wakey install --remote {name} to update)")
                if stats is not None:
                    stats["warnings"] = stats.get("warnings", 0) + 1
        except Exception as exc:  # noqa: BLE001
            line = f"remote {name}: FAIL {exc}"
            log(line)
            failures.append(line)
    return failures
