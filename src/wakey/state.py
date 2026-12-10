"""State directory layout: jobs, logs, events, cursors."""
from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from wakey.util import read_json, write_json

ENV_HOME = "WAKEY_HOME"
DEFAULT_HOME = ".wakey"

ENV_MAX_WAIT = "WAKEY_MAX_WAIT"
DEFAULT_MAX_WAIT = 50.0

# The harness session that launched the job (recorded at launch time). The dsh
# plugin routes events back to exactly this session.
ENV_SESSION = "DSH_SESSION_ID"


def home() -> Path:
    raw = os.environ.get(ENV_HOME) or DEFAULT_HOME
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def jobs_dir() -> Path:
    return home() / "jobs"


def cursors_dir() -> Path:
    return home() / "cursors"


def job_dir(job_id: str) -> Path:
    return jobs_dir() / job_id


def log_path(directory: Path) -> Path:
    return Path(directory) / "job.log"


def events_path(directory: Path) -> Path:
    return Path(directory) / "events.jsonl"


def stream_path() -> Path:
    """Host-wide event stream: one JSON line per wake-worthy event, all jobs."""
    return home() / "events.jsonl"


def stream_lock_path() -> Path:
    return home() / ".events-stream.lock"


def streams_dir() -> Path:
    """Server-side stream leases: at most one live stream per laptop."""
    return home() / "streams"


def lease_path(client_host: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (client_host or "").strip()) or "unknown"
    return streams_dir() / f"{safe}.lease"


def stream_seq_path() -> Path:
    """Dense, host-wide sequence number for the event stream (duplicate detection)."""
    return home() / "events.seq"


def meta_path(directory: Path) -> Path:
    return Path(directory) / "meta.json"


def spec_path(directory: Path) -> Path:
    return Path(directory) / "spec.json"


def new_job_id() -> str:
    return "j" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def make_job_dir() -> Path:
    directory = job_dir(new_job_id())
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def load_meta(directory: Path) -> dict[str, Any]:
    return read_json(meta_path(directory), {}) or {}


def save_meta(directory: Path, meta: dict[str, Any]) -> None:
    write_json(meta_path(directory), meta)


def load_spec(directory: Path) -> dict[str, Any]:
    return read_json(spec_path(directory), {}) or {}


def save_spec(directory: Path, spec: dict[str, Any]) -> None:
    write_json(spec_path(directory), spec)


def all_job_dirs() -> list[Path]:
    root = jobs_dir()
    if not root.is_dir():
        return []
    dirs = [p for p in root.iterdir() if p.is_dir()]
    dirs.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    return dirs


def max_wait_default() -> float:
    raw = os.environ.get(ENV_MAX_WAIT)
    if not raw:
        return DEFAULT_MAX_WAIT
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_MAX_WAIT
