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
from .util import pid_alive, read_json, write_json

PLUGIN_STATE_FILE = "wakey-plugin-state.json"
LIVE_SNAPSHOT_MAX_AGE_S = 15.0
WORKSPACE_TARGET_PREFIX = "workspace:"
REGISTRATIONS_FILE = "registrations.json"
REGISTRATION_FILE = ".wakey/session.json"


class RegistrationError(RuntimeError):
    """A registration was refused; nothing was written."""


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


def check_pin(project: str, session: str, *, force: bool = False,
              data: dict[str, Any] | None = None, now: float | None = None,
              home: Path | None = None) -> tuple[bool, str]:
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
    raw_live = data.get("liveSessions")
    live = [item for item in raw_live if isinstance(item, dict)] if isinstance(raw_live, list) else []
    entry = next((item for item in live if item.get("id") == session), None)
    known = data.get("knownSessions") if isinstance(data.get("knownSessions"), dict) else {}
    entry_cwd = entry.get("cwd") if entry and isinstance(entry.get("cwd"), str) else ""
    cwd = entry_cwd or (known.get(session) if isinstance(known.get(session), str) else "")
    workspace = recorded_workspace(project, data)
    norm_protected = normalize_workspace(protected_workspace(home))
    own_workspace = bool(cwd) and normalize_workspace(cwd) == norm_protected
    if own_workspace and normalize_workspace(workspace) != norm_protected:
        return (False, f"session {session} belongs to the WakeyWakey workspace {cwd}; "
                       f"it can never be pinned for another project ({project})")
    if not snapshot_error:
        stamp = data.get("liveSessionsAt")
        if not isinstance(stamp, (int, float)):
            snapshot_error = "the plugin has not recorded a live-session snapshot"
        elif now_ms - float(stamp) > LIVE_SNAPSHOT_MAX_AGE_S * 1000.0:
            snapshot_error = (f"the last live-session snapshot is "
                              f"{(now_ms - float(stamp)) / 1000.0:.1f}s old")
        elif not isinstance(raw_live, list):
            snapshot_error = "the plugin state has no liveSessions list"
        elif not pid_alive(data.get("pluginPid")):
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
        raw_pins = read_json(root / "session-pins.json", {}) or {}
        pin = decode_pin(raw_pins.get(project)) if isinstance(raw_pins, dict) else None
    except (OSError, ValueError):
        pin = None
    try:
        raw_index = read_json(root / REGISTRATIONS_FILE, {}) or {}
        entry = raw_index.get(project) if isinstance(raw_index, dict) else None
        workspace = entry.get("workspace") if isinstance(entry, dict) else None
        if not isinstance(workspace, str) or not workspace.strip():
            try:
                raw_state = read_json(root / PLUGIN_STATE_FILE, {}) or {}
                known = raw_state.get("workspaces") if isinstance(raw_state, dict) else None
                workspace = known.get(project) if isinstance(known, dict) else None
            except (OSError, ValueError):
                workspace = None
        if isinstance(workspace, str) and workspace.strip():
            raw = read_json(Path(workspace) / REGISTRATION_FILE, {}) or {}
            if (isinstance(raw, dict) and raw.get("project") == project
                    and isinstance(raw.get("session"), str) and raw["session"].strip()):
                return raw["session"].strip()
    except (OSError, ValueError):
        pass
    if pin and pin.get("session"):
        return str(pin["session"])
    try:
        raw_state = read_json(root / PLUGIN_STATE_FILE, {}) or {}
        routes = raw_state.get("routes") if isinstance(raw_state, dict) else None
        route = routes.get(project) if isinstance(routes, dict) else None
        if isinstance(route, dict) and isinstance(route.get("session"), str):
            return route["session"].strip()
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


def register(project: str, session: str | None = None, *,
             data: dict[str, Any] | None = None, now: float | None = None,
             home: Path | None = None) -> dict[str, Any]:
    """Register this live session for *project* in its own workspace.

    The workspace and session come from the plugin's fresh live snapshot; the
    caller's current directory is not trusted.  A replacement writes an
    explicit notice for the previous session, but project wakes are routed by
    the new registration alone.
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
    ok, reason = check_pin(project, session, data=data, now=now, home=root)
    if not ok:
        raise RegistrationError(reason)
    workspace = recorded_workspace(project, data)
    if not workspace or not Path(workspace).is_dir():
        raise RegistrationError(f"project {project} workspace {workspace!r} is not a directory")
    try:
        index_path, session_path = _registration_paths(root, workspace)
        try:
            index = read_json(index_path, {}) or {}
        except (OSError, ValueError):
            index = {}
        if not isinstance(index, dict):
            index = {}
        replaced = previous_session(project, home=root)
        stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                       timezone.utc).isoformat()
        write_json(session_path, {"project": project, "session": session,
                                  "workspace": workspace, "registered_at": stamp})
        index[project] = {"session": session, "workspace": workspace, "registered_at": stamp}
        write_json(index_path, index)
    except OSError as err:
        raise RegistrationError(f"cannot write registration: {err}") from err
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
    return {"project": project, "session": session, "workspace": workspace,
            "file": str(session_path), "index": str(index_path), "replaced": replaced,
            "notice_seq": notice.get("seq") if notice else None}
