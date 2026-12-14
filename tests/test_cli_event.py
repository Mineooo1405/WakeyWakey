"""``wakey event add``: a late stream event with the shape a rule emits."""
from __future__ import annotations

import json

from wakey import cli, state


def test_event_add_appends_a_late_event_with_its_target(wakey_home):
    code = cli.main(["event", "add", "--job", "pn_k4_s1",
                     "--rule", "container_exited", "--label", "completed",
                     "--target", "workspace:D:\\workspace\\CD-QueryPredict",
                     "--project", "dense",
                     "--detail", "exit 0, 362 s, TSV",
                     "--digest", "[wakey] container_exited pn_k4_s1 exit=0 (completed)"])
    assert code == 0
    lines = state.stream_path().read_text(encoding="utf-8").splitlines()
    event = json.loads(lines[-1])
    assert event["job"] == "pn_k4_s1"
    assert event["type"] == "monitor"
    assert event["rule"] == "container_exited"
    assert event["label"] == "completed"
    assert event["target"] == "workspace:D:\\workspace\\CD-QueryPredict"
    assert event["project"] == "dense"
    assert event["late"] is True
    assert event["digest"].startswith("[wakey] container_exited pn_k4_s1")
    assert event["session"] == ""
    assert event["id"].startswith("pn_k4_s1:")


def test_event_add_needs_a_job_and_a_rule(wakey_home):
    assert cli.main(["event", "add", "--job", "j1"]) == 2
    assert cli.main(["event", "add", "--rule", "container_exited"]) == 2
    assert cli.main(["event"]) == 2


def test_the_help_lists_event_add():
    assert "event add --job" in cli.HELP
