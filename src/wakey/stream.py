"""Follow the host-wide event stream: what the laptop says over ssh.

``wakey stream --after N`` prints one JSON object per line for ``seq > N`` and
then keeps the pipe open: new stream lines as they are appended, and one
keepalive line every ``--keepalive`` seconds so a silent ssh link stays known
alive to both ends. A cursor left ahead of the file (state wiped) is signalled
with one ``cursor-reset`` line before replaying from the start, so the reader
can tell "nothing happened" from "the sequence restarted".
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, TextIO

from wakey import guard, state
from wakey.util import iso, proc_start, read_json, write_json


def _parse(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _read_window(path: Path, offset: int) -> tuple[list[str], int, int]:
    """Complete lines after ``offset`` plus the new offset and the current size."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, 2)
            if size < offset:
                offset = 0  # file was replaced/truncated
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return [], offset, 0
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset, size
    chunk = data[: end + 1]
    return chunk.decode("utf-8", "replace").splitlines(), offset + len(chunk), size


def _emit(out: TextIO, obj: dict[str, Any]) -> bool:
    """Write one line; False means stdout is gone (ssh closed) and we must stop."""
    try:
        out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        out.flush()
        return True
    except (BrokenPipeError, ConnectionResetError):
        return False
    except OSError as err:
        # Windows reports a closed pipe as errno 22/winerror 232, not EPIPE
        if err.errno in (32, 22) or getattr(err, "winerror", None) in (109, 232):
            return False
        raise


def _max_seq(path: Path) -> int:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            seqs = []
            for line in fh:
                event = _parse(line.strip())
                if event and isinstance(event.get("seq"), int):
                    seqs.append(int(event["seq"]))
    except OSError:
        return 0
    return max(seqs) if seqs else 0


# ---------------------------------------------------------------------------
# server-side stream lease
#
# At most one live stream per laptop host. A new stream for the same host
# overwrites the lease; the previous stream notices on its next poll and exits
# cleanly (exit 0), so nobody has to kill a process by hand (AGENTS.md 6.3).
# ``--once`` streams are short polls and never take the lease, otherwise every
# poll from the laptop would evict the live stream.
# ---------------------------------------------------------------------------

def _take_lease(client_host: str) -> None:
    path = state.lease_path(client_host)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"pid": os.getpid(), "start": proc_start(os.getpid()),
                      "host": client_host, "taken_at": iso()})


def _holds_lease(client_host: str) -> bool:
    data = read_json(state.lease_path(client_host), None)
    if not isinstance(data, dict):
        return False
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return pid == os.getpid() and data.get("start") == proc_start(os.getpid())


def lease_taken_by(client_host: str) -> int | None:
    """Pid recorded in the lease when it is not us (diagnostics only)."""
    data = read_json(state.lease_path(client_host), None)
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    return pid if pid != os.getpid() else None



def follow(after: int, out: TextIO | None = None, once: bool = False,
           poll: float = 1.0, keepalive: float = 15.0,
           path: Path | None = None, sleep=time.sleep,
           clock=time.time, client_host: str = "") -> int:
    """Stream events after ``after``; return the number of events written."""
    out = out or sys.stdout
    path = Path(path or state.stream_path())
    after = max(0, int(after))
    emitted = 0
    if guard.active():
        guard.enter()
        guard.audit("stream-start", f"after={after}",
                    session=client_host or None)
    # Only a continuous stream owns a lease; --once polls must not evict it.
    lease = client_host if (client_host and not once) else ""
    if lease:
        _take_lease(lease)
        guard.audit("stream-lease", f"taken host={lease}")
    max_seq = _max_seq(path)
    if after > max_seq and max_seq > 0:
        if not _emit(out, {"type": "cursor-reset", "after": after,
                           "max_seq": max_seq, "ts": iso()}):
            return emitted
        after = 0

    lines, offset, _ = _read_window(path, 0)
    pending = [(line, _parse(line)) for line in lines]
    last_emit = clock()
    while True:
        if lease and not _holds_lease(lease):
            guard.audit("stream-stop", f"lease for {lease} taken by another stream")
            return emitted
        if guard.stop_requested():
            guard.audit("stream-stop", "STOP present")
            _emit(out, {"type": "stopped", "reason": guard.STOP_FILE, "ts": iso()})
            return emitted
        wrote = False
        while pending:
            raw, event = pending.pop(0)
            if event is None:
                continue
            seq = event.get("seq")
            if not isinstance(seq, int) or seq <= after:
                continue
            after = seq
            written = dict(event)
            written.setdefault("ts", iso())
            if not _emit(out, written):
                return emitted
            emitted += 1
            wrote = True
            last_emit = clock()
        if once:
            return emitted
        new_lines, offset, size = _read_window(path, offset)
        if size < offset:
            offset = 0
        if new_lines:
            pending.extend((line, _parse(line)) for line in new_lines)
            continue
        if not wrote and clock() - last_emit >= keepalive:
            beat: dict[str, Any] = {"type": "keepalive", "last_seq": after, "ts": iso()}
            daemons = state.read_daemons(now=clock())
            if daemons:
                beat["daemons"] = daemons
            if not _emit(out, beat):
                return emitted
            last_emit = clock()
        sleep(max(0.05, poll))
