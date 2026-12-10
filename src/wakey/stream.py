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
import sys
import time
from pathlib import Path
from typing import Any, TextIO

from wakey import guard, state
from wakey.util import iso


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


def _emit(out: TextIO, obj: dict[str, Any]) -> None:
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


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
    max_seq = _max_seq(path)
    if after > max_seq and max_seq > 0:
        _emit(out, {"type": "cursor-reset", "after": after, "max_seq": max_seq, "ts": iso()})
        after = 0

    lines, offset, _ = _read_window(path, 0)
    pending = [(line, _parse(line)) for line in lines]
    last_emit = clock()
    while True:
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
            _emit(out, written)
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
            _emit(out, {"type": "keepalive", "last_seq": after, "ts": iso()})
            last_emit = clock()
        sleep(max(0.05, poll))
