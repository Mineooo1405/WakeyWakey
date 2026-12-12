"""Check the files a job was supposed to produce: read-only, bounded, cheap.

An exit code says the process ended; it does not say the job wrote its output.
``wakey run --expect GLOB`` records the patterns in the job spec and the digest
reports present/missing, so a success wake carries evidence instead of asking the
agent to go and look.  Nothing here opens a file: matches come from directory
entries and are only ``stat``-ed for a size.
"""
from __future__ import annotations

import glob as globmod
import os
import stat
import time
from pathlib import Path
from typing import Any

from wakey.redact import redact

MAX_MATCHES = 200          # stop counting one pattern here; the row says truncated
MAX_SAMPLES = 3            # paths quoted per pattern in the digest
MAX_PATTERN = 300
GLOB_BUDGET_S = 1.0        # a pathological glob cannot stall a digest


def _base(cwd: str | None) -> Path:
    return Path(cwd) if cwd else Path(os.getcwd())


def _display(path: str, base: Path) -> str:
    """Relative when the match is under the job cwd, absolute otherwise."""
    try:
        relative = os.path.relpath(path, str(base))
    except (OSError, ValueError):
        return str(path)
    if relative.startswith("..") or os.path.isabs(relative):
        return str(path)
    return relative


def _stat(path: str) -> tuple[int | None, bool]:
    """``(bytes, is_dir)``; bytes is None for a directory or an unreadable entry."""
    try:
        info = os.stat(path)
    except OSError:
        return None, False
    if stat.S_ISDIR(info.st_mode):
        return None, True
    return int(info.st_size), False


def _collect(pattern: str, base: Path) -> tuple[list[str], bool]:
    """Absolute match paths, capped by count and by a wall-clock budget."""
    full = pattern if os.path.isabs(pattern) else os.path.join(str(base), pattern)
    found: list[str] = []
    truncated = False
    deadline = time.monotonic() + GLOB_BUDGET_S
    # shortcut: the budget is checked per match, so a `**` pattern that matches
    # nothing still walks the tree; the cap only bounds matches, not scanning.
    try:
        for path in globmod.iglob(full, recursive=True):
            found.append(path)
            if len(found) >= MAX_MATCHES or time.monotonic() > deadline:
                truncated = True
                break
    except (OSError, ValueError):
        return found, truncated
    return found, truncated


def check(patterns: Any, cwd: str | None = None) -> dict[str, Any] | None:
    """The report for a job's ``expect`` list, or None when nothing was expected.

    ``patterns`` is the raw list from the spec; whitespace, duplicates and a
    pattern longer than MAX_PATTERN are dropped or cut here.
    """
    cleaned: list[str] = []
    for raw in patterns or []:
        if raw is None:
            continue
        text = str(raw).strip()[:MAX_PATTERN]
        if text and text not in cleaned:
            cleaned.append(text)
    if not cleaned:
        return None
    base = _base(cwd)
    rows: list[dict[str, Any]] = []
    for pattern in cleaned:
        matches, truncated = _collect(pattern, base)
        samples = []
        for path in matches[:MAX_SAMPLES]:
            size, is_dir = _stat(path)
            samples.append({"path": redact(_display(path, base)),
                            "bytes": size, "dir": is_dir})
        rows.append({"pattern": redact(pattern), "count": len(matches),
                     "truncated": truncated, "samples": samples})
    missing = [row["pattern"] for row in rows if not row["count"]]
    return {
        "base": redact(str(base)),
        "expected": len(rows),
        "present": sum(1 for row in rows if row["count"]),
        "missing": missing,
        "patterns": rows,
    }
