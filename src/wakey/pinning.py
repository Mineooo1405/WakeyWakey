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
from pathlib import Path
from typing import Any

from . import state
from .util import pid_alive, read_json

PLUGIN_STATE_FILE = "wakey-plugin-state.json"
LIVE_SNAPSHOT_MAX_AGE_S = 15.0
WORKSPACE_TARGET_PREFIX = "workspace:"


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
