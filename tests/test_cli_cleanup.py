"""Command-line cleanup tickets: helps stay harmless and journal note exists."""
from __future__ import annotations

import pytest

from wakey import cli


def _invoke(capsys, *argv):
    try:
        code = cli.main(list(argv))
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.mark.parametrize("group,word", [
    ("daemon", "run"), ("docker", "run"), ("hook", "stop"), ("playbook", "validate"),
])
def test_command_groups_have_help(group, word, capsys):
    code, out = _invoke(capsys, group, "--help")
    assert code == 0 and "usage:" in out and word in out


def test_jobs_and_reap_help_do_not_run_actions(monkeypatch, capsys):
    from wakey import digest as digest_mod
    from wakey import reap

    def forbidden(*args, **kwargs):
        raise AssertionError("--help ran an action")

    monkeypatch.setattr(reap, "reap_all", forbidden)
    monkeypatch.setattr(digest_mod, "render_jobs", forbidden)
    code, out = _invoke(capsys, "jobs", "--help")
    assert code == 0 and "usage: wakey jobs" in out
    code, out = _invoke(capsys, "reap", "--help")
    assert code == 0 and "usage: wakey reap" in out


def test_help_hides_rules_on_daemon_and_explains_gpu_indices(capsys):
    code, out = _invoke(capsys, "daemon", "run", "--help")
    assert code == 0 and "--rules" not in out
    code, out = _invoke(capsys, "submit", "--help")
    assert code == 0 and "--cpu-only" in out and "comma-separated indices" in out
    code, out = _invoke(capsys, "remote", "monitor", "--help")
    assert code == 0 and "required to start a monitor" in out


def test_journal_note_cli_writes_with_the_current_session(monkeypatch, capsys):
    from wakey import journal

    calls = []

    def fake_note(job, text, *, session="", seq=None):
        calls.append((job, text, session, seq))
        return {"path": "D:/WakeyWakey/example.md", "seq": 4,
                "kind": "note", "replaced": False}

    monkeypatch.setattr(journal, "note", fake_note)
    monkeypatch.setenv("DSH_SESSION_ID", "session-test")
    code, out = _invoke(capsys, "journal", "note", "job-a", "checked artefacts", "--seq", "4")
    assert code == 0
    assert calls == [("job-a", "checked artefacts", "session-test", 4)]
    assert "job: job-a seq=4 kind=note" in out
