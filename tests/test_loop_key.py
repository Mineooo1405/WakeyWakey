"""Loop identity, session backstop and repeated-failure detection."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from wakey import events, state, supervisor
from wakey.supervisor import loop_key_for


def test_named_job_keeps_its_name() -> None:
    assert loop_key_for("loop7", ["python", "x.py"], "D:/work") == "loop7"


def test_unnamed_job_hashes_command_and_cwd() -> None:
    first = loop_key_for("", ["python", "x.py", "1"], "D:/work")
    same = loop_key_for("", ["python", "x.py", "1"], "D:/work")
    other = loop_key_for("", ["python", "x.py", "2"], "D:/work")
    assert first == same
    assert first != other
    assert first.startswith("cmd-") and len(first) == 16


def test_repeats_counts_consecutive_identical_failures(wakey_home: Path) -> None:
    for _ in range(3):
        events.append_stream("j1", "finished", session="s", loop_key="k", status="failed",
                             label="unknown_failure", error_line="boom")
    assert events.repeats("k", "unknown_failure", "boom") == 3
    assert events.repeats("k", "other_label", "boom") == 0
    assert events.repeats("another-key", "unknown_failure", "boom") == 0
    events.append_stream("j1", "finished", session="s", loop_key="k", status="failed",
                         label="unknown_failure", error_line="different")
    assert events.repeats("k", "unknown_failure", "boom") == 0


def test_stream_adds_the_repeat_line_and_field(wakey_home: Path, tmp_path: Path) -> None:
    events.append_stream("prev", "finished", session="s", loop_key="k", status="failed",
                         label="unknown_failure", error_line="boom")
    directory = state.make_job_dir()
    spec = supervisor.build_spec([sys.executable, "-c", "print(1)"], "k", str(tmp_path),
                                 0.0, 0.0, mode="spawn")
    state.save_spec(directory, spec)
    state.save_meta(directory, {"id": directory.name, "name": "k", "status": "failed"})
    state.log_path(directory).write_text("boom\n", encoding="utf-8")
    supervisor._stream(directory, spec, "finished", status="failed", label="unknown_failure",
                       error_line="boom", hint="h", duration=0.1)
    last = json.loads(state.stream_path().read_text(encoding="utf-8").splitlines()[-1])
    assert last["loop_key"] == "k"
    assert last["repeat_of"] == 1
    assert "same failure as the previous 1 run(s)" in last["digest"]
