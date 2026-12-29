"""Refuse test access to live project workspaces and the repository's live state.

Tests may read the checkout and write only under their pytest temp directory.
The live ``.wakey`` directory under this repository and live project workspaces
are never fixtures: touching them from a test can change real routing or jobs.

Python's audit hooks cover ``open`` and path operations from ``pathlib``,
``os``, ``io`` and ``shutil`` before the filesystem operation runs.  A
violation raises ``BaseException`` so production code's ``except Exception``
fallbacks cannot swallow it, and is recorded so fixture teardown still fails.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEM_TEMP = Path(tempfile.gettempdir()).resolve()


class WorkspaceAccessViolation(BaseException):
    """A test tried to access real project state instead of a temporary fixture."""


def _canonical(raw: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> str:
    text = os.fsdecode(raw)
    absolute = os.path.abspath(text)
    try:
        absolute = os.path.realpath(absolute)
    except OSError:
        pass
    return os.path.normcase(os.path.normpath(absolute))


def _contains(root: str, candidate: str) -> bool:
    try:
        return os.path.commonpath((root, candidate)) == root
    except ValueError:
        return False


def discover_forbidden_roots(state_dir: Path | None = None) -> tuple[str, ...]:
    """Return canonical real roots; synthetic roots can be supplied in tests."""
    state_dir = Path(state_dir) if state_dir is not None else REPO_ROOT / ".wakey"
    roots = {_canonical(state_dir)}
    workspaces: set[str] = set()
    try:
        state = json.loads((state_dir / "wakey-plugin-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        state = {}
    if isinstance(state, dict):
        mapped = state.get("workspaces")
        if isinstance(mapped, dict):
            workspaces.update(_canonical(value) for value in mapped.values()
                              if isinstance(value, str) and value.strip())
        live = state.get("liveSessions")
        if isinstance(live, list):
            workspaces.update(_canonical(row["cwd"]) for row in live
                              if isinstance(row, dict)
                              and isinstance(row.get("cwd"), str) and row["cwd"].strip())
        known = state.get("knownSessions")
        if isinstance(known, dict):
            workspaces.update(_canonical(value) for value in known.values()
                              if isinstance(value, str) and value.strip())
    repo = _canonical(REPO_ROOT)
    temp = _canonical(SYSTEM_TEMP)
    real = {entry for entry in workspaces
            if _contains(repo, entry) is False and _contains(temp, entry) is False
            and entry != repo}
    roots.update(real)
    if len(real) > 1:
        try:
            common = os.path.commonpath(tuple(real))
        except ValueError:
            common = ""
        drive, tail = os.path.splitdrive(common)
        if tail not in ("", os.sep) and not _contains(repo, common) and not _contains(temp, common):
            roots.add(common)
    return tuple(sorted(roots))


_PATH_EVENTS = {
    "open", "os.listdir", "os.scandir", "os.stat", "os.lstat", "os.chdir",
    "os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.replace",
    "os.chmod", "os.lchmod", "os.chown", "os.lchown", "os.utime",
    "os.truncate", "os.link", "os.symlink", "os.access", "os.readlink", "os.add_dll_directory",
    "os.startfile", "shutil.copyfile", "shutil.copymode", "shutil.copystat",
    "shutil.copytree", "shutil.rmtree", "shutil.move", "shutil.chown",
    "shutil.make_archive", "shutil.unpack_archive",
}
_OS_METADATA_PATHS = ("stat", "lstat", "access", "readlink")


class WorkspaceGuard:
    """An audit-hook guard with an explicit active window and violation ledger."""

    def __init__(self, roots: Iterable[str | os.PathLike[str]]):
        self.roots = tuple(sorted({_canonical(root) for root in roots}))
        self._active = 0
        self._local = threading.local()
        self._violations: list[str] = []
        self._installed = False

    def install(self) -> None:
        if not self._installed:
            # Python 3.12 does not emit audit events for stat/access/readlink.
            for name in _OS_METADATA_PATHS:
                original = getattr(os, name)

                def wrapped(path, *args, _name=name, _original=original, **kwargs):
                    self._audit(f"os.{_name}", (path,))
                    return _original(path, *args, **kwargs)

                setattr(os, name, wrapped)
            # Python 3.10's pathlib._NormalAccessor captured os.stat/os.lstat
            # at import time, so replacing os.* alone leaves Path.exists(),
            # stat(), lstat(), is_file() and friends outside the guard there.
            # The accessor is an ordinary instance on 3.10; newer versions
            # may not expose these attributes, in which case os.* plus the
            # audit hook is already sufficient.
            accessor = getattr(Path, "_accessor", None)
            if accessor is not None:
                for name in _OS_METADATA_PATHS:
                    original = getattr(accessor, name, None)
                    if original is None:
                        continue

                    def wrapped_path(path, *args, _name=name,
                                     _original=original, _guard=self, **kwargs):
                        _guard._audit(f"os.{_name}", (path,))
                        return _original(path, *args, **kwargs)

                    setattr(accessor, name, wrapped_path)
            sys.addaudithook(self._audit)
            self._installed = True

    def activate(self) -> None:
        self._active += 1

    def deactivate(self) -> None:
        if self._active <= 0:
            raise RuntimeError("workspace guard is not active")
        self._active -= 1

    def reset(self) -> None:
        self._violations.clear()

    @property
    def violations(self) -> tuple[str, ...]:
        return tuple(self._violations)

    def covers(self, path: str | os.PathLike[str]) -> bool:
        return self._forbidden(_canonical(path))

    def _forbidden(self, candidate: str) -> bool:
        return any(_contains(root, candidate) for root in self.roots)

    def _audit(self, event: str, args: tuple[Any, ...]) -> None:
        if self._active <= 0 or event not in _PATH_EVENTS:
            return
        if getattr(self._local, "busy", False):
            return
        self._local.busy = True
        try:
            for value in args:
                if not isinstance(value, (str, bytes, os.PathLike)):
                    continue
                try:
                    candidate = _canonical(value)
                except (TypeError, ValueError, OSError):
                    continue
                if self._forbidden(candidate):
                    message = (
                        f"{event} touched forbidden real project path {candidate!r}; "
                        "use tmp_path (or a temp directory under D:\\WakeyWakey\\.tmp), "
                        "never a live project workspace or the real .wakey"
                    )
                    self._violations.append(message)
                    raise WorkspaceAccessViolation(message)
        finally:
            self._local.busy = False


GUARD = WorkspaceGuard(discover_forbidden_roots())
GUARD.install()
