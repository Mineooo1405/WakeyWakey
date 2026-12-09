"""Shared polling helpers for end-to-end tests."""
from __future__ import annotations

import time
from pathlib import Path

from wakey import events, state


def wait_until(predicate, timeout: float = 30.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def wait_status(directory: Path, statuses: tuple[str, ...], timeout: float = 30.0) -> dict:
    def done() -> bool:
        return state.load_meta(directory).get("status") in statuses

    assert wait_until(done, timeout), (
        f"job {directory.name} stuck at {state.load_meta(directory).get('status')!r}; "
        f"events={[e.get('type') for e in events.read_all(directory)]}"
    )
    return state.load_meta(directory)


def wait_event_type(directory: Path, event_type: str, timeout: float = 30.0) -> dict:
    found: dict = {}

    def seen() -> bool:
        for event in events.read_all(directory):
            if event.get("type") == event_type:
                found.update(event)
                return True
        return False

    assert wait_until(seen, timeout), (
        f"no {event_type!r} event for {directory.name}; "
        f"events={[e.get('type') for e in events.read_all(directory)]}"
    )
    return found
