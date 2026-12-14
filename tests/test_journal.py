"""The per-job journal: format, caps, replacement of the auto entry, redaction."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from wakey import cli, journal
from wakey.redact import redact

FIXTURE = Path(__file__).resolve().parents[1] / "plugin" / "test" / "fixtures" / "redact_samples.json"


def _pending(session: str, jobs: dict) -> None:
    journal.write_pending(session, jobs)


def test_safe_job_rejects_traversal_and_spaces():
    for bad in ("../etc", "a b", "", "..", "x/y", "a" * 200):
        with pytest.raises(journal.JournalError):
            journal.safe_job(bad)
    assert journal.safe_job("e_both_s0") == "e_both_s0"
    assert journal.safe_job("j20261210-030543-cee1") == "j20261210-030543-cee1"


def test_note_writes_entry_and_index(wakey_home: Path):
    journal.write_pending("session-a", {"e_both_s0": {"seq": 42, "rule": "container_exited",
                                                      "label": "unknown_failure"}})
    row = journal.note("e_both_s0", "loss 2.1, decided to rerun", session="session-a",
                       when=1797000000.0)
    assert row["kind"] == "note" and row["replaced"] is False
    text = Path(row["path"]).read_text(encoding="utf-8")
    assert "seq=42" in text and "kind=note" in text
    assert "decided to rerun" in text
    index = journal.index_path().read_text(encoding="utf-8")
    assert "seq=42 e_both_s0" in index and "kind=note" in index


def test_auto_then_note_for_same_seq_replaces_it(wakey_home: Path):
    journal.auto("e_both_s0", 7, "auto: the turn ended", rule="container_exited")
    row = journal.note("e_both_s0", "real note", seq=7)
    assert row["replaced"] is True
    entries = journal.entries("e_both_s0")
    assert [entry["kind"] for entry in entries] == ["note"]
    assert entries[0]["text"] == "real note"
    # the auto entry's index line stays; the note does not add a duplicate
    lines = journal.index_lines(0)
    assert len([line for line in lines if "seq=7" in line]) == 1


def test_note_restricted_to_the_batch_or_known_jobs(wakey_home: Path):
    _pending("session-a", {"e_both_s0": {"seq": 3, "rule": "container_exited",
                                         "label": "unknown_failure"}})
    row = journal.note("e_both_s0", "ok", session="session-a")
    assert row["seq"] == 3
    with pytest.raises(journal.JournalError) as err:
        journal.note("someone_else", "nope", session="session-a")
    assert "e_both_s0" in str(err.value)


def test_note_without_pending_uses_the_last_seq(wakey_home: Path):
    journal.auto("e_both_s0", 5, "auto 5")
    row = journal.note("e_both_s0", "note without a batch")
    assert row["seq"] == 5


def test_note_without_a_session_finds_the_batch_that_carried_the_job(wakey_home: Path):
    """The MCP server has no session id, so the note takes its seq from the batch file."""
    journal.write_pending("session-other", {"e_both_s0": {"seq": 21, "rule": "container_exited",
                                                          "label": "unknown_failure"}})
    row = journal.note("e_both_s0", "found through the pending file")
    assert row["seq"] == 21
    entries = journal.entries("e_both_s0")
    assert entries[0]["seq"] == "21" and entries[0]["rule"] == "container_exited"


def test_note_text_is_redacted_and_capped(wakey_home: Path):
    row = journal.append("e_both_s0", seq=1, kind="note", text="token hf_abcdefghijklmnopqrstuvwx")
    assert "hf_<redacted>" in row["text"]
    long_row = journal.append("e_both_s0", seq=2, kind="note", text="x" * 9000)
    assert len(long_row["text"]) == journal.MAX_NOTE


def test_file_rotates_and_keeps_three_generations(wakey_home: Path, monkeypatch):
    monkeypatch.setattr(journal, "JOB_CAP", 600)
    journal.append("e_both_s0", seq=1, kind="auto", text="y" * 500)
    journal.append("e_both_s0", seq=2, kind="auto", text="z" * 500)
    journal.append("e_both_s0", seq=3, kind="auto", text="w" * 500)
    base = journal.directory()
    assert (base / "e_both_s0.md").is_file()
    assert (base / "e_both_s0.2.md").is_file()


def test_has_note_and_notes_for_ignore_auto(wakey_home: Path):
    journal.auto("e_both_s0", 4, "auto text")
    assert journal.has_note("e_both_s0", [4]) is False
    journal.note("e_both_s0", "note text", seq=4)
    assert journal.has_note("e_both_s0", [4]) is True
    assert journal.notes_for("e_both_s0", [4]) == ["note text"]


def test_render_and_index_commands(wakey_home: Path, capsys):
    journal.append("e_both_s0", seq=9, kind="note", text="hello", when=1797000000.0)
    assert cli.cmd_journal(["e_both_s0"]) == 0
    printed = capsys.readouterr().out
    assert "journal: e_both_s0" in printed and "hello" in printed
    assert cli.cmd_journal(["--index"]) == 0
    assert "seq=9" in capsys.readouterr().out
    assert cli.cmd_journal(["../bad"]) == 2


def test_journal_prints_non_ascii_under_a_cp1252_console(wakey_home: Path):
    """A Vietnamese note must not crash the CLI when the console is cp1252."""
    journal.append("e_both_s0", seq=1, kind="note", text="kết quả ệ, giữ nguyên")
    src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, WAKEY_HOME=str(wakey_home), PYTHONPATH=str(src),
               PYTHONIOENCODING="cp1252")
    done = subprocess.run([sys.executable, "-m", "wakey", "journal", "e_both_s0"],
                          capture_output=True, text=True, encoding="utf-8", env=env,
                          cwd=str(Path(__file__).resolve().parents[1]))
    assert done.returncode == 0, done.stderr
    assert "kết quả" in done.stdout


def test_python_and_plugin_redaction_agree():
    samples = json.loads(FIXTURE.read_text(encoding="utf-8"))["samples"]
    for sample in samples:
        assert redact(sample["text"]) == sample["expected"], sample["text"]
