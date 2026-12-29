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
    assert long_row["text"].endswith(" …")
    assert len(long_row["text"]) == journal.MAX_NOTE + 2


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


# -- a note for a job the batch file no longer holds ------------------------

def _event(job: str, job_name: str = "", **fields) -> dict:
    from wakey import events
    return events.append_stream(job, "monitor", job_name=job_name, **fields)


def test_note_accepts_a_remote_job_from_the_event_log(wakey_home: Path):
    """A remote container has no laptop job dir: its event line is its fingerprint."""
    _event("m20261214-113013-8426", "q256_romqa_1e4_005_s1", rule="container_exited",
           label="completed", project="dense", containers=["da_q256_romqa_1e4_005_s1"])
    row = journal.note("q256_romqa_1e4_005_s1", "dev 0.705331, test 0.705854; in the table",
                       when=1797000000.0)
    assert row["kind"] == "note" and row["path"].endswith("q256_romqa_1e4_005_s1.md")
    text = Path(row["path"]).read_text(encoding="utf-8")
    assert "rule=container_exited" in text and "label=completed" in text
    assert "kind=note" in text


@pytest.mark.parametrize("rule", ["log_silent", "progress_check"])
def test_note_accepts_a_per_job_monitor_wake_with_its_job_name(wakey_home: Path,
                                                                rule: str):
    """M07/progress_check: the event and its note belong to the project job."""
    from wakey import events

    name = "smoke_or_probe"
    events.append_stream("d20261229-022724-2ff0", "monitor", job=name, job_name=name,
                         rule=rule, label=rule, project="mock",
                         containers=["mock_smoke_or_probe"])
    row = journal.note(name, "handled under its own job name", when=1798500000.0)
    assert row["kind"] == "note" and row["path"].endswith(f"{name}.md")
    text = Path(row["path"]).read_text(encoding="utf-8")
    assert f"rule={rule}" in text and "handled under its own job name" in text
    assert not journal.job_path("d20261229-022724-2ff0").exists()


def test_note_survives_a_newer_pending_batch(wakey_home: Path):
    """#131 overwrites the pending file of #129: the event log still names the job."""
    _event("m20261214-113013-8426", "q256_romqa_3e4_002_s1", rule="container_exited",
           label="completed", project="dense")
    _pending("session-a", {"d20261214-113013-8426": {"seq": 131, "rule": "queue_empty",
                                                    "label": "queue_empty"}})
    assert journal.pending_jobs("session-a") == {"d20261214-113013-8426": {
        "seq": 131, "rule": "queue_empty", "label": "queue_empty"}}
    row = journal.note("q256_romqa_3e4_002_s1", "exit 0, 335 s, in the table",
                       session="session-a", when=1797000000.0)
    assert row["kind"] == "note" and "seq=" in Path(row["path"]).read_text(encoding="utf-8")


def test_note_for_a_jobless_event_writes_the_project_entry(wakey_home: Path):
    _event("d20261214-113013-8426", rule="queue_empty", label="queue_empty",
           project="dense", target="workspace:D:\\workspace\\CD-QueryPredict")
    row = journal.note("d20261214-113013-8426", "queue empty, nothing queued", when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"
    text = Path(row["path"]).read_text(encoding="utf-8")
    assert "rule=queue_empty" in text and "nothing queued" in text
    index = journal.index_path().read_text(encoding="utf-8")
    assert "_project-dense" in index and "kind=note" in index
    assert "_project-dense" in journal.known_jobs()


def test_a_batched_jobless_event_still_writes_the_project_entry(wakey_home: Path):
    """The wake that delivered a queue_empty puts the daemon id in the batch."""
    _event("d20261214-113013-8426", rule="queue_empty", label="queue_empty",
           project="dense", target="workspace:D:\\workspace\\CD-QueryPredict")
    _pending("session-a", {"d20261214-113013-8426": {"seq": 131, "rule": "queue_empty",
                                                    "label": "queue_empty"}})
    row = journal.note("d20261214-113013-8426", "queue empty, nothing queued",
                       session="session-a", when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"
    assert not journal.job_path("d20261214-113013-8426").exists()
    assert "rule=queue_empty" in Path(row["path"]).read_text(encoding="utf-8")


def test_a_pending_entry_marked_jobless_still_writes_the_project_entry(wakey_home: Path):
    """The plugin marks a queue_empty entry jobless and carries its project name."""
    _pending("session-a", {"d20261214-125047-5beb": {
        "seq": 132, "rule": "queue_empty", "label": "queue_empty",
        "jobless": True, "project": "dense"}})
    row = journal.note("d20261214-125047-5beb", "queue empty, nothing queued",
                       session="session-a", when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"
    assert not journal.job_path("d20261214-125047-5beb").exists()


def test_note_still_refuses_an_unknown_job(wakey_home: Path):
    _event("m20261214-113013-8426", "q256_romqa_1e4_005_s1", project="dense")
    with pytest.raises(journal.JournalError) as err:
        journal.note("q256_romqa_does_not_exist", "typo")
    assert "not in the event log" in str(err.value)


def test_auto_text_is_cut_at_a_word_boundary(wakey_home: Path):
    long_text = " ".join(f"word{index}" for index in range(800))
    row = journal.auto("e_both_s0", 7, long_text, when=1797000000.0)
    body = row["text"]
    assert len(body) <= journal.MAX_AUTO + 2
    assert body.endswith(" …")
    assert body[:-2].rstrip().rsplit(" ", 1)[-1].startswith("word")
    assert "wor …" not in body


def test_note_from_a_remote_wake_replaces_its_auto_entry(wakey_home: Path):
    event = _event("m20261214-113013-8426", "q256_romqa_1e4_005_s2",
                   rule="container_exited", label="completed", project="dense")
    journal.auto("q256_romqa_1e4_005_s2", event["seq"], "auto body", when=1797000000.0,
                 rule="container_exited", label="completed")
    row = journal.note("q256_romqa_1e4_005_s2", "real note", when=1797000001.0)
    assert row["replaced"] is True
    text = Path(row["path"]).read_text(encoding="utf-8")
    assert "real note" in text and "auto body" not in text


def test_note_accepts_a_job_the_caller_vouches_for(wakey_home: Path):
    """``pn_k4_s1`` has a queue row but no wake and no local job dir."""
    with pytest.raises(journal.JournalError) as err:
        journal.note("pn_k4_s1", "exit 0, 362 s, closed from the status row")
    assert "wakey does not know it" in str(err.value)
    row = journal.note("pn_k4_s1", "exit 0, 362 s, closed from the status row",
                       extra_known={"pn_k4_s1"}, when=1797000002.0)
    assert row["kind"] == "note"
    assert Path(row["path"]).name == "pn_k4_s1.md"
    assert "exit 0, 362 s" in Path(row["path"]).read_text(encoding="utf-8")


def test_unknown_jobs_are_still_rejected_with_extra_known(wakey_home: Path):
    with pytest.raises(journal.JournalError):
        journal.note("pn_k4_typo", "text", extra_known={"pn_k4_s1"})


def test_note_accepts_the_rule_name_of_a_jobless_event(wakey_home: Path):
    """#285: the agent passed job='queue_empty'; the daemon id was in the pending batch."""
    _event("d20261216-025537-eace", rule="queue_empty", label="queue_empty",
           project="dense")
    _pending("session-a", {"d20261216-025537-eace": {
        "seq": 287, "rule": "queue_empty", "label": "queue_empty",
        "jobless": True, "project": "dense", "steered": False}})
    row = journal.note("queue_empty", "queue empty, nothing queued",
                       session="session-a", seq=287, when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"
    assert "queue_empty" in Path(row["path"]).read_text(encoding="utf-8")
    assert not journal.job_path("d20261216-025537-eace").exists()


def test_note_accepts_a_jobless_rule_name_from_the_event_log(wakey_home: Path):
    """The pending batch moved on to a newer wake; the event log still names the rule."""
    _event("d20261216-025537-eace", rule="queue_empty", label="queue_empty",
           project="dense")
    _pending("session-a", {"d20261216-025537-eace": {
        "seq": 287, "rule": "queue_empty", "label": "queue_empty",
        "jobless": True, "project": "dense"}})
    row = journal.note("queue_empty", "drained, nothing queued", session="session-a",
                       when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"


def test_note_accepts_a_held_release_project_entry(wakey_home: Path):
    """A held-release wake is job-less: the pending entry carries _project-<name>."""
    _pending("session-a", {"_project-dense": {
        "seq": 0, "rule": "held", "label": "held", "jobless": True,
        "project": "dense"}})
    row = journal.note("held", "three successes released", session="session-a",
                       when=1797000000.0)
    assert row["path"].endswith("_project-dense.md") and row["kind"] == "note"
