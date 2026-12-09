"""Every real failure mode gets the right label from its log fixture."""
from pathlib import Path

import pytest

from wakey.classify import classify

FIXTURES = Path(__file__).parent / "fixtures"

CASES = [
    ("oom.log", "oom"),
    ("hf_offline.log", "hf_offline_cache_miss"),
    ("missing_file.log", "missing_file"),
    ("glob_match.log", "glob_match"),
    ("guard_reject.log", "guard_reject"),
    ("docker_gpus.log", "docker_gpus_arg"),
    ("import_error.log", "import_error"),
    ("killed.log", "killed"),
    ("nameerror.log", "exception"),
    ("unknown.log", "unknown_failure"),
]


@pytest.mark.parametrize("filename,label", CASES)
def test_fixture_label(filename: str, label: str) -> None:
    text = (FIXTURES / filename).read_text(encoding="utf-8")
    got_label, error_line, hint = classify(text, 1)
    assert got_label == label
    assert error_line, "a matching rule must surface a key line"
    assert hint


def test_success_by_exit_code() -> None:
    text = (FIXTURES / "success.log").read_text(encoding="utf-8")
    assert classify(text, 0) == ("success", "", classify(text, 0)[2])


def test_timeout_and_stall_override_text() -> None:
    text = (FIXTURES / "oom.log").read_text(encoding="utf-8")
    assert classify(text, None, "timeout")[0] == "timeout"
    assert classify(text, None, "stall")[0] == "stall"


def test_hf_beats_missing_file() -> None:
    # the HF offline traceback also contains FileNotFoundError lines; the rule order must win
    text = "FileNotFoundError: x\nOfflineModeIsEnabled: offline mode is enabled\n"
    assert classify(text, 1)[0] == "hf_offline_cache_miss"


def test_signal_exit_code_is_killed() -> None:
    assert classify("", 137)[0] == "killed"
    assert classify("", -15)[0] == "killed"


def test_unknown_when_nothing_matches() -> None:
    label, line, _hint = classify("something odd happened\n", 3)
    assert label == "unknown_failure"
    assert line == "something odd happened"


def test_bare_traceback_is_exception_not_unknown() -> None:
    # the P1 probe: a NameError with no rule of its own
    text = (FIXTURES / "nameerror.log").read_text(encoding="utf-8")
    label, line, hint = classify(text, 1)
    assert label == "exception"
    assert line == "NameError: name 'dataset_info' is not defined"
    assert "Python exception" in hint


def test_error_line_prefers_final_exception_line() -> None:
    # the matched line is the raise site; the useful line is the exception line
    text = (FIXTURES / "missing_file.log").read_text(encoding="utf-8")
    label, line, _hint = classify(text, 1)
    assert label == "missing_file"
    assert line.startswith("FileNotFoundError:")
    # with no exception line at all, the matched line survives
    label2, line2, _hint2 = classify("Killed\n", 137)
    assert label2 == "killed"
    assert line2 == "Killed"
