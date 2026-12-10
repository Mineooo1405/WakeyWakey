"""Copilot Stop hook body: stop_hook_active, no event, pending event, timeout clamp."""
from __future__ import annotations

import io
import json

from wakey import mcp_server


class FakeFeed:
    def __init__(self, event=None):
        self.event = event
        self.timeouts: list[float] = []
        self.consumers: list[tuple[str, str]] = []

    def __call__(self, remote_name, consumer):
        self.consumers.append((remote_name, consumer))
        return self

    def wait(self, timeout):
        self.timeouts.append(timeout)
        return self.event


EVENT = {"seq": 7, "type": "monitor", "target": "denseanalysis", "rule": "stall",
         "label": "stall", "monitor_id": "m1", "project": "dense",
         "containers": ["da_x"], "gpus": {"da_x": [0]}, "util": {"0": 0},
         "idle_min": 31.0, "log_tail": ["step 1"],
         "evidence": {"container": "da_x", "idle_min": 31.0, "stall_min": 30.0}}


def run_hook(monkeypatch, payload, event=None, wait=50.0):
    feed = FakeFeed(event)
    monkeypatch.setattr(mcp_server, "RemoteFeed", feed)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = mcp_server.hook_stop("lab", "denseanalysis", wait)
    return code, feed


def test_stop_hook_active_never_holds_twice(monkeypatch) -> None:
    code, feed = run_hook(monkeypatch, {"stop_hook_active": True}, event=EVENT)
    assert code == 0
    assert feed.consumers == [], "must not even open the remote stream"


def test_no_event_lets_the_turn_end(monkeypatch) -> None:
    code, feed = run_hook(monkeypatch, {"stop_hook_active": False}, event=None)
    assert code == 0
    assert feed.timeouts == [50.0]


def test_pending_event_blocks_with_copilot_decision(monkeypatch, capsys) -> None:
    code, feed = run_hook(monkeypatch, {}, event=EVENT)
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["decision"] == "block"
    assert "wakey monitor m1" in payload["reason"]
    assert "rule: stall" in payload["reason"]
    assert "evidence:" in payload["reason"]
    assert "container: da_x" in payload["reason"]
    assert feed.consumers == [("lab", "denseanalysis")]


def test_exit2_format_uses_stderr(monkeypatch, capsys) -> None:
    feed = FakeFeed(EVENT)
    monkeypatch.setattr(mcp_server, "RemoteFeed", feed)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    code = mcp_server.hook_stop("lab", "denseanalysis", 50.0, fmt="exit2")
    assert code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "wakey monitor m1" in err


def test_wait_is_clamped(monkeypatch) -> None:
    _, feed = run_hook(monkeypatch, {}, event=None, wait=0)
    assert feed.timeouts == [1.0]
    _, feed = run_hook(monkeypatch, {}, event=None, wait=9999)
    assert feed.timeouts == [600.0]


def test_empty_stdin_is_treated_as_no_hook_payload(monkeypatch) -> None:
    feed = FakeFeed(None)
    monkeypatch.setattr(mcp_server, "RemoteFeed", feed)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert mcp_server.hook_stop("lab", "c", 5) == 0
