"""Validation shared by ``wakey pin`` for the plugin's live-session snapshot.

A pin names a live session working in the project's workspace.  The plugin
publishes the workspace of every live session on each poll; the CLI checks that
snapshot before saving a pin, and the plugin repeats the check at delivery.
--force bypasses liveness/workspace checks, except that the WakeyWakey
workspace's own sessions may never be pinned for another project.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import events, state
from .util import FileLock, pid_alive, read_json, write_json

PLUGIN_STATE_FILE = "wakey-plugin-state.json"
LIVE_SNAPSHOT_MAX_AGE_S = 15.0
WORKSPACE_TARGET_PREFIX = "workspace:"
REGISTRATIONS_FILE = "registrations.json"
REGISTRATION_FILE = ".wakey/session.json"
SESSION_PINS_FILE = "session-pins.json"
HOSTS_DIRNAME = "hosts"


class RegistrationError(RuntimeError):
    """A registration was refused; nothing was written."""


def _audit_lifecycle(root: Path, action: str, target: str, session: str,
                     detail: str = "") -> None:
    """Best-effort local audit for registration/supersession and refusals."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean = " ".join(str(detail or "").split())
    line = (f"{stamp} session={session or '-'} action={action} "
            f"target={target} detail={clean}\n")
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (root / "audit.log").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
    except OSError:
        pass  # an audit failure must not replace the real registration error


def normalize_workspace(path: Any) -> str:
    """Compare workspaces the way the bridge does: case, separators, dot parts."""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.expanduser(raw)))


def protected_workspace(home: Path | None = None) -> Path:
    r"""The repo owning this WAKEY_HOME (``D:\WakeyWakey\.wakey`` -> repo root)."""
    root = Path(home) if home is not None else state.home()
    return root.resolve().parent


def decode_pin(value: Any) -> dict[str, Any] | None:
    """Plain string is a normal pin; ``{session, force:true}`` is a forced pin."""
    if isinstance(value, str):
        sid = value.strip()
        return {"session": sid, "force": False} if sid else None
    if isinstance(value, dict) and isinstance(value.get("session"), str):
        sid = value["session"].strip()
        return {"session": sid, "force": value.get("force") is True} if sid else None
    return None


def encode_pin(session: str, force: bool = False) -> str | dict[str, Any]:
    return {"session": session, "force": True} if force else session


def _route(project: str, session: str, workspace: str, *, source: str,
           force: bool = False, registered_at: str = "") -> dict[str, Any]:
    return {
        "project": project,
        "session": session,
        "workspace": workspace,
        "registered_at": registered_at,
        "source": source,
        "force": bool(force),
    }


def _canonical_routes(root: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = read_json(root / REGISTRATIONS_FILE, {}) or {}
    except (OSError, ValueError):
        raw = {}
    routes: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return routes
    for project, entry in raw.items():
        if not isinstance(project, str) or not isinstance(entry, dict):
            continue
        session = entry.get("session")
        workspace = entry.get("workspace")
        if not isinstance(session, str) or not session.strip():
            continue
        if not isinstance(workspace, str) or not workspace.strip():
            continue
        routes[project] = _route(
            project, session.strip(), workspace.strip(),
            source=str(entry.get("source") or "register"),
            force=entry.get("force") is True,
            registered_at=str(entry.get("registered_at") or ""),
        )
    return routes


def effective_routes(home: Path | None = None,
                     data: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Return the canonical project ownership records.

    ``registrations.json`` is authoritative.  A ``session-pins.json`` entry for
    a project with no canonical record is a legacy pin, read during migration
    until the next register/pin writes the unified record.
    """
    root = Path(home) if home is not None else state.home()
    routes = _canonical_routes(root)
    if data is None:
        try:
            loaded = read_json(root / PLUGIN_STATE_FILE, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            data = {}
    try:
        raw_pins = read_json(root / SESSION_PINS_FILE, {}) or {}
    except (OSError, ValueError):
        raw_pins = {}
    if not isinstance(raw_pins, dict):
        return routes
    for project, raw in raw_pins.items():
        if project in routes or not isinstance(project, str):
            continue
        pin = decode_pin(raw)
        if pin is None:
            continue
        record = _route(project, pin["session"], recorded_workspace(project, data),
                        source="pin-legacy", force=pin["force"])
        record["legacy"] = True
        routes[project] = record
    return routes


def consistency_issues(home: Path | None = None,
                       data: dict[str, Any] | None = None) -> list[str]:
    """Name every disagreement between canonical ownership and its mirrors."""
    root = Path(home) if home is not None else state.home()
    if data is None:
        try:
            loaded = read_json(root / PLUGIN_STATE_FILE, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            data = {}
    try:
        raw_pins = read_json(root / SESSION_PINS_FILE, {}) or {}
    except (OSError, ValueError):
        raw_pins = {}
    if not isinstance(raw_pins, dict):
        raw_pins = {}
    issues: list[str] = []
    canonical = _canonical_routes(root)
    routes = effective_routes(root, data)
    for project, route in routes.items():
        if route.get("legacy"):
            continue
        session = str(route.get("session") or "")
        force = route.get("force") is True
        pin = decode_pin(raw_pins.get(project))
        if pin is None or pin["session"] != session or pin["force"] != force:
            observed = pin["session"] if pin else "(missing or invalid)"
            if pin and pin["force"] != force:
                observed += " (forced)" if pin["force"] else " (not forced)"
            issues.append(
                f"route {project}: session-pins.json disagrees with canonical "
                f"{session} (pin is {observed})")
        workspace = str(route.get("workspace") or "")
        # Forced pins stay on the legacy pin path in a live pre-upgrade plugin.
        # Its readable workspace copy is deliberately empty until the plugin is
        # restarted with direct canonical-record support.
        if force or not workspace:
            continue
        copy_path = Path(workspace) / REGISTRATION_FILE
        try:
            copy = read_json(copy_path, {}) or {}
        except (OSError, ValueError):
            copy = {}
        mismatches = []
        if not isinstance(copy, dict):
            copy = {}
        for key, expected in (("project", project), ("session", session),
                              ("workspace", workspace)):
            if copy.get(key) != expected:
                mismatches.append(key)
        if mismatches:
            issues.append(
                f"route {project}: .wakey/session.json disagrees with canonical "
                f"{session} (differs: {', '.join(mismatches)})")
    workspaces = data.get("workspaces") if isinstance(data, dict) else None
    if isinstance(workspaces, dict):
        for project, workspace in sorted(workspaces.items()):
            if project in canonical or project in routes \
                    or not isinstance(workspace, str) or not workspace.strip():
                continue
            try:
                copy = read_json(Path(workspace) / REGISTRATION_FILE, {}) or {}
            except (OSError, ValueError):
                copy = {}
            if isinstance(copy, dict) and isinstance(copy.get("session"), str) \
                    and copy["session"].strip():
                issues.append(
                    f"route {project}: .wakey/session.json names {copy['session']} "
                    "but registrations.json has no canonical record")
    return issues


def _workspace_from_target(target: Any) -> str:
    if not isinstance(target, str):
        return ""
    value = target.strip()
    if value.startswith(WORKSPACE_TARGET_PREFIX):
        value = value[len(WORKSPACE_TARGET_PREFIX):].strip()
    return value


def recorded_workspace(project: str, data: dict[str, Any]) -> str:
    """Workspace learned from this project's events/held rows (plugin state)."""
    workspaces = data.get("workspaces") if isinstance(data, dict) else None
    if isinstance(workspaces, dict):
        raw = workspaces.get(project)
        if isinstance(raw, str) and raw.strip():
            return _workspace_from_target(raw)
    for key in ("held", "workspacePending"):
        bucket = data.get(key) if isinstance(data, dict) else None
        rows: list[Any] = []
        if key == "held" and isinstance(bucket, dict):
            rows = bucket.get(project) if isinstance(bucket.get(project), list) else []
        elif key == "workspacePending" and isinstance(bucket, list):
            rows = [row for row in bucket if isinstance(row, dict)
                    and row.get("project") == project]
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw = _workspace_from_target(row.get("target"))
            if raw:
                return raw
    return ""


def _fresh_host_records(home: Path, now_ms: float) -> list[dict[str, Any]] | None:
    """Read live DSH host heartbeats; ``None`` means this is legacy single-host state."""
    directory = Path(home) / HOSTS_DIRNAME
    if not directory.is_dir():
        return None
    records: list[dict[str, Any]] = []
    try:
        paths = list(directory.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        if path.name.startswith("."):
            continue
        try:
            record = read_json(path, {}) or {}
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("active") is False:
            continue
        host_id = record.get("hostId")
        heartbeat = record.get("heartbeatAt")
        if not isinstance(host_id, str) or not host_id:
            continue
        if isinstance(heartbeat, bool) or not isinstance(heartbeat, (int, float)):
            continue
        age_ms = float(now_ms) - float(heartbeat)
        if heartbeat <= 0 or age_ms > LIVE_SNAPSHOT_MAX_AGE_S * 1000.0 \
                or age_ms < -LIVE_SNAPSHOT_MAX_AGE_S * 1000.0:
            continue
        if not pid_alive(record.get("pid")):
            continue
        live = record.get("liveSessions")
        if not isinstance(live, list):
            continue
        records.append(record)
    records.sort(key=lambda row: (float(row.get("heartbeatAt", 0)), str(row.get("hostId", ""))))
    return records


def merge_runtime_snapshot(home: Path, data: dict[str, Any], *,
                           now_ms: float | None = None) -> tuple[dict[str, Any], str]:
    """Overlay fresh per-host live sessions on the shared compatibility state.

    A pre-multi-host plugin has no ``hosts/`` directory, so the old single
    snapshot fields remain readable during upgrade. Once any host directory
    exists, stale/dead records never fall back to an aggregated file alone.
    """
    root = Path(home)
    now = time.time() * 1000.0 if now_ms is None else float(now_ms)
    records = _fresh_host_records(root, now)
    if records is None:
        return data, ""
    if not records:
        return {**data, "liveSessions": [], "liveSessionsAt": 0}, \
            "no fresh Wakey plugin host record (live process and recent heartbeat)"
    merged: dict[str, dict[str, Any]] = {}
    for record in records:
        for row in record.get("liveSessions", []):
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            sid = row["id"].strip()
            if not sid:
                continue
            cwd = row.get("cwd") if isinstance(row.get("cwd"), str) else ""
            merged[sid] = {"id": sid, **({"cwd": cwd} if cwd else {})}
    stamp = max(float(row.get("heartbeatAt", 0)) for row in records)
    return {**data, "liveSessions": list(merged.values()), "liveSessionsAt": stamp}, ""


def check_pin(project: str, session: str, *, force: bool = False,
              data: dict[str, Any] | None = None, now: float | None = None,
              home: Path | None = None, workspace: str | None = None) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for saving a pin; ``reason`` is always printable."""
    if data is None:
        path = (Path(home) if home is not None else state.home()) / PLUGIN_STATE_FILE
        try:
            loaded = read_json(path, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as err:
            data = {}
            snapshot_error = f"cannot read plugin state {path}: {err}"
        else:
            snapshot_error = ""
    else:
        snapshot_error = ""
    now_ms = (time.time() if now is None else now) * 1000.0
    root = Path(home) if home is not None else state.home()
    runtime, hosts_error = merge_runtime_snapshot(root, data, now_ms=now_ms)
    raw_live = runtime.get("liveSessions")
    live = [item for item in raw_live if isinstance(item, dict)] if isinstance(raw_live, list) else []
    entry = next((item for item in live if item.get("id") == session), None)
    known = runtime.get("knownSessions") if isinstance(runtime.get("knownSessions"), dict) else {}
    entry_cwd = entry.get("cwd") if entry and isinstance(entry.get("cwd"), str) else ""
    cwd = entry_cwd or (known.get(session) if isinstance(known.get(session), str) else "")
    if workspace is None:
        workspace = recorded_workspace(project, data)
    else:
        workspace = _workspace_from_target(workspace)
    norm_protected = normalize_workspace(protected_workspace(home))
    own_workspace = bool(cwd) and normalize_workspace(cwd) == norm_protected
    if own_workspace and normalize_workspace(workspace) != norm_protected:
        return (False, f"session {session} belongs to the WakeyWakey workspace {cwd}; "
                       f"it can never be pinned for another project ({project})")
    if not snapshot_error and hosts_error:
        snapshot_error = hosts_error
    if not snapshot_error:
        stamp = runtime.get("liveSessionsAt")
        legacy = not (root / HOSTS_DIRNAME).is_dir()
        if not isinstance(stamp, (int, float)):
            snapshot_error = "the plugin has not recorded a live-session snapshot"
        elif now_ms - float(stamp) > LIVE_SNAPSHOT_MAX_AGE_S * 1000.0:
            snapshot_error = (f"the last live-session snapshot is "
                              f"{(now_ms - float(stamp)) / 1000.0:.1f}s old")
        elif not isinstance(raw_live, list):
            snapshot_error = "the plugin state has no liveSessions list"
        elif legacy and not pid_alive(data.get("pluginPid")):
            snapshot_error = f"Wakey plugin process {data.get('pluginPid')!r} is not running"
    if not force and snapshot_error:
        return False, f"cannot prove session {session} is live: {snapshot_error}"
    if not force:
        if entry is None:
            return False, (f"session {session} is not live in the Wakey plugin's "
                           f"live-session snapshot")
        if not cwd:
            return False, f"session {session} is live but its cwd is unknown"
        if not workspace:
            return False, (f"project {project} has no recorded workspace; "
                           f"send a workspace event through the plugin first")
        if normalize_workspace(cwd) != normalize_workspace(workspace):
            return False, (f"session {session} cwd {cwd} does not match project "
                           f"{project} workspace {workspace}")
        return True, f"session {session} is live at project workspace {workspace}"
    return True, (f"--force: skipped liveness/workspace checks for {session}"
                  + (f" (recorded cwd {cwd})" if cwd else ""))


def _registration_paths(home: Path, workspace: str) -> tuple[Path, Path]:
    root = Path(home)
    return root / REGISTRATIONS_FILE, Path(workspace) / REGISTRATION_FILE


def previous_session(project: str, *, home: Path | None = None) -> str:
    """The current project owner before a self-registration replaces it."""
    root = Path(home) if home is not None else state.home()
    try:
        raw_state = read_json(root / PLUGIN_STATE_FILE, {}) or {}
        data = raw_state if isinstance(raw_state, dict) else {}
        route = effective_routes(root, data).get(project)
        if route and route.get("session"):
            return str(route["session"])
        routes = raw_state.get("routes") if isinstance(raw_state, dict) else None
        sticky = routes.get(project) if isinstance(routes, dict) else None
        if isinstance(sticky, dict) and isinstance(sticky.get("session"), str):
            return sticky["session"].strip()
    except (OSError, ValueError):
        pass
    return ""


@contextmanager
def _state_home(home: Path | None):
    if home is None:
        yield
        return
    old = os.environ.get(state.ENV_HOME)
    os.environ[state.ENV_HOME] = str(home)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(state.ENV_HOME, None)
        else:
            os.environ[state.ENV_HOME] = old


def _set_route(project: str, session: str, workspace: str, *, source: str,
               force: bool = False, now: float | None = None,
               home: Path | None = None) -> dict[str, Any]:
    """Write the one ownership record and both compatibility mirrors.

    A normal route also writes the workspace's readable ``session.json`` copy.
    A forced pin leaves that copy empty: the pre-upgrade running plugin would
    otherwise treat it as a strict registration and ignore ``force``.  The
    upgraded plugin reads ``registrations.json`` directly.
    """
    root = Path(home) if home is not None else state.home()
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    index_path = root / REGISTRATIONS_FILE
    pins_path = root / SESSION_PINS_FILE
    session_path = Path(workspace) / REGISTRATION_FILE if workspace else None
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).isoformat()
    with FileLock(root / (REGISTRATIONS_FILE + ".lock")):
        replaced = previous_session(project, home=root)
        try:
            index = read_json(index_path, {}) or {}
        except (OSError, ValueError):
            index = {}
        if not isinstance(index, dict):
            index = {}
        try:
            pins = read_json(pins_path, {}) or {}
        except (OSError, ValueError):
            pins = {}
        if not isinstance(pins, dict):
            pins = {}
        record = _route(project, session, workspace, source=source, force=force,
                        registered_at=stamp)
        public = {key: value for key, value in record.items() if key != "project"}
        if force:
            if session_path is not None and session_path.parent.is_dir():
                write_json(session_path, {})
        else:
            if session_path is None:
                raise RegistrationError(f"project {project} has no recorded workspace")
            write_json(session_path, record)
        index[project] = public
        write_json(index_path, index)
        pins[project] = encode_pin(session, force)
        write_json(pins_path, pins)
    return {
        "project": project,
        "session": session,
        "workspace": workspace,
        "registered_at": stamp,
        "source": source,
        "force": bool(force),
        "file": str(session_path) if session_path is not None else "",
        "index": str(index_path),
        "pin_file": str(pins_path),
        "replaced": replaced,
    }


def pin(project: str, session: str, *, force: bool = False,
        data: dict[str, Any] | None = None, now: float | None = None,
        home: Path | None = None) -> dict[str, Any]:
    """Validate and save a manual project owner through the unified writer."""
    root = Path(home) if home is not None else state.home()
    project = str(project or "").strip()
    session = str(session or "").strip()
    if not project or not session:
        raise RegistrationError("pin needs PROJECT and SESSION")
    if data is None:
        try:
            loaded = read_json(root / PLUGIN_STATE_FILE, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as err:
            raise RegistrationError(f"cannot read plugin live snapshot: {err}") from err
    ok, reason = check_pin(project, session, force=force, data=data, now=now, home=root)
    if not ok:
        raise RegistrationError(reason)
    workspace = recorded_workspace(project, data)
    if not force and not workspace:
        raise RegistrationError(f"project {project} has no recorded workspace")
    try:
        info = _set_route(project, session, workspace, source="pin", force=force,
                          now=now, home=root)
    except OSError as err:
        raise RegistrationError(f"cannot write project route: {err}") from err
    info["reason"] = reason
    return info


def remove_route(project: str, *, home: Path | None = None,
                 data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Remove the canonical owner, the pin mirror and the readable copy."""
    root = Path(home) if home is not None else state.home()
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    if data is None:
        try:
            loaded = read_json(root / PLUGIN_STATE_FILE, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            data = {}
    index_path = root / REGISTRATIONS_FILE
    pins_path = root / SESSION_PINS_FILE
    with FileLock(root / (REGISTRATIONS_FILE + ".lock")):
        try:
            index = read_json(index_path, {}) or {}
        except (OSError, ValueError):
            index = {}
        if not isinstance(index, dict):
            index = {}
        try:
            pins = read_json(pins_path, {}) or {}
        except (OSError, ValueError):
            pins = {}
        if not isinstance(pins, dict):
            pins = {}
        old = index.pop(project, None)
        old_pin = pins.pop(project, None)
        workspace = old.get("workspace") if isinstance(old, dict) else ""
        if not isinstance(workspace, str) or not workspace:
            workspace = recorded_workspace(project, data)
        if workspace:
            copy_path = Path(workspace) / REGISTRATION_FILE
            try:
                copy = read_json(copy_path, {}) or {}
            except (OSError, ValueError):
                copy = {}
            if isinstance(copy, dict) and copy.get("project") == project \
                    and copy_path.parent.is_dir():
                write_json(copy_path, {})
        write_json(index_path, index)
        write_json(pins_path, pins)
    return {"removed": old is not None or old_pin is not None, "workspace": workspace}


def register(project: str, session: str | None = None, *,
             data: dict[str, Any] | None = None, now: float | None = None,
             home: Path | None = None, cwd: Path | str | None = None) -> dict[str, Any]:
    """Register a live session and audit success, refusal and supersession."""
    root = Path(home) if home is not None else state.home()
    name = str(project or "").strip()
    who = str(session if session is not None else os.environ.get(state.ENV_SESSION, "")).strip()
    target = f"project={name} session={who}"
    try:
        info = _register_impl(project, session, data=data, now=now, home=home, cwd=cwd)
    except RegistrationError as err:
        _audit_lifecycle(root, "register-refused", target, who, str(err))
        raise
    replaced = info.get("replaced")
    if replaced and replaced != who:
        _audit_lifecycle(root, "session-superseded",
                         f"project={name} old={replaced} new={who}", who)
    _audit_lifecycle(root, "register", target, who,
                     f"workspace={info.get('workspace') or ''}")
    return info


def _register_impl(project: str, session: str | None = None, *,
             data: dict[str, Any] | None = None, now: float | None = None,
             home: Path | None = None, cwd: Path | str | None = None) -> dict[str, Any]:
    """Register this live session for *project* in its own workspace.

    The workspace comes from ``wakey.project.json`` in the current folder (or
    its parents).  Liveness and the session's cwd are still checked against
    the plugin's fresh snapshot.  A replacement writes an explicit notice for
    the previous session, but project wakes are routed by the new registration.
    """
    root = Path(home) if home is not None else state.home()
    project = str(project or "").strip()
    session = str(session if session is not None else os.environ.get(state.ENV_SESSION, "")).strip()
    if not project:
        raise RegistrationError("project is required")
    if not session:
        raise RegistrationError(f"session is required (set {state.ENV_SESSION} or pass --session)")
    if data is None:
        try:
            loaded = read_json(root / PLUGIN_STATE_FILE, {}) or {}
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as err:
            raise RegistrationError(f"cannot read plugin live snapshot: {err}") from err
    from wakey import project as project_mod

    path = project_mod.find(cwd)
    if path is None:
        raise RegistrationError(
            f"project {project} has no {project_mod.FILE_NAME} in the current folder or its parents")
    try:
        config = project_mod.load(path)
    except (project_mod.ProjectError, OSError) as err:
        raise RegistrationError(str(err)) from err
    if config.get("project") != project:
        raise RegistrationError(
            f"{path} declares project {config.get('project')!r}, not {project!r}")
    workspace = _workspace_from_target(config.get("target"))
    if not workspace:
        raise RegistrationError(f"project {config['project']} has no workspace in target")
    ok, reason = check_pin(project, session, data=data, now=now, home=root,
                           workspace=workspace)
    if not ok:
        raise RegistrationError(reason)
    if not workspace or not Path(workspace).is_dir():
        raise RegistrationError(f"project {project} workspace {workspace!r} is not a directory")
    try:
        info = _set_route(project, session, workspace, source="register",
                          now=now, home=root)
    except OSError as err:
        raise RegistrationError(f"cannot write registration: {err}") from err
    replaced = info["replaced"]
    notice = None
    if replaced and replaced != session:
        digest = (f"[wakey] session_replaced: project {project} is now registered to {session}; "
                  f"session {replaced} is retired. Do not handle project wakes from this session.")
        with _state_home(root if home is not None else None):
            notice = events.append_stream(
                "session", "monitor", rule="session_replaced", label="session_replaced",
                session=replaced, project=project, target=f"session:{replaced}", digest=digest,
                replaced_by=session,
            )
    return {**info, "replaced": replaced,
            "notice_seq": notice.get("seq") if notice else None}
