"""The wakey_note MCP tool: writes the journal entry for the woken turn."""
from __future__ import annotations

import json
from pathlib import Path

from wakey import journal, mcp_server


def _pending(session: str, jobs: dict) -> None:
    journal.write_pending(session, jobs)


def test_wakey_note_is_listed():
    names = {tool["name"] for tool in mcp_server.TOOLS}
    assert "wakey_note" in names


def test_wakey_note_uses_the_batch_seq(wakey_home: Path, monkeypatch):
    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    _pending("session-test", {"e_both_s0": {"seq": 114, "rule": "container_exited",
                                            "label": "unknown_failure"}})
    text = mcp_server.call_tool("wakey_note", {"job": "e_both_s0", "text": "rerun queued"})
    assert "seq=114" in text and "kind=note" in text
    entries = journal.entries("e_both_s0")
    assert entries[0]["text"] == "rerun queued"
    assert entries[0]["rule"] == "container_exited"


def test_wakey_note_replaces_the_auto_entry(wakey_home: Path, monkeypatch):
    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    _pending("session-test", {"e_both_s0": {"seq": 5}})
    journal.auto("e_both_s0", 5, "auto text")
    out = mcp_server.call_tool("wakey_note", {"job": "e_both_s0", "text": "real note"})
    assert "replaced the auto entry" in out
    assert [entry["kind"] for entry in journal.entries("e_both_s0")] == ["note"]


def test_wakey_note_rejects_unknown_job_and_lists_valid_ones(wakey_home: Path, monkeypatch):
    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    _pending("session-test", {"e_both_s0": {"seq": 1}})
    out = mcp_server.call_tool("wakey_note", {"job": "not_a_job", "text": "x"})
    assert out.startswith("error:") and "e_both_s0" in out
    bad = mcp_server.call_tool("wakey_note", {"job": "../etc", "text": "x"})
    assert bad.startswith("error:")


def test_wakey_note_requires_text(wakey_home: Path):
    assert mcp_server.call_tool("wakey_note", {"job": "e_both_s0"}).startswith("error:")


def test_wakey_note_works_with_the_remote_feed_installed(wakey_home: Path, monkeypatch):
    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    _pending("session-test", {"e_both_s0": {"seq": 2}})
    feed = object()
    mcp_server.set_remote_feed(feed)  # type: ignore[arg-type]
    try:
        out = mcp_server.call_tool("wakey_note", {"job": "e_both_s0", "text": "remote turn"})
    finally:
        mcp_server.set_remote_feed(None)
    assert "seq=2" in out
    assert json.loads(json.dumps(journal.entries("e_both_s0")))[0]["text"] == "remote turn"


class _Feed:
    remote_name = "lab"


def test_wakey_note_accepts_a_job_that_only_has_a_row_on_the_remote(wakey_home: Path,
                                                                   monkeypatch):
    """``pn_k4_s1`` ended in a restart gap: no wake, no local job dir, a queue row."""
    from wakey import remote

    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    monkeypatch.setattr(remote, "queue_rows",
                        lambda name, project="": [{"name": "pn_k4_s1", "status": "done"},
                                                  {"name": "da_es750c_s0", "status": "running"}])
    mcp_server.set_remote_feed(_Feed())  # type: ignore[arg-type]
    try:
        out = mcp_server.call_tool("wakey_note",
                                   {"job": "pn_k4_s1", "text": "exit 0, 362 s, late event"})
    finally:
        mcp_server.set_remote_feed(None)
    assert out.startswith("journal: "), out
    assert "kind=note" in out
    assert journal.entries("pn_k4_s1")[0]["text"] == "exit 0, 362 s, late event"


def test_wakey_note_still_rejects_an_unknown_job_with_the_remote_feed(wakey_home: Path,
                                                                    monkeypatch):
    from wakey import remote

    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    monkeypatch.setattr(remote, "queue_rows",
                        lambda name, project="": [{"name": "pn_k4_s1", "status": "done"}])
    mcp_server.set_remote_feed(_Feed())  # type: ignore[arg-type]
    try:
        out = mcp_server.call_tool("wakey_note", {"job": "pn_k4_typo", "text": "x"})
    finally:
        mcp_server.set_remote_feed(None)
    assert out.startswith("error:")
