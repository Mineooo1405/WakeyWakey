"""Rules file: defaults, validation, loading, and one-wake-per-episode helpers."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from wakey import rules


def test_legacy_config_enables_queue_empty_stall_and_container_exited() -> None:
    config = rules.normalize_rules({"name_regex": "^da_", "empty_min": 5, "stall_min": 20,
                                    "poll": 30, "target": "da", "project": "dense"})
    assert config["rules"]["queue_empty"]["enabled"] is True
    assert config["rules"]["queue_empty"]["empty_min"] == 5.0
    assert config["rules"]["stall"]["enabled"] is True
    assert config["rules"]["stall"]["stall_min"] == 20.0
    assert config["rules"]["early_error"]["enabled"] is False
    assert rules.rules_summary(config) == "queue_empty, stall, container_exited"


def test_every_rule_can_be_switched_off_and_defaults_fill_in() -> None:
    config = rules.normalize_rules({"project": "p", "rules": {
        "early_error": {"enabled": True},
        "watcher_dead": {"enabled": True, "pid_file": "/x/w.pid", "max_age_min": 3},
    }})
    assert config["rules"]["early_error"]["patterns"] == rules.DEFAULT_PATTERNS
    assert config["rules"]["watcher_dead"]["max_age_min"] == 3.0
    assert config["rules"]["queue_empty"]["enabled"] is False, "rules file disables by default"
    assert rules.enabled_rule(config, "early_error") is not None
    assert rules.enabled_rule(config, "queue_empty") is None
    assert rules.rules_summary(config) == "watcher_dead, early_error, container_exited"


def test_container_exited_is_the_only_rule_on_by_default() -> None:
    config = rules.normalize_rules({"project": "p", "rules": {}})
    assert rules.enabled_rule(config, "container_exited") is not None
    assert rules.enabled_rule(config, "queue_empty") is None
    off = rules.normalize_rules({"project": "p", "rules": {
        "container_exited": {"enabled": False}}})
    assert rules.enabled_rule(off, "container_exited") is None


def test_cap_per_rule_default_and_validation() -> None:
    config = rules.normalize_rules({"rules": {}})
    assert config["cap_per_rule_per_hour"] == 3.0
    with pytest.raises(rules.RulesError):
        rules.normalize_rules({"cap_per_rule_per_hour": "many", "rules": {}})
    with pytest.raises(rules.RulesError):
        rules.normalize_rules({"rules": {"early_error": {"patterns": ["ok", 3]}}})


def test_load_rules_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "dense.json"
    path.write_text(json.dumps({"project": "dense", "target": "da",
                                "name_regex": "^da_", "poll": 15,
                                "rules": {"stall": {"enabled": True, "stall_min": 10}}}),
                    encoding="utf-8")
    config = rules.load_rules_file(path)
    assert config["project"] == "dense"
    assert config["rules"]["stall"]["stall_min"] == 10.0
    assert rules.enabled_rule(config, "queue_empty") is None


def test_load_rules_file_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(rules.RulesError, match="not valid JSON"):
        rules.load_rules_file(bad)
    with pytest.raises(rules.RulesError, match="cannot read"):
        rules.load_rules_file(tmp_path / "missing.json")
    listed = tmp_path / "list.json"
    listed.write_text("[]", encoding="utf-8")
    with pytest.raises(rules.RulesError, match="object"):
        rules.load_rules_file(listed)
