"""Append-only event log plus per-consumer cursors (deliver-once)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from wakey import state
from wakey.util import FileLock, iso, read_json, write_json

EVENT_TYPES = ("started", "progress", "stall", "timeout", "finished", "lost")
_LOCK_NAME = ".events.lock"


def _count_lines(path: Path) -> int:
    count = 0
    try:
        with open(path, "rb") as fh:
            for _ in fh:
                count += 1
    except OSError:
        return 0
    return count


def event_id(job_id: str, seq: Any) -> str:
    """The only place an event id is built.

    The seq is part of the id on purpose.  Events emitted inside one tick (two
    containers exiting in the same second, a monitor and a daemon rule firing
    together) share a timestamp, so a timestamp-only id made the second event
    look already delivered to every consumer that dedupes by id.  Seq is dense
    and monotonic per source, so (job, seq) is unique for good.
    """
    return f"{job_id}:{seq}"


def append(directory: Path, event_type: str, **fields: Any) -> dict[str, Any]:
    """Append one event under a lock; seq is dense and monotonic per job."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = state.events_path(directory)
    with FileLock(directory / _LOCK_NAME):
        event = {"seq": _count_lines(path) + 1, "ts": iso(), "job_id": directory.name,
                 "type": event_type}
        event.update(fields)
        event["id"] = event_id(directory.name, event["seq"])
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return event


def append_stream(job_id: str, event_type: str, **fields: Any) -> dict[str, Any]:
    """Append one line to the host-wide stream the dsh plugin tails.

    Separate from the per-job log: the plugin needs a single file that carries
    the session id, so it can route without scanning every job directory.
    """
    path = state.stream_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    seq_path = state.stream_seq_path()
    with FileLock(state.stream_lock_path()):
        try:
            seq = int(seq_path.read_text(encoding="utf-8").strip()) + 1
        except (OSError, ValueError):
            seq = _count_lines(path) + 1
        event: dict[str, Any] = {"seq": seq, "ts": iso(), "job": job_id, "type": event_type}
        event.update(fields)
        event.setdefault("session", "")
        event["id"] = event_id(job_id, seq)
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        seq_path.write_text(str(seq), encoding="utf-8")
    return event


def repeats(loop_key: str, label: str, error_line: str, limit: int = 500) -> int:
    """How many earlier runs with this loop key ended in this same failure."""
    if not loop_key:
        return 0
    path = state.stream_path()
    if not path.exists():
        return 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-limit:]
    except OSError:
        return 0
    count = 0
    for raw in reversed(lines):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get("loop_key") != loop_key:
            continue
        if event.get("type") == "started":
            break
        if (event.get("status") != "failed" or event.get("label") != label
                or event.get("error_line") != error_line):
            break
        count += 1
    return count


def read_all(directory: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    try:
        with open(state.events_path(directory), "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return events


def last_event(directory: Path) -> dict[str, Any] | None:
    events = read_all(directory)
    return events[-1] if events else None


def _cursor_file(consumer: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in consumer) or "default"
    return state.cursors_dir() / (safe + ".json")


def load_cursor(consumer: str) -> dict[str, int]:
    data = read_json(_cursor_file(consumer), {}) or {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float))}


def save_cursor(consumer: str, cursor: dict[str, int]) -> None:
    write_json(_cursor_file(consumer), cursor)


def first_undelivered(jobs: list[Path] | None = None,
                      types: set[str] | None = None) -> tuple[Path, dict[str, Any]] | None:
    """Oldest undelivered event (optionally restricted to wake-worthy types)."""
    return _first_undelivered("default", jobs, types)


def _first_undelivered(consumer: str, jobs: list[Path] | None = None,
                       types: set[str] | None = None) -> tuple[Path, dict[str, Any]] | None:
    cursor = load_cursor(consumer)
    best: tuple[float, int, Path, dict[str, Any]] | None = None
    for directory in (jobs if jobs is not None else state.all_job_dirs()):
        seen = cursor.get(directory.name, 0)
        for event in read_all(directory):
            if event.get("seq", 0) <= seen:
                continue
            if types is not None and event.get("type") not in types:
                continue
            ts = 0.0
            best_candidate = (ts, event.get("seq", 0), directory, event)
            if best is None or best_candidate[:2] < best[:2]:
                best = best_candidate
            break
    if best is None:
        return None
    _, seq, directory, event = best
    cursor[directory.name] = seq
    save_cursor(consumer, cursor)
    return directory, event


def wait_for_event(consumer: str = "default", timeout: float = 50.0,
                   jobs: list[Path] | None = None, poll: float = 0.2,
                   types: set[str] | None = None
                   ) -> tuple[Path, dict[str, Any]] | None:
    """Block until an undelivered event exists or the deadline passes."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        found = _first_undelivered(consumer, jobs, types)
        if found is not None:
            return found
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll, remaining))


def running_jobs() -> list[Path]:
    result = []
    for directory in state.all_job_dirs():
        meta = state.load_meta(directory)
        if meta.get("status") in ("running", "stalled"):
            result.append(directory)
    return result
