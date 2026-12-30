"""``wakey held`` and the per-project wake policy (plugin side)."""
from __future__ import annotations

import json

import pytest

from wakey import cli, state


def test_held_lists_rows_from_plugin_state(wakey_home, capsys):
    plugin_state = state.home() / "wakey-plugin-state.json"
    plugin_state.parent.mkdir(parents=True, exist_ok=True)
    plugin_state.write_text(json.dumps({"held": {"dense": [
        {"id": "j1:1", "seq": 1, "job": "e_both_s0", "label": "completed",
         "ts": 1797216024000,
         "line": "[wakey] container_exited e_both_s0 exit=0 (completed)"},
    ]}}), encoding="utf-8")
    assert cli.main(["held", "dense"]) == 0
    out = capsys.readouterr().out
    assert "dense: 1 held success(es)" in out
    assert "e_both_s0#1 completed" in out
    assert "[wakey] container_exited e_both_s0 exit=0 (completed)" in out


def test_held_without_state_is_empty(wakey_home, capsys):
    assert cli.main(["held", "dense"]) == 0
    out = capsys.readouterr().out
    assert "dense: 0 held success(es)" in out


def test_policy_default_and_set(wakey_home, capsys):
    assert cli.main(["policy", "dense"]) == 0
    assert "successes=wake max_hold_min=30.0" in capsys.readouterr().out
    assert cli.main(["policy", "dense", "--successes", "wake", "--max-hold-min", "30"]) == 0
    capsys.readouterr()
    path = state.home() / "projects" / "dense.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"wake_policy": {"successes": "wake", "max_hold_min": 30.0}}
    assert cli.main(["policy", "dense"]) == 0
    assert "successes=wake max_hold_min=30.0" in capsys.readouterr().out


@pytest.mark.parametrize(("raw", "expected"), [
    (None, "successes=wake max_hold_min=30.0"),
    ({"max_hold_min": 45}, "successes=wake max_hold_min=45.0"),
    ({"successes": "hold", "max_hold_min": 30}, "successes=hold max_hold_min=30.0"),
    ({"successes": "wake", "max_hold_min": 30}, "successes=wake max_hold_min=30.0"),
])
def test_policy_reports_the_effective_plugin_value(wakey_home, capsys, raw, expected):
    path = state.home() / "projects" / "newproj.json"
    if raw is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"wake_policy": raw}), encoding="utf-8")
    assert cli.main(["policy", "newproj"]) == 0
    out = capsys.readouterr().out
    assert f"newproj: {expected}" in out
    if raw is None:
        assert not path.exists(), "showing the effective default must not persist it"
    elif "successes" not in raw:
        assert json.loads(path.read_text(encoding="utf-8")) == {"wake_policy": raw}


def test_policy_setting_only_max_hold_min_keeps_default_wake(wakey_home, capsys):
    assert cli.main(["policy", "dense", "--max-hold-min", "45"]) == 0
    assert "dense: successes=wake max_hold_min=45.0" in capsys.readouterr().out
    path = state.home() / "projects" / "dense.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "wake_policy": {"max_hold_min": 45.0},
    }
    assert cli.main(["policy", "dense"]) == 0
    assert "dense: successes=wake max_hold_min=45.0" in capsys.readouterr().out


def test_policy_explicit_hold_is_reported_unchanged(wakey_home, capsys):
    assert cli.main(["policy", "dense", "--successes", "hold"]) == 0
    assert "dense: successes=hold max_hold_min=30.0" in capsys.readouterr().out


def test_policy_rejects_a_non_positive_hold_min(wakey_home):
    assert cli.main(["policy", "dense", "--max-hold-min", "0"]) == 2


def test_held_and_policy_are_in_help():
    assert "held [PROJECT]" in cli.HELP
    assert "policy PROJECT" in cli.HELP
