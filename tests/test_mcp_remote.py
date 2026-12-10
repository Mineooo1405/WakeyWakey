"""MCP over ssh: per-consumer cursor, consumer isolation, target filtering."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from wakey import mcp_server, state
from wakey.mcp_server import RemoteFeed, call_tool, set_remote_feed


def line(event: dict) -> str:
    return json.dumps(event) + "\n"


class FakeSsh:
    """Fake ssh_exec: returns the events with seq > after, like stream --once."""

    def __init__(self, events: list[dict]) -> None:
        self.events = events
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], timeout: float = 0) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:2] == ["stream", "--once"]:
            after = int(args[args.index("--after") + 1])
            out = "".join(line(event) for event in self.events if event["seq"] > after)
            return subprocess.CompletedProcess(args, 0, out, "")
        if args[:1] == ["jobs"]:
            return subprocess.CompletedProcess(args, 0, "j1 running\n", "")
        if args[:1] == ["digest"]:
            return subprocess.CompletedProcess(args, 0, f"digest of {args[1]}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")


def feed(tmp_path: Path, ssh: FakeSsh, consumer: str) -> RemoteFeed:
    return RemoteFeed("lab", consumer, home=tmp_path / "home", ssh_exec=ssh,
                      clock=lambda: 0.0, sleep=lambda _s: None)


def test_consumer_isolation_and_per_consumer_cursors(tmp_path: Path) -> None:
    events = [
        {"seq": 1, "type": "monitor", "target": "da_a", "label": "stall",
         "monitor_id": "m1", "containers": ["da_x"], "gpus": {"da_x": [0]},
         "util": {"0": 0}, "idle_min": 31.0, "log_tail": []},
        {"seq": 2, "type": "monitor", "target": "da_b", "label": "queue_empty",
         "monitor_id": "m1", "containers": [], "gpus": {}, "util": {},
         "idle_min": 11.0, "log_tail": []},
        {"seq": 3, "type": "finished", "session": "session-a", "job": "j1"},
        {"seq": 4, "type": "monitor", "target": "da_a", "label": "queue_empty",
         "monitor_id": "m1", "containers": [], "gpus": {}, "util": {},
         "idle_min": 12.0, "log_tail": []},
    ]
    ssh = FakeSsh(events)
    a = feed(tmp_path, ssh, "da_a")
    b = feed(tmp_path, ssh, "da_b")
    first = a.wait(1.0)
    assert first is not None and first["seq"] == 1 and first["target"] == "da_a"
    assert a.load_cursor() == 1
    second = b.wait(1.0)
    assert second is not None and second["seq"] == 2 and second["target"] == "da_b"
    assert b.load_cursor() == 2, "b skipped a's earlier event but not its own"
    timeout = a.wait(0.0)
    assert timeout is not None and timeout["seq"] == 4
    assert a.load_cursor() == 4
    # b never receives a's events, a never receives b's
    assert b.wait(0.0) is None
    assert b.load_cursor() == 4

    stored = json.loads((tmp_path / "home" / "mcp-cursors.json").read_text())
    assert stored["lab"]["da_a"] == 4 and stored["lab"]["da_b"] == 4


def test_dsh_session_events_are_not_delivered_to_a_consumer(tmp_path: Path) -> None:
    ssh = FakeSsh([
        {"seq": 1, "type": "finished", "session": "session-a", "job": "j1"},
        {"seq": 2, "type": "monitor", "target": "da_a", "label": "stall",
         "monitor_id": "m1", "containers": [], "gpus": {}, "util": {},
         "idle_min": 31.0, "log_tail": []},
    ])
    a = feed(tmp_path, ssh, "da_a")
    found = a.wait(0.0)
    assert found is not None and found["seq"] == 2
    assert a.load_cursor() == 2, "the dsh event advanced the cursor but was not delivered"


def test_call_tool_uses_feed_and_renders_monitor_digest(tmp_path: Path) -> None:
    ssh = FakeSsh([
        {"seq": 1, "type": "monitor", "target": "da_a", "label": "stall",
         "monitor_id": "m1", "containers": ["da_x"], "gpus": {"da_x": [0]},
         "util": {"0": 0}, "idle_min": 31.0,
         "log_tail": ["line one", "line two"], "project": "dense"},
    ])
    previous = mcp_server._REMOTE_FEED
    set_remote_feed(feed(tmp_path, ssh, "da_a"))
    try:
        text = call_tool("wait_for_event", {"timeout_s": 1})
        assert "[wakey] stall da_x" in text and "monitor: m1" in text
        assert "da_x" in text and "line one" in text
        assert "digest of j9" in call_tool("job_digest", {"job_id": "j9"})
        assert "j1 running" in call_tool("list_jobs", {})
        empty = call_tool("wait_for_event", {"timeout_s": 0})
        assert "no monitor event yet for consumer 'da_a'" in empty
    finally:
        set_remote_feed(previous)
