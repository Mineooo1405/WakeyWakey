"""Server processes run from an immutable copy of the wakey archive.

The laptop upload replaces ``wakey.pyz`` in place.  A daemon or stream started
from that path uses zipimport, which stores the archive path and reopens the file
whenever it imports a module or reads an entry it has not touched yet: an upload
in the middle of a run can then mix two versions of the code, and a module that
changed shape between the two fails at the worst moment.

So a server-side process pins itself to ``wakey-<sha12>.pyz`` next to the archive
(mode 0600) and re-executes from that copy before doing any work.  The upload only
ever rewrites ``wakey.pyz``, so the bytes a live process reads cannot change.
Copies no live process references are moved into ``.trash/<timestamp>/``; nothing
is deleted, per AGENTS 6.2.

Everything here is stdlib only and works from inside a zipapp: the archive path
comes from ``sys.argv[0]``, never from ``__file__``.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Iterable

ENV_SERVER = "WAKEY_SERVER"
ENV_DIR = "WAKEY_DIR"
TRASH_DIR = ".trash"
COPY_RE = re.compile(r"^wakey-[0-9a-f]{12,64}\.pyz$")
COPY_MODE = 0o600
CHUNK = 1024 * 1024


class ArchiveError(RuntimeError):
    """The archive could not be pinned to a stable copy."""


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Hex digest of a file, read in chunks (the archive is ~150 KB)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def copy_name(digest: str) -> str:
    return f"wakey-{digest[:12]}.pyz"


def _embedded_build(path: str | os.PathLike[str]) -> str:
    """The digest prefix in a pinned copy's name, or ``""`` for another path."""
    match = re.match(r"^wakey-([0-9a-f]{12,64})\.pyz$", Path(path).name)
    return match.group(1) if match else ""


def running_build_id(pid: int,
                     read_cmdline: Callable[[int], str] | None = None) -> str:
    """Build digest carried by the archive a live process was started from.

    Server processes re-exec from ``wakey-<digest>.pyz``.  Reading the actual
    argv works for an older daemon too: it needs neither a new heartbeat field
    nor the old process to have recorded its own build.  An unknown/unavailable
    cmdline is reported as the empty string, never guessed from the currently
    uploaded ``wakey.pyz``.
    """
    read = read_cmdline or default_read_cmdline()
    for token in (read(pid) or "").split():
        candidate = Path(token.split("=", 1)[-1])
        digest = _embedded_build(candidate)
        if digest:
            return digest
    return ""


def current_build_id(argv: list[str] | None = None,
                     package_file: str | os.PathLike[str] | None = None) -> str:
    """Short digest of the laptop build the current CLI invocation will deploy.

    A direct ``python dist/wakey.pyz up`` hashes its running archive.  The
    normal installed ``wakey.exe up`` is a console script in the source
    checkout; after a build it compares against that checkout's
    ``dist/wakey.pyz``.  No built artifact means the identity is unknown.
    """
    arguments = list(sys.argv if argv is None else argv)
    if arguments:
        try:
            own = Path(arguments[0])
            if own.is_file() and own.suffix.lower() == ".pyz":
                return sha256_file(own)[:12]
        except OSError:
            pass
    try:
        here = Path(package_file or __file__).resolve()
        artifact = next((parent / "dist" / "wakey.pyz" for parent in here.parents
                         if (parent / "pyproject.toml").is_file()), None)
        if artifact is not None and artifact.is_file():
            return sha256_file(artifact)[:12]
    except OSError:
        pass
    return ""


def is_versioned(path: str | os.PathLike[str]) -> bool:
    """True when the path is already one of our pinned copies."""
    return bool(COPY_RE.match(Path(path).name))


def _inside(directory: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
    except (OSError, ValueError):
        return False
    return True


def ensure_copy(archive: str | os.PathLike[str], directory: str | os.PathLike[str],
                *, digest: str | None = None) -> Path:
    """The pinned copy of *archive* inside *directory*, created when missing.

    A copy that already exists with the same digest is reused; one with the same
    name but different bytes is refused rather than overwritten, because a live
    process may be reading it.
    """
    source = Path(archive)
    root = Path(directory)
    if not source.is_file():
        raise ArchiveError(f"no archive at {source}")
    if not root.is_dir():
        raise ArchiveError(f"no directory at {root}")
    digest = digest or sha256_file(source)
    target = root / copy_name(digest)
    if not _inside(root, target):
        raise ArchiveError(f"{target} is outside {root}")
    if target.is_file():
        if sha256_file(target) != digest:
            raise ArchiveError(
                f"{target} exists with different bytes; refusing to overwrite a "
                "copy a live process may be reading")
        return target
    tmp = root / (target.name + ".tmp")
    tmp.write_bytes(source.read_bytes())
    if sha256_file(tmp) != digest:
        raise ArchiveError(f"copy of {source} does not verify")
    os.replace(tmp, target)
    try:
        os.chmod(target, COPY_MODE)
    except OSError:
        pass
    return target


def default_read_cmdline() -> Callable[[int], str]:
    """Read ``/proc/<pid>/cmdline``; empty string when it is unavailable."""

    def read(pid: int) -> str:
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return ""
        return raw.replace(b"\0", b" ").decode("utf-8", "replace")

    return read


def _proc_pids() -> list[int]:
    """Pids visible through /proc (empty on Windows and on a locked-down host)."""
    root = Path("/proc")
    if not root.is_dir():
        return []
    return [int(entry.name) for entry in root.iterdir() if entry.name.isdigit()]


def live_references(directory: str | os.PathLike[str],
                    read_cmdline: Callable[[int], str] | None = None,
                    pids: Iterable[int] | None = None) -> set[str]:
    """Copy paths under *directory* that some live process has in its argv."""
    root = Path(directory)
    read = read_cmdline or default_read_cmdline()
    found: set[str] = set()
    for pid in (_proc_pids() if pids is None else pids):
        text = read(pid)
        for token in text.split():
            candidate = Path(token.split("=", 1)[-1])
            if candidate.suffix == ".pyz" and candidate.parent.name == root.name:
                found.add(str(candidate))
    return found


def stale_copies(directory: str | os.PathLike[str], current: str | os.PathLike[str],
                 read_cmdline: Callable[[int], str] | None = None,
                 pids: Iterable[int] | None = None) -> list[Path]:
    """Pinned copies that are neither *current* nor referenced by a live process."""
    root = Path(directory)
    if not root.is_dir():
        return []
    keep = {Path(current).name, str(Path(current))}
    referenced = live_references(root, read_cmdline, pids)
    stale: list[Path] = []
    for path in sorted(root.glob("wakey-*.pyz")):
        if not COPY_RE.match(path.name) or path.name in keep or str(path) in keep:
            continue
        if str(path) in referenced:
            continue
        stale.append(path)
    return stale


def move_to_trash(paths: Iterable[Path], directory: str | os.PathLike[str],
                  *, now: float | None = None) -> list[Path]:
    """Move *paths* into ``<directory>/.trash/<stamp>/`` and return the new paths."""
    root = Path(directory)
    paths = list(paths)
    if not paths:
        return []
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now if now is not None else time.time()))
    trash = root / TRASH_DIR / stamp
    trash.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for path in paths:
        if not _inside(root, path):
            continue
        target = trash / path.name
        if target.exists():
            target = trash / f"{path.name}.{int(time.time())}"
        path.replace(target)
        moved.append(target)
    return moved


def cleanup(directory: str | os.PathLike[str], current: str | os.PathLike[str],
            read_cmdline: Callable[[int], str] | None = None,
            *, now: float | None = None, pids: Iterable[int] | None = None) -> list[Path]:
    """Send every pinned copy no live process uses to ``.trash``."""
    return move_to_trash(stale_copies(directory, current, read_cmdline, pids), directory,
                         now=now)


def reexec_from_copy(*, env: dict[str, str] | None = None, argv: list[str] | None = None,
                     execv: Callable[[str, list[str]], None] | None = None,
                     read_cmdline: Callable[[int], str] | None = None) -> list[str] | None:
    """Re-exec a server process from its pinned copy.

    Returns the argv it executed, or ``None`` when nothing had to happen: not a
    server process, not running from an archive file, or already running from a
    pinned copy.  Never raises for a missing archive: a source checkout must keep
    working.
    """
    environment = os.environ if env is None else env
    if environment.get(ENV_SERVER) != "1":
        return None
    arguments = list(sys.argv if argv is None else argv)
    if not arguments:
        return None
    archive = Path(arguments[0])
    if not archive.is_file():
        return None
    directory = Path(environment.get(ENV_DIR) or archive.parent)
    if not directory.is_dir():
        return None
    if is_versioned(archive):
        cleanup(directory, archive, read_cmdline)
        return None
    try:
        target = ensure_copy(archive, directory)
    except (ArchiveError, OSError):
        return None
    if target.resolve() == archive.resolve():
        return None
    new_argv = [sys.executable, str(target), *arguments[1:]]
    (execv or os.execv)(sys.executable, new_argv)
    return new_argv
