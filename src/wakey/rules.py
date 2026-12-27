"""Project-monitor rules: defaults, validation and loading of the JSON rules file.

The laptop uploads a JSON file to ``<wakey dir>/state/rules/<project>.json``; the
monitor reads it with ``--rules``.  Every rule can be switched off, and every rule
emits at most once per episode (re-armed when the episode ends) and at most
``cap_per_rule_per_hour`` wakes per hour.

Schema::

    {
      "project": "denseanalysis",
      "name_regex": "^proj_",
      "exclude": ["ejpark_cl"],
      "poll": 60,
      "target": "job_orchestrator",
      "cap_per_rule_per_hour": 3,
      "status_file": "/data/michael/runlogs/queue_status.tsv",
      "job_log_glob": "/data/michael/runlogs/jobs/{job}.log",
      "container_to_job": "strip the configured container prefix",
      "rules": {
        "queue_empty": {"enabled": true, "empty_min": 10},
        "stall": {"enabled": true, "stall_min": 30},
        "log_silent": {"enabled": true, "silent_min": 60},
        "watcher_dead": {"enabled": true, "pid_file": "/path/watcher.pid",
                          "process_pattern": "watcher.py",
                          "heartbeat_file": "/path/heartbeat",
                          "drained_file": "/path/watcher.drained",
                          "queue_log_file": "/path/queue.log",
                          "max_age_min": 10},
        "eta_exceeded": {"enabled": true, "expected_min": 120, "factor": 1.5},
        "early_error": {"enabled": true, "patterns": ["Traceback", "loss.*nan"]},
        "disk_low": {"enabled": true, "path": "/data", "min_free_gb": 50},
        "oom_killed": {"enabled": true},
        "restarting": {"enabled": true},
        "container_exited": {"enabled": true},
        "results_ready": {"enabled": true, "globs": ["/path/results/*.json"]}
      }
    }

Fields at the top level are optional; the monitor is started with the file and
takes ``name_regex``/``exclude``/``poll``/``target``/``project`` from it.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_PATTERNS = ["Traceback", "loss.*nan", "CUDA out of memory", "Killed"]

# One queue watcher per runlogs dir.  A project may start several (dense: main,
# es750c, wa2); discovery means a new one is covered without a config edit.
DEFAULT_WATCHER_GLOB = ""
DEFAULT_WATCHER_MAX_AGE_MIN = 1440.0

RULE_DEFAULTS: dict[str, dict[str, Any]] = {
    "queue_empty": {"enabled": True, "empty_min": 10.0},
    "stall": {"enabled": True, "stall_min": 30.0},
    "log_silent": {"enabled": False, "silent_min": 60.0},
    "watcher_dead": {"enabled": False, "pid_file": "", "process_pattern": "",
                     "heartbeat_file": "", "drained_file": "", "queue_log_file": "",
                     "max_age_min": 10.0},
    "eta_exceeded": {"enabled": False, "expected_min": 120.0, "factor": 1.5},
    "early_error": {"enabled": False, "patterns": list(DEFAULT_PATTERNS)},
    "disk_low": {"enabled": False, "path": "/", "min_free_gb": 50.0},
    "oom_killed": {"enabled": False},
    "restarting": {"enabled": False},
    "container_exited": {"enabled": True},
    "results_ready": {"enabled": False, "globs": []},
}

RULE_ORDER = tuple(RULE_DEFAULTS)

# Paths a per-watcher entry may override (v8).  ``name`` identifies the watcher.
WATCHER_KEYS = ("plan_file", "status_file", "watcher_pid_file", "heartbeat_file",
                "drained_file", "queue_log_file", "job_log_glob", "watcher_pattern")


class RulesError(ValueError):
    pass


def _as_float(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise RulesError(f"{name} must be a number, got {value!r}") from None


def normalize_rules(config: dict[str, Any]) -> dict[str, Any]:
    """Fill in defaults, validate types, and return a complete rules config.

    ``config`` with a ``rules`` map is a rules file; without it the two legacy
    top-level values (``empty_min``/``stall_min``) enable queue_empty and stall.
    ``container_exited`` is the one rule that is on by default in both spellings
    (an exit is easy to miss otherwise); a rules file can switch it off with
    ``{"enabled": false}``.
    """
    if not isinstance(config, dict):
        raise RulesError("rules config must be a JSON object")
    given = config.get("rules")
    legacy = given is None
    given = given or {}
    if not isinstance(given, dict):
        raise RulesError("'rules' must be an object")

    rules: dict[str, dict[str, Any]] = {}
    for name in RULE_ORDER:
        default = dict(RULE_DEFAULTS[name])
        entry = given.get(name)
        if entry is None:
            if name == "container_exited":
                # default on in both spellings: a project rarely wants to miss an exit
                entry = {"enabled": True}
            elif legacy and name in ("queue_empty", "stall"):
                entry = {"enabled": True}
            else:
                entry = {"enabled": False}
        if not isinstance(entry, dict):
            raise RulesError(f"rule {name} must be an object")
        merged = {**default, **entry}
        if legacy:
            # top-level empty_min/stall_min are the pre-rules-file spelling
            if name == "queue_empty" and config.get("empty_min") is not None:
                merged["empty_min"] = config.get("empty_min")
            if name == "stall" and config.get("stall_min") is not None:
                merged["stall_min"] = config.get("stall_min")
        merged["enabled"] = bool(merged.get("enabled", False))
        if name in ("queue_empty", "stall", "log_silent", "watcher_dead",
                    "eta_exceeded", "disk_low"):
            for key, value in list(merged.items()):
                if key in ("enabled", "pid_file", "process_pattern", "heartbeat_file",
                           "drained_file", "queue_log_file",
                           "path", "globs", "patterns"):
                    continue
                merged[key] = _as_float(value, f"rule {name}.{key}")
        if name == "early_error":
            patterns = merged.get("patterns") or []
            if not isinstance(patterns, list) or not all(isinstance(p, str) and p
                                                         for p in patterns):
                raise RulesError("rule early_error.patterns must be a list of strings")
        if name == "results_ready":
            globs = merged.get("globs") or []
            if not isinstance(globs, list) or not all(isinstance(g, str) and g
                                                      for g in globs):
                raise RulesError("rule results_ready.globs must be a list of strings")
        rules[name] = merged

    out: dict[str, Any] = {
        "name_regex": str(config.get("name_regex") or ""),
        "exclude": [str(item) for item in (config.get("exclude") or [])],
        "poll": _as_float(config.get("poll", 60.0), "poll"),
        "target": str(config.get("target") or ""),
        "project": str(config.get("project") or ""),
        "wake_cap_per_hour": int(config.get("wake_cap_per_hour") or 6),
        "cap_per_rule_per_hour": _as_float(config.get("cap_per_rule_per_hour", 3), "cap"),
        # Families travel with the rules so an adopted container can be mapped
        # to the same expected wall time as a submitted job.
        "families": dict(config.get("families") or {}),
        "family_match": [dict(entry) for entry in (config.get("family_match") or [])],
        "default_family": str(config.get("default_family") or ""),
        "rules": rules,
    }
    # Optional read-only project sources, for exits whose container is gone.
    # Accepted at the top level or inside a "status" object.
    status_cfg = config.get("status") if isinstance(config.get("status"), dict) else {}

    def _source_text(key: str) -> str:
        value = config.get(key, status_cfg.get(key))
        if value is None and isinstance(config.get("rules"), dict):
            # a caller may hand over the whole monitor config instead of its rules map
            value = config["rules"].get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise RulesError(f"{key} must be a string")
        return value.strip()

    out["status_file"] = _source_text("status_file")
    out["job_log_glob"] = _source_text("job_log_glob")
    out["container_to_job"] = _source_text("container_to_job")
    # One queue watcher per project used to be enough; a project may run several
    # (dense: main + es750c, v8).  Each entry overrides the flat key of the same
    # name for that watcher only.
    raw_watchers = config.get("watchers")
    if raw_watchers is None and isinstance(config.get("rules"), dict):
        # a caller may hand over the whole monitor config instead of its rules map
        raw_watchers = config["rules"].get("watchers")
    watchers: list[dict[str, str]] = []
    if raw_watchers is not None:
        if not isinstance(raw_watchers, list):
            raise RulesError("watchers must be a list of objects")
        seen: set[str] = set()
        for index, item in enumerate(raw_watchers):
            if not isinstance(item, dict):
                raise RulesError(f"watchers[{index}] must be an object")
            name = str(item.get("name") or f"watcher{index}").strip()
            if not name:
                raise RulesError(f"watchers[{index}].name is empty")
            if name in seen:
                raise RulesError(f"watchers names must be unique: {name!r}")
            seen.add(name)
            entry = {"name": name}
            for key in WATCHER_KEYS:
                value = item.get(key)
                if value is None:
                    continue
                if not isinstance(value, str):
                    raise RulesError(f"watchers[{index}].{key} must be a string")
                entry[key] = value.strip()
            watchers.append(entry)
    out["watchers"] = watchers

    def _discovery_text(key: str) -> str:
        value = config.get(key)
        if value is None and isinstance(config.get("rules"), dict):
            value = config["rules"].get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise RulesError(f"{key} must be a string")
        return value.strip()

    out["watcher_glob"] = _discovery_text("watcher_glob")
    age = config.get("watcher_max_age_min")
    if age is None and isinstance(config.get("rules"), dict):
        age = config["rules"].get("watcher_max_age_min")
    if age is None:
        age = DEFAULT_WATCHER_MAX_AGE_MIN
    out["watcher_max_age_min"] = _as_float(age, "watcher_max_age_min")
    if legacy:
        out["name_regex"] = str(config.get("name_regex") or "")
    return out


def load_rules_file(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise RulesError(f"cannot read rules file {path}: {err}") from err
    except ValueError as err:
        raise RulesError(f"rules file {path} is not valid JSON: {err}") from err
    return normalize_rules(raw)


def enabled_rule(config: dict[str, Any], name: str) -> dict[str, Any] | None:
    entry = (config.get("rules") or {}).get(name)
    if not entry or not entry.get("enabled"):
        return None
    return entry


def rules_summary(config: dict[str, Any]) -> str:
    return ", ".join(name for name in RULE_ORDER if enabled_rule(config, name))


def _main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("show", "validate"):
        print("usage: python -m wakey.rules <show|validate> <path>", file=sys.stderr)
        return 2
    try:
        config = load_rules_file(argv[2])
    except RulesError as err:
        print(f"rules: {err}", file=sys.stderr)
        return 1
    print(json.dumps(config, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
