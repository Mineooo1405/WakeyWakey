"""Local dsh profile installer: MCP row, plugin bundle, backups, doctor.

The installer edits two files in a dsh profile directory:

* ``package.json`` -- adds ``@mineooo/dsh-plugin-wakey`` as a ``link:``
  dependency and to ``dsh.profile.bundles`` so the Host loads its patch.
* ``cordis.patch.yml`` -- adds the ``mcp-manager`` row that registers the
  ``wakey`` stdio MCP server.

Every changed file is backed up first (never next to the original on ``C:``;
the default backup root is ``D:\\WakeyWakey\\.backups``).  ``--dry-run`` prints
the exact unified diff without writing anything.

The YAML file is patched line-wise on purpose: profiles contain arbitrary rows
written by the Host, and a full parse/re-serialise would rewrite formatting and
drop comments.  Only the ``mcp-manager`` row is touched; other servers in its
``servers`` map are preserved verbatim.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from wakey import __version__

PLUGIN_PACKAGE = "@mineooo/dsh-plugin-wakey"
MCP_ROW_ID = "mcp-manager"
SERVER_NAME = "wakey"
MAX_WAIT = "590"
TOOL_TIMEOUT_MS = 600000
ENV_BACKUP_ROOT = "WAKEY_BACKUP_ROOT"
ENV_PROFILE = "DSH_PROFILE_DIR"
MANIFEST_NAME = "manifest.json"
LOG_STARTED_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z\s+wakey-dsh: started\b")
LOG_FATAL_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z\s+wakey-dsh: FATAL\b")

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugin"


def default_profile() -> Path:
    """The desktop profile path; ``DSH_PROFILE_DIR`` overrides it."""
    raw = os.environ.get(ENV_PROFILE)
    if raw:
        return Path(raw)
    return Path.home() / ".dsh" / "profiles" / "desktop"


def backup_root() -> Path:
    raw = os.environ.get(ENV_BACKUP_ROOT)
    if raw:
        return Path(raw)
    return REPO_ROOT / ".backups"


def wakey_server_lines(indent: int) -> list[str]:
    """The ``wakey:`` entry of the mcp-manager ``servers`` map at *indent*."""
    pad = " " * indent
    field = " " * (indent + 2)
    inside = " " * (indent + 4)
    command = Path(sys.executable).resolve().as_posix()
    return [
        f"{pad}{SERVER_NAME}:",
        f"{field}transport: stdio",
        f'{field}command: "{command}"',
        f'{field}args: ["-m", "wakey", "mcp"]',
        f"{field}env:",
        f'{inside}WAKEY_HOME: "{REPO_ROOT.as_posix()}/.wakey"',
        f'{inside}WAKEY_MAX_WAIT: "{MAX_WAIT}"',
        f"{field}toolCallTimeoutMs: {TOOL_TIMEOUT_MS}",
    ]


# --------------------------------------------------------------------------- yaml


_ROW_RE = re.compile(r"^-\s+id:\s*([A-Za-z0-9_.-]+)\s*$")
_SERVERS_RE = re.compile(r"^(\s*)servers:\s*$")
_KEY_RE = re.compile(r"^(\s+)([A-Za-z0-9_.-]+):(?:\s.*)?$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _rows(lines: list[str]) -> list[tuple[str, int, int]]:
    """``(row id, start line, end line)`` for every top-level patch row."""
    starts: list[tuple[str, int]] = []
    for index, line in enumerate(lines):
        match = _ROW_RE.match(line)
        if match:
            starts.append((match.group(1), index))
    rows: list[tuple[str, int, int]] = []
    for position, (row_id, start) in enumerate(starts):
        end = starts[position + 1][1] if position + 1 < len(starts) else len(lines)
        rows.append((row_id, start, end))
    return rows


def row_block(text: str, row_id: str) -> str | None:
    """The raw text of the top-level row *row_id*, or ``None``."""
    lines = text.splitlines(keepends=True)
    for existing, start, end in _rows(lines):
        if existing == row_id:
            return "".join(lines[start:end])
    return None


def has_wakey_server(text: str) -> bool:
    block = row_block(text, MCP_ROW_ID)
    return bool(block and re.search(r"^\s+" + SERVER_NAME + r":\s*$", block, re.M))


def _server_entries(block: list[str]) -> tuple[int, int, list[list[Any]], int] | None:
    """Locate the ``servers:`` map: (line index, indent, entries[name, lines])."""
    for index, line in enumerate(block):
        match = _SERVERS_RE.match(line)
        if not match:
            continue
        servers_indent = len(match.group(1))
        entries: list[list[Any]] = []
        stop = len(block)
        for cursor in range(index + 1, len(block)):
            current = block[cursor]
            if current.strip() and _indent(current) <= servers_indent:
                stop = cursor
                break
            match_key = _KEY_RE.match(current)
            if match_key and len(match_key.group(1)) == servers_indent + 2:
                entries.append([match_key.group(2), [current]])
            elif entries and current.strip():
                entries[-1][1].append(current)
        return index, servers_indent, entries, stop
    return None


def _rewrite_row(block: list[str], *, remove: bool) -> list[str]:
    """Add (or drop) the wakey server inside the mcp-manager row."""
    found = _server_entries(block)
    if found is None:
        if remove:
            return block
        out = list(block)
        config_index = next((i for i, line in enumerate(out)
                             if re.match(r"^\s*config:\s*$", line)), None)
        if config_index is None:
            out.extend(["  config:"])
            out.append("    servers:")
            out.extend(wakey_server_lines(6))
        else:
            out.insert(config_index + 1, "    servers:")
            out[config_index + 2:config_index + 2] = wakey_server_lines(6)
        return out

    index, servers_indent, entries, stop = found
    kept = [entry for entry in entries if entry[0] != SERVER_NAME]
    if not remove:
        kept.append([SERVER_NAME, wakey_server_lines(servers_indent + 2)])
    if not kept and remove:
        # Nothing left: drop the whole row so the base layer keeps its own map.
        return []
    out = list(block[:index + 1])
    for _name, entry_lines in kept:
        out.extend(entry_lines)
    out.extend(block[stop:])
    return out


def patch_text(text: str, *, remove: bool = False) -> str:
    """Return *text* with the wakey MCP server installed or removed."""
    lines = text.splitlines(keepends=True)
    rows = _rows(lines)
    target = next((row for row in rows if row[0] == MCP_ROW_ID), None)
    if target is None:
        if remove:
            return text
        block = [f"- id: {MCP_ROW_ID}\n", "  config:\n", "    servers:\n"]
        block.extend(line + "\n" for line in wakey_server_lines(6))
        return text + ("\n" if text and not text.endswith("\n") else "") + "".join(block)
    _row_id, start, end = target
    rebuilt = _rewrite_row(lines[start:end], remove=remove)
    if not rebuilt:
        return "".join(lines[:start] + lines[end:])
    return "".join(lines[:start] + [line if line.endswith("\n") else line + "\n"
                                    for line in rebuilt] + lines[end:])


def package_plan(package: dict[str, Any], *, remove: bool) -> tuple[dict[str, Any], bool]:
    """Add/remove the dependency and bundle entry; returns (package, changed)."""
    updated = json.loads(json.dumps(package))
    deps = updated.setdefault("dependencies", {}) if not remove else updated.get("dependencies", {})
    dsh = updated.setdefault("dsh", {}) if not remove else updated.get("dsh", {})
    profile = dsh.get("profile", {}) if isinstance(dsh, dict) else {}
    bundles = profile.get("bundles", []) if isinstance(profile, dict) else []

    before = json.dumps(updated, sort_keys=True)
    if remove:
        deps.pop(PLUGIN_PACKAGE, None) if isinstance(deps, dict) else None
        bundles = [item for item in bundles if item != PLUGIN_PACKAGE]
    else:
        deps[PLUGIN_PACKAGE] = "link:" + PLUGIN_DIR.as_posix()
        if PLUGIN_PACKAGE not in bundles:
            bundles.append(PLUGIN_PACKAGE)
    if isinstance(dsh, dict) and isinstance(profile, dict) and "bundles" in profile:
        profile["bundles"] = bundles
    elif not remove:
        dsh.setdefault("profile", {})["bundles"] = bundles
    return updated, json.dumps(updated, sort_keys=True) != before


# ------------------------------------------------------------------------ backup


def timestamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def backup_files(profile: Path, files: list[Path]) -> Path:
    """Copy *files* into a fresh backup directory; returns the directory."""
    root = backup_root()
    target = root / timestamp()
    suffix = 1
    while target.exists():
        suffix += 1
        target = root / (timestamp() + f"-{suffix}")
    target.mkdir(parents=True, exist_ok=False)
    for file in files:
        if file.is_file():
            shutil.copy2(file, target / file.name)
    return target


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _parse_utc(text: str) -> float:
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if "." in text else "%Y-%m-%dT%H:%M:%S"
    return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()


def write_manifest(directory: Path, *, action: str, profile: Path, files: list[Path],
                   when: float | None = None) -> Path:
    """Record what an install/uninstall did, including its wall-clock time."""
    moment = time.time() if when is None else when
    data = {
        "action": action,
        "wakey_version": __version__,
        "installed_at": moment,
        "installed_at_iso": _iso(moment),
        "profile": str(profile),
        "files": [file.name for file in files],
    }
    path = directory / MANIFEST_NAME
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def latest_manifest() -> tuple[Path, dict[str, Any]] | None:
    """Newest backup manifest by directory name, or None if nothing ran yet."""
    root = backup_root()
    if not root.is_dir():
        return None
    for directory in sorted((path for path in root.iterdir() if path.is_dir()), reverse=True):
        manifest = directory / MANIFEST_NAME
        if not manifest.is_file():
            continue
        try:
            data = _load_json(manifest)
        except (OSError, ValueError):
            continue
        return manifest, data
    return None


def log_events(log: Path) -> list[tuple[float, str]]:
    """(utc epoch, kind) for every timestamped wakey-dsh started/FATAL line."""
    events: list[tuple[float, str]] = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_STARTED_RE.match(line)
        if match:
            events.append((_parse_utc(match.group("ts")), "started"))
            continue
        match = LOG_FATAL_RE.match(line)
        if match:
            events.append((_parse_utc(match.group("ts")), "fatal"))
    return events


# ----------------------------------------------------------------------- writing


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".wakey-tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _diff(name: str, before: str | None, after: str) -> str:
    import difflib

    old = (before or "").splitlines(keepends=True)
    new = after.splitlines(keepends=True)
    return "".join(difflib.unified_diff(old, new, fromfile=f"a/{name}", tofile=f"b/{name}"))


def _load_json(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a JSON object")
    return data


# ---------------------------------------------------------------------- commands


def _emit(message: str = "") -> None:
    print(message)


def install(profile: Path, *, dry_run: bool = False) -> int:
    """Add the MCP row and plugin bundle to *profile*."""
    profile = Path(profile)
    package_path = profile / "package.json"
    patch_path = profile / "cordis.patch.yml"
    if not package_path.is_file():
        print(f"error: {package_path} not found", file=sys.stderr)
        return 2
    package = _load_json(package_path)
    patch = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""

    new_package, package_changed = package_plan(package, remove=False)
    new_patch = patch_text(patch, remove=False)
    patch_changed = new_patch != patch

    _emit(f"profile: {profile}")
    _emit(f"backup:  {backup_root() / timestamp()}{' (dry run: not created)' if dry_run else ''}")
    if package_changed:
        _emit(_diff("package.json", package_path.read_text(encoding="utf-8") if package_path.is_file() else "",
                    json.dumps(new_package, indent=2, ensure_ascii=False) + "\n").rstrip())
    if patch_changed:
        _emit(_diff("cordis.patch.yml", patch, new_patch).rstrip())
    if not package_changed and not patch_changed:
        _emit("already installed: no changes")
        return 0
    if dry_run:
        _emit("dry run: nothing written")
        return 0

    created = backup_files(profile, [package_path, patch_path])
    write_manifest(created, action="install", profile=profile,
                   files=[package_path, patch_path])
    _emit(f"backup written: {created}")
    if package_changed:
        _write_text(package_path, json.dumps(new_package, indent=2, ensure_ascii=False) + "\n")
        _emit(f"wrote {package_path}")
    if patch_changed:
        _write_text(patch_path, new_patch)
        _emit(f"wrote {patch_path}")
    _emit("next: restart the Host (or run the plugin manager install) so the bundle is linked")
    return 0


def uninstall(profile: Path, *, dry_run: bool = False) -> int:
    """Remove the MCP row and plugin bundle from *profile*."""
    profile = Path(profile)
    package_path = profile / "package.json"
    patch_path = profile / "cordis.patch.yml"
    if not package_path.is_file():
        print(f"error: {package_path} not found", file=sys.stderr)
        return 2
    package = _load_json(package_path)
    patch = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""
    new_package, package_changed = package_plan(package, remove=True)
    new_patch = patch_text(patch, remove=True)
    patch_changed = new_patch != patch

    _emit(f"profile: {profile}")
    if package_changed:
        _emit(_diff("package.json", package_path.read_text(encoding="utf-8"),
                    json.dumps(new_package, indent=2, ensure_ascii=False) + "\n").rstrip())
    if patch_changed:
        _emit(_diff("cordis.patch.yml", patch, new_patch).rstrip())
    if not package_changed and not patch_changed:
        _emit("not installed: no changes")
        return 0
    if dry_run:
        _emit(f"backup would be: {backup_root() / timestamp()}")
        _emit("dry run: nothing written")
        return 0
    created = backup_files(profile, [package_path, patch_path])
    write_manifest(created, action="uninstall", profile=profile,
                   files=[package_path, patch_path])
    _emit(f"backup written: {created}")
    _write_text(package_path, json.dumps(new_package, indent=2, ensure_ascii=False) + "\n")
    if patch_changed:
        _write_text(patch_path, new_patch)
    _emit("wrote profile files")
    return 0


def plan_approvals(path: Path) -> list[dict[str, str]]:
    """Parse ``action=plan-approve`` lines from a wakey audit log."""
    rows: list[dict[str, str]] = []
    if not path.is_file():
        return rows
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines:
        if "action=plan-approve" not in line:
            continue
        fields: dict[str, str] = {}
        for token in line.split():
            key, sep, value = token.partition("=")
            if sep and key in ("session", "target", "sha256"):
                fields[key] = value
        rows.append(fields)
    return rows


def doctor(profile: Path, *, defer_summary: bool = False,
           stats: dict[str, int] | None = None) -> int:
    """Check environment, profile rows, plugin load line and paths.

    ``cmd_doctor`` also probes remotes. It defers the final counts until those
    probes have run, so the one summary line includes every warning/failure.
    """
    profile = Path(profile)
    failures = 0
    warnings = 0

    def report(level: str, name: str, detail: str) -> None:
        nonlocal failures, warnings
        if level == "FAIL":
            failures += 1
        if level == "WARN":
            warnings += 1
        _emit(f"{level:4} {name:10} {detail}")

    _emit(f"wakey doctor {__version__}  (python {sys.version.split()[0]})")
    _emit(f"profile: {profile}")
    _emit("")

    report("OK", "python", f"{sys.executable}")

    temp = Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp")
    expected = REPO_ROOT / ".tmp"
    if str(temp).lower().startswith(str(expected).lower()):
        report("OK", "temp", str(temp))
    else:
        report("WARN", "temp", f"{temp} (expected {expected}; dot-source tools/env.ps1)")

    module = Path(__file__).resolve()
    report("OK", "wakey", f"{module}")

    from wakey import state

    home = state.home()
    if home.is_dir():
        report("OK", "state", str(home))
    else:
        report("WARN", "state", f"{home} does not exist yet (created by the first job)")

    stream = state.stream_path()
    report("OK" if stream.is_file() else "WARN", "stream",
           f"{stream}{'' if stream.is_file() else ' (no event has been published yet)'}")

    approvals = plan_approvals(home / "audit.log")
    agents = sorted({row.get("session", "") for row in approvals
                     if row.get("session") and row["session"] != "terminal"})
    if agents:
        report("WARN", "plans",
               f"{len(approvals)} plan approval(s), {len(agents)} from an agent session "
               f"({', '.join(agents)}); only the user approves a plan")
    elif approvals:
        report("OK", "plans", f"{len(approvals)} plan approval(s), all from a terminal session")

    if not profile.is_dir():
        report("FAIL", "profile", f"{profile} is not a directory")
        return _doctor_finish(failures, warnings, defer_summary, stats)
    package_path = profile / "package.json"
    patch_path = profile / "cordis.patch.yml"
    if not package_path.is_file():
        report("FAIL", "profile", f"{package_path} is missing")
        return 1

    try:
        package = _load_json(package_path)
    except (OSError, ValueError) as error:
        report("FAIL", "package", str(error))
        return _doctor_finish(failures, warnings, defer_summary, stats)

    deps = package.get("dependencies") or {}
    bundles = ((package.get("dsh") or {}).get("profile") or {}).get("bundles") or []
    dep = deps.get(PLUGIN_PACKAGE)
    bundle_ok = PLUGIN_PACKAGE in bundles
    if dep and bundle_ok:
        report("OK", "bundle", f"{PLUGIN_PACKAGE} -> {dep}")
    else:
        missing = []
        if not dep:
            missing.append("dependencies")
        if not bundle_ok:
            missing.append("dsh.profile.bundles")
        report("FAIL", "bundle", f"{PLUGIN_PACKAGE} missing from {', '.join(missing)}")

    patch = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""
    if not patch_path.is_file():
        report("FAIL", "mcp-row", f"{patch_path} is missing")
    elif has_wakey_server(patch):
        report("OK", "mcp-row", f"{MCP_ROW_ID}.servers.{SERVER_NAME}")
    elif row_block(patch, MCP_ROW_ID) is not None:
        report("FAIL", "mcp-row", f"{MCP_ROW_ID} exists but has no {SERVER_NAME} server")
    else:
        report("FAIL", "mcp-row", f"no {MCP_ROW_ID} row in {patch_path}")

    plugin_pkg = PLUGIN_DIR / "package.json"
    if plugin_pkg.is_file() and (PLUGIN_DIR / "index.js").is_file():
        report("OK", "plugin", str(PLUGIN_DIR))
    else:
        report("FAIL", "plugin", f"{PLUGIN_DIR} is not a plugin (index.js/package.json missing)")

    linked = profile / "node_modules" / "@mineooo" / "dsh-plugin-wakey"
    if linked.exists():
        report("OK", "link", str(linked))
    else:
        report("WARN", "link", f"{linked} missing (run the plugin manager install / pnpm install)")

    log = home / "wakey-plugin.log"
    manifest_hit = latest_manifest()
    install_time: float | None = None
    install_iso = ""
    action = ""
    if manifest_hit is not None:
        manifest_path, manifest = manifest_hit
        action = str(manifest.get("action") or "install")
        install_time = float(manifest.get("installed_at") or 0.0)
        install_iso = str(manifest.get("installed_at_iso") or _iso(install_time))
        if action == "install":
            report("OK", "install", f"installed at {install_iso} ({manifest_path.parent.name})")
        else:
            report("WARN", "install", f"{action} at {install_iso} ({manifest_path.parent.name})")
    else:
        report("WARN", "install", f"no manifest in {backup_root()} yet (run wakey install)")

    last_start: float | None = None
    if not log.is_file():
        report("WARN", "load-line", f"{log} not found (the Host has not loaded the plugin yet)")
    elif action == "uninstall":
        report("WARN", "load-line", "plugin was uninstalled; not expecting a load line")
    else:
        events = log_events(log)
        started = [ts for ts, kind in events if kind == "started"]
        fatals = [ts for ts, kind in events if kind == "fatal"]
        fatal = max(fatals) if fatals else None
        last_start = max(started) if started else None
        if fatal is not None and (install_time is None or fatal > install_time):
            report("FAIL", "load-line", f"wakey-dsh: FATAL at {_iso(fatal)}")
        elif install_time is None:
            report("WARN", "load-line",
                   f"cannot compare to an install: no manifest in {backup_root()}")
        elif last_start is None:
            report("FAIL", "load-line",
                   f"no timestamped 'wakey-dsh: started' line after install {install_iso}; restart the Host")
        elif last_start <= install_time:
            report("FAIL", "load-line",
                   f"last start {_iso(last_start)} is not newer than install {install_iso}; restart the Host")
        else:
            report("OK", "load-line", f"started {_iso(last_start)} (install {install_iso})")

    plugin_code = [PLUGIN_DIR / name for name in
                   ("index.js", "wakey-bridge.js", "remotes.js", "package.json")]
    existing = [path for path in plugin_code if path.is_file()]
    if last_start is not None and existing:
        code_mtime = max(path.stat().st_mtime for path in existing)
        newest = max(existing, key=lambda path: path.stat().st_mtime).name
        if code_mtime > last_start + 1.0:
            report("WARN", "restart",
                   f"plugin code is newer ({newest} {_iso(code_mtime)}) than the last start "
                   f"({_iso(last_start)}); restart the app")

    root = backup_root()
    report("OK" if root.is_dir() else "WARN", "backups",
           f"{root}{'' if root.is_dir() else ' (created by the first install)'}")

    return _doctor_finish(failures, warnings, defer_summary, stats)


def _doctor_finish(failures: int, warnings: int, defer_summary: bool,
                   stats: dict[str, int] | None) -> int:
    if stats is not None:
        stats["failures"] = failures
        stats["warnings"] = warnings
    if not defer_summary:
        _emit("")
        _emit(f"doctor: {failures} failure(s), {warnings} warning(s)")
    return 1 if failures else 0
