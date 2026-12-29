"""Per-project configuration: ``wakey.project.json`` (version 2).

One file per project, committed in the project repo, read by every wakey
command.  The server never reads the laptop copy: ``wakey submit`` uploads a
validated copy to ``<wakey dir>/state/projects/<project>.json`` (phase 2) and
the daemon reads only that.

This module is pure: no ssh, no docker, no filesystem writes except
:func:`save`.  Probing a remote (owner, data dir, images, GPU ids) lives in
:mod:`wakey.project_probe`; preflight and argv building live in
:mod:`wakey.preflight`.

Naming is a per-project input, never derived: ``container.prefix`` (for example
``proj_``) is configured, and a job's container is ``<prefix><job>``.  Old
container names (the legacy names) are listed in ``container.legacy_patterns`` and are
watched only — never launched, never stopped.  ``wakey project set
container.prefix NEW`` moves the previous prefix into ``legacy_patterns``.

Timeouts and disk are per job family (``families``), because one number cannot
cover a 30-minute evaluation and a 57-hour training run.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any

from wakey import checkpoint

FILE_NAME = "wakey.project.json"
VERSION = 2
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
JOB_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,30}[_-]$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CPUS_RE = re.compile(r"^[1-9][0-9]{0,2}(\.5)?$")
MEMORY_RE = re.compile(r"^[1-9][0-9]{0,5}[mg]$", re.I)
IMAGE_ID_RE = re.compile(r"^(sha256:)?[0-9a-f]{12,64}$")
MODES = ("shadow", "smoke", "owner")
PULL_MODES = ("never",)
DEFAULT_MIGRATION = {"status_file": "", "watcher_pid_file": "", "mode": "shadow",
                     "cron_contains": "", "plan_file": "",
                     "heartbeat_file": "", "drained_file": "", "queue_log_file": "",
                     "watcher_pattern": "", "job_log_glob": ""}
DEFAULT_FAMILY = {"timeout_min": 60, "output_gb": 5.0}
MONITOR_POLL = 60.0
MONITOR_CAP = 3
WATCHER_MAX_AGE_MIN = 30.0


class ProjectError(ValueError):
    """A project file is invalid; the message names the field and the rule."""


def _as_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ProjectError(f"{name} must be a string, got {type(value).__name__}")
    return value.strip()


def _as_int(value: Any, name: str, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProjectError(f"{name} must be an integer, got {value!r}")
    if not low <= value <= high:
        raise ProjectError(f"{name} must be {low}..{high}, got {value}")
    return value


def _as_number(value: Any, name: str, *, low: float = 0.0, high: float = 1e9) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProjectError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not low <= number <= high:
        raise ProjectError(f"{name} must be {low}..{high}, got {value}")
    return number


def _abs_posix(value: str, name: str) -> str:
    if not value.startswith("/"):
        raise ProjectError(f"{name} must be an absolute server path, got {value!r}")
    if ".." in value.split("/"):
        raise ProjectError(f"{name} must not contain '..': {value!r}")
    return value.rstrip("/") or "/"


def _str_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ProjectError(f"{name} must be a list of non-empty strings")
    return [item.strip() for item in value]


def _parse_mounts(raw: Any, name: str) -> list[dict[str, str]]:
    """``["/host:/container", {"host": .., "target": ..}]`` -> normalized list."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProjectError(f"mounts.{name} must be a list")
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            host, _, target = item.partition(":")
            target = target or host
        elif isinstance(item, dict):
            host = str(item.get("host") or "")
            target = str(item.get("target") or host)
        else:
            raise ProjectError(f"mounts.{name}: entries must be strings or objects")
        _abs_posix(host, f"mounts.{name}")
        _abs_posix(target, f"mounts.{name}")
        if target == "/":
            raise ProjectError("mounting / is never allowed; name the paths the job needs")
        out.append({"host": posixpath.normpath(host), "target": posixpath.normpath(target),
                    "mode": name})
    return out


def _parse_family(name: str, raw: Any) -> dict[str, Any]:
    if not PROJECT_RE.match(name):
        raise ProjectError(f"families: name {name!r} must match {PROJECT_RE.pattern}")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ProjectError(f"families.{name} must be an object")
    family = {
        "timeout_min": _as_int(raw.get("timeout_min", DEFAULT_FAMILY["timeout_min"]),
                               f"families.{name}.timeout_min", low=1, high=10080),
        "output_gb": _as_number(raw.get("output_gb", DEFAULT_FAMILY["output_gb"]),
                                f"families.{name}.output_gb", low=0.0, high=100000.0),
        # One job per family at a time by default: a smoke family never runs its
        # containers side by side, and CPU-only jobs are bounded here rather
        # than by gpus.max_concurrent.
        "max_concurrent": _as_int(raw.get("max_concurrent", 1),
                                  f"families.{name}.max_concurrent", low=1, high=64),
        # The wake is a progress check, not a model checkpoint.  Read the old
        # field for existing project files and expose both names in memory.
        "progress_check_at": _as_number(
            raw.get("progress_check_at", raw.get("checkpoint_at", 0.25)),
            f"families.{name}.progress_check_at", low=0.0, high=1.0),
    }
    # 0 means "no checkpoint for this family": jobs that print no progress lines
    # (pure encode/rank/BEIR passes) have no percent to wake at, and the clock
    # fallback would only duplicate container_exited.
    if not 0.0 <= float(family["progress_check_at"]) <= 1.0:
        raise ProjectError(
            f"families.{name}.progress_check_at must be 0 (off) or in (0, 1]")
    family["checkpoint_at"] = family["progress_check_at"]
    expect_min = raw.get("expect_min")
    if expect_min is not None:
        family["expect_min"] = _as_number(expect_min, f"families.{name}.expect_min",
                                          low=0.0, high=10080.0)
    image = raw.get("image")
    if image is not None:
        family["image"] = _as_str(image, f"families.{name}.image")
    # mid-job checkpoint inputs: the log line the job prints and its step total
    progress = raw.get("progress_regex")
    if progress is not None:
        text = _as_str(progress, f"families.{name}.progress_regex")
        if text:
            try:
                checkpoint.compile_progress(text)
            except checkpoint.CheckpointError as exc:
                raise ProjectError(f"families.{name}.progress_regex: {exc}") from exc
            family["progress_regex"] = text
    total = raw.get("total_steps")
    if total is not None:
        family["total_steps"] = _as_int(total, f"families.{name}.total_steps",
                                        low=1, high=10_000_000)
    return family


def _parse_permissions(raw: Any) -> dict[str, bool]:
    """Project-agent capabilities.  Only queue submission is gated today."""
    if raw is None:
        return {"submit": True}
    if not isinstance(raw, dict):
        raise ProjectError("permissions must be an object with submit (true or false)")
    unknown = sorted(set(raw) - {"submit"})
    if unknown:
        raise ProjectError(f"permissions has unknown field(s): {', '.join(unknown)}")
    submit = raw.get("submit", True)
    if not isinstance(submit, bool):
        raise ProjectError("permissions.submit must be true or false")
    return {"submit": submit}


def submit_allowed(config: dict[str, Any]) -> bool:
    """Whether this project may accept jobs.  Absent section keeps the old default."""
    raw = config.get("permissions")
    if raw is None:
        return True
    if not isinstance(raw, dict):
        return False
    return raw.get("submit", True) is True


def normalize(config: Any) -> dict[str, Any]:
    """Validate one project file and fill in every default."""
    if not isinstance(config, dict):
        raise ProjectError("project file must be a JSON object")
    version = config.get("version", VERSION)
    if version != VERSION:
        raise ProjectError(
            f"unsupported project version {version!r}: this build reads version {VERSION}; "
            "regenerate the file with `wakey project init --container-prefix PREFIX`")
    project = _as_str(config.get("project") or "", "project")
    if not PROJECT_RE.match(project):
        raise ProjectError(f"project must match {PROJECT_RE.pattern}, got {project!r}")
    owner = _as_str(config.get("owner") or "", "owner") or "michael"
    if not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", owner):
        raise ProjectError(f"owner must be a login name, got {owner!r}")

    out: dict[str, Any] = {
        "version": VERSION,
        "project": project,
        "owner": owner,
        "repo": _as_str(config.get("repo") or "", "repo"),
        "remote": _as_str(config.get("remote") or "", "remote"),
        "target": _as_str(config.get("target") or "", "target"),
        # Existing operator configs predate this gate and remain unchanged in
        # meaning (submit allowed).  A self-service bootstrap must set it to
        # false explicitly; queue admission and the daemon both enforce it.
        "permissions": _parse_permissions(config.get("permissions")),
    }

    data_root = _abs_posix(_as_str(config.get("data_root") or "", "data_root"), "data_root")
    out["data_root"] = data_root
    workdir = _as_str(config.get("workdir") or "", "workdir")
    if not workdir:
        base = os.path.basename(out["repo"].replace("\\", "/").rstrip("/")) if out["repo"] else ""
        workdir = f"{data_root}/{base}" if base else data_root
    out["workdir"] = _abs_posix(workdir, "workdir")

    container = config.get("container") or {}
    if not isinstance(container, dict):
        raise ProjectError("container must be an object with prefix and legacy_patterns")
    prefix = _as_str(container.get("prefix") or "", "container.prefix")
    if not prefix:
        raise ProjectError(
            'container.prefix is required: name containers per project, e.g. "proj_" '
            "(wakey project set container.prefix proj_)")
    if not PREFIX_RE.match(prefix):
        raise ProjectError(
            f"container.prefix must match {PREFIX_RE.pattern} (lowercase, ends with _ or -), "
            f"got {prefix!r}")
    legacy = _str_list(container.get("legacy_patterns"), "container.legacy_patterns")
    own = "^" + re.escape(prefix) + r"(?P<job>[A-Za-z0-9_.-]+)$"
    patterns: list[str] = []
    for pattern in legacy:
        try:
            compiled = re.compile(pattern)
        except re.error as err:
            raise ProjectError(f"container.legacy_patterns: bad regex {pattern!r}: {err}") from None
        if "job" not in compiled.groupindex:
            raise ProjectError(f"container.legacy_patterns: {pattern!r} needs a (?P<job>...) group")
        if pattern == own:
            raise ProjectError("container.legacy_patterns must not repeat container.prefix")
        patterns.append(pattern)
    out["container"] = {"prefix": prefix, "legacy_patterns": patterns}

    mounts = config.get("mounts") or {}
    if not isinstance(mounts, dict):
        raise ProjectError("mounts must be an object with ro, rw and rw_by_family")
    ro = _parse_mounts(mounts.get("ro"), "ro")
    rw = _parse_mounts(mounts.get("rw"), "rw")
    rw_by_family_raw = mounts.get("rw_by_family") or {}
    if not isinstance(rw_by_family_raw, dict):
        raise ProjectError("mounts.rw_by_family must be an object of family: [mount, ...]")
    rw_by_family = {str(name): _parse_mounts(value, f"rw_by_family.{name}")
                    for name, value in rw_by_family_raw.items()}
    if not out["permissions"]["submit"]:
        # A new observer-only project has nothing to launch or mount yet.  Its
        # first lab config is deliberately valid without a mount or an image;
        # both become mandatory again as soon as the operator grants submit.
        pass
    elif not ro and not rw and not rw_by_family:
        raise ProjectError(
            "mounts.ro must declare at least one host:target pair; the queue never mounts "
            "data_root as a whole (it contains the wakey dir)")
    for spec in ro + rw + [item for items in rw_by_family.values() for item in items]:
        if spec["host"] == data_root:
            raise ProjectError(
                f"mount {spec['host']} is data_root itself; mount the directories the job needs "
                "(data_root contains the wakey dir)")
        if not _under(spec["host"], data_root):
            raise ProjectError(
                f"mount host {spec['host']} is outside data_root {data_root}")
        if ".." in spec["target"].split("/"):
            raise ProjectError(f"mount target must not contain '..': {spec['target']!r}")
    # Two mounts on one container path make docker refuse the job ("Duplicate
    # mount point"), so every *effective* set must be checked: the ro list plus
    # the family's rw override, with the ro entry the override replaces removed.
    for family_name in [None, *sorted(rw_by_family)]:
        specs = _effective_mounts({"mounts": {"ro": ro, "rw": rw,
                                              "rw_by_family": rw_by_family}}, family_name)
        seen: dict[str, str] = {}
        for spec in specs:
            if spec["target"] in seen:
                raise ProjectError(
                    "two mounts share the container path "
                    f"{spec['target']} ({seen[spec['target']]} and {spec['host']})"
                    + (f" for family {family_name}" if family_name else ""))
            seen[spec["target"]] = spec["host"]
    if out["permissions"]["submit"] and not any(
            _under(out["workdir"], spec["target"]) for spec in ro + rw):
        raise ProjectError(
            f"workdir {out['workdir']} is not visible through any mount; "
            "add a mount whose target contains it")
    out["mounts"] = {"ro": ro, "rw": rw, "rw_by_family": rw_by_family}

    resources_raw = config.get("resources") or {}
    if not isinstance(resources_raw, dict):
        raise ProjectError("resources must be an object")
    resources: dict[str, str] = {}
    if "cpus" in resources_raw:
        cpus = str(resources_raw["cpus"])
        if not CPUS_RE.match(cpus):
            raise ProjectError(f"resources.cpus must look like 6 or 3.5, got {cpus!r}")
        resources["cpus"] = cpus
    for name in ("memory", "shm"):
        if name not in resources_raw:
            continue
        value = str(resources_raw[name]).lower()
        if not MEMORY_RE.match(value):
            raise ProjectError(f"resources.{name} must look like 48g or 512m, got {value!r}")
        resources[name] = value
    if "memory" in resources and "shm" in resources:
        factor = lambda text: int(text[:-1]) * (1024 if text.endswith("g") else 1)  # noqa: E731
        if factor(resources["shm"]) > factor(resources["memory"]):
            raise ProjectError("resources.shm must not exceed resources.memory")
    out["resources"] = resources

    gpus = config.get("gpus") or {}
    if not isinstance(gpus, dict):
        raise ProjectError("gpus must be an object")
    out["gpus"] = {
        "allowed": _as_int_list(gpus.get("allowed", []), "gpus.allowed", required=False),
        "min_free_mib": _as_int(gpus.get("min_free_mib", 20000), "gpus.min_free_mib",
                                low=0, high=1_000_000),
        "free_polls": _as_int(gpus.get("free_polls", 2), "gpus.free_polls", low=1, high=10),
        "max_concurrent": _as_int(gpus.get("max_concurrent", 0), "gpus.max_concurrent",
                                  low=0, high=64),
    }

    families_raw = config.get("families")
    if families_raw is None:
        families_raw = {}
    if not isinstance(families_raw, dict):
        raise ProjectError("families must be an object of family: {timeout_min, output_gb}")
    if "families" in config and not families_raw:
        raise ProjectError("families must be a non-empty object of family: "
                           "{timeout_min, output_gb}")
    families = {str(name): _parse_family(str(name), value)
                for name, value in families_raw.items()}
    if "default_family" in config and config["default_family"] not in (None, ""):
        default_family = _as_str(config["default_family"], "default_family")
        if default_family not in families:
            raise ProjectError(
                f"default_family {default_family!r} names no family: "
                + (", ".join(sorted(families)) or "no families configured"))
    else:
        default_family = "default"
        if default_family not in families:
            families[default_family] = _parse_family(default_family, None)
    out["families"] = families
    out["default_family"] = default_family

    # Which family a job discovered on the server belongs to.  A watcher-launched
    # job has no submit record, so the family comes from its name; the first
    # matching pattern wins and anything unmatched falls back to the default.
    match_raw = config.get("family_match", [])
    if match_raw is None:
        match_raw = []
    if not isinstance(match_raw, list):
        raise ProjectError("family_match must be a list of {pattern, family}")
    family_match: list[dict[str, str]] = []
    for index, item in enumerate(match_raw):
        if not isinstance(item, dict):
            raise ProjectError(f"family_match[{index}] must be an object")
        pattern = _as_str(item.get("pattern"), f"family_match[{index}].pattern")
        family = _as_str(item.get("family"), f"family_match[{index}].family")
        if family not in families:
            raise ProjectError(
                f"family_match[{index}].family {family!r} names no family: "
                + (", ".join(sorted(families)) or "no families configured"))
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ProjectError(f"family_match[{index}].pattern: {exc}") from exc
        family_match.append({"pattern": pattern, "family": family})
    out["family_match"] = family_match

    images = config.get("images") or {}
    if not isinstance(images, dict):
        raise ProjectError("images must be an object")
    allow = _str_list(images.get("allow"), "images.allow")
    if not allow and out["permissions"]["submit"]:
        raise ProjectError("images.allow must list at least one image already on the server")
    for image in allow:
        if not IMAGE_ID_RE.match(image):
            raise ProjectError(
                f"images.allow entry {image!r} is not an image ID; pin the digest "
                "(sha256:… or the 12-hex short id), never a tag")
    for name, family in families.items():
        image = family.get("image")
        if image is not None and image not in allow:
            raise ProjectError(f"families.{name}.image {image} is not in images.allow")
    pull = str(images.get("pull", "never"))
    if pull not in PULL_MODES:
        raise ProjectError(f"images.pull must be one of {', '.join(PULL_MODES)}")
    out["images"] = {"allow": allow, "pull": pull}

    out["inputs"] = _str_list(config.get("inputs"), "inputs")
    out["outputs"] = _str_list(config.get("outputs"), "outputs")
    out["caches"] = [_abs_posix(item, "caches") for item in _str_list(config.get("caches"), "caches")]
    for pattern in out["inputs"]:
        if pattern.startswith("/"):
            _abs_posix(pattern, "inputs")
    for item in out["outputs"]:
        if item.startswith("/"):
            _abs_posix(item, "outputs")

    disk = config.get("disk") or {}
    if not isinstance(disk, dict):
        raise ProjectError("disk must be an object with min_free_gb and headroom")
    out["disk"] = {
        "min_free_gb": _as_number(disk.get("min_free_gb", config.get("min_free_gb", 50)),
                                  "disk.min_free_gb", low=0.0, high=1_000_000.0),
        "headroom": _as_number(disk.get("headroom", 1.5), "disk.headroom", low=1.0, high=10.0),
    }

    env = config.get("env") or {}
    if not isinstance(env, dict):
        raise ProjectError("env must be an object of KEY: value")
    # Values live in the server copy of this file only; the laptop environment is
    # never read and a submitted job can never override them.
    out["env"] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            raise ProjectError(f"invalid env key {key!r}")
        if not isinstance(value, str):
            raise ProjectError(f"env.{key} must be a string")
        out["env"][key] = value
    whitelist = _str_list(config.get("env_whitelist"), "env_whitelist")
    unknown = [key for key in out["env"] if whitelist and key not in whitelist]
    if unknown:
        raise ProjectError(f"env keys not in env_whitelist: {', '.join(sorted(unknown))}")
    out["env_whitelist"] = sorted(whitelist or list(out["env"]))

    rules = config.get("rules") or {}
    if not isinstance(rules, dict):
        raise ProjectError("rules must be an object")
    out["rules"] = rules

    wake = config.get("wake") or {}
    if not isinstance(wake, dict):
        raise ProjectError("wake must be an object")
    out["wake"] = {"cap_per_hour": _as_int(wake.get("cap_per_hour", 6), "wake.cap_per_hour",
                                           low=1, high=100)}

    plans = config.get("plans") or {}
    if not isinstance(plans, dict):
        raise ProjectError("plans must be an object of family: approval")
    out["plans"] = {str(name): _parse_plan(str(name), value) for name, value in plans.items()}
    for name in out["plans"]:
        if name not in families:
            raise ProjectError(f"plans.{name} names no family")

    # This section names external watcher files; accept the original key too.
    migration = config.get("external_watcher")
    if migration is None:
        migration = config.get("migration") or {}
    if not isinstance(migration, dict):
        raise ProjectError("external_watcher (formerly migration) must be an object")
    mode = str(migration.get("mode", "shadow"))
    if mode not in MODES:
        raise ProjectError(f"migration.mode must be one of {', '.join(MODES)}")
    out["migration"] = {
        "mode": mode,
        "status_file": _as_posix_or_empty(migration.get("status_file") or "",
                                          "migration.status_file"),
        "plan_file": _as_posix_or_empty(migration.get("plan_file") or "", "migration.plan_file"),
        "watcher_pid_file": _as_posix_or_empty(migration.get("watcher_pid_file") or "",
                                               "migration.watcher_pid_file"),
        "heartbeat_file": _as_posix_or_empty(migration.get("heartbeat_file") or "",
                                             "migration.heartbeat_file"),
        "drained_file": _as_posix_or_empty(migration.get("drained_file") or "",
                                           "migration.drained_file"),
        "queue_log_file": _as_posix_or_empty(migration.get("queue_log_file") or "",
                                             "migration.queue_log_file"),
        "job_log_glob": _as_posix_or_empty(migration.get("job_log_glob") or "",
                                           "migration.job_log_glob"),
        "watcher_pattern": _as_str(migration.get("watcher_pattern") or "",
                                   "migration.watcher_pattern"),
        # Discovery: one watcher per runlogs* dir, so a new watcher needs no
        # config edit.  Empty means "derive it from watcher_pid_file".
        "watcher_glob": _as_posix_or_empty(migration.get("watcher_glob") or "",
                                           "migration.watcher_glob"),
        "watcher_max_age_min": _as_number(
            migration.get("watcher_max_age_min", 1440.0),
            "migration.watcher_max_age_min", low=1.0, high=525600.0),
        "cron_contains": _as_str(migration.get("cron_contains") or "", "cron_contains"),
    }
    out["migration"]["watchers"] = _parse_watchers(migration, out["migration"])
    out["external_watcher"] = out["migration"]

    monitor_raw = config.get("monitor") or {}
    if not isinstance(monitor_raw, dict):
        raise ProjectError("monitor must be an object with poll, exclude, "
                           "cap_per_rule_per_hour")
    out["monitor"] = {
        "poll": _as_number(monitor_raw.get("poll", MONITOR_POLL), "monitor.poll",
                           low=1.0, high=86400.0),
        "exclude": _str_list(monitor_raw.get("exclude"), "monitor.exclude"),
        "cap_per_rule_per_hour": _as_int(
            monitor_raw.get("cap_per_rule_per_hour", MONITOR_CAP),
            "monitor.cap_per_rule_per_hour", low=1, high=1000),
        "target": _as_str(monitor_raw.get("target") or "", "monitor.target"),
    }
    return out


def _as_posix_or_empty(value: Any, name: str) -> str:
    """An optional absolute server path: empty stays empty, anything else must be absolute."""
    text = _as_str(value, name)
    return _abs_posix(text, name) if text else ""


def monitor_regex(config: dict[str, Any]) -> str:
    """One anchored ``search`` regex: the prefix plus every legacy name.

    Anchored deliberately: an unanchored alternation would let ``xxda_1``
    through and the monitor would inspect a container that is not ours.
    """
    parts = [re.escape(name_prefix(config)) + r"[A-Za-z0-9_.-]+"]
    for pattern in config["container"]["legacy_patterns"]:
        body = pattern.strip("^$")
        parts.append(re.sub(r"\(\?P<job>", "(?:", body))
    return "^(?:" + "|".join(parts) + ")$"


WATCHER_KEYS = ("plan_file", "status_file", "watcher_pid_file", "heartbeat_file",
                "drained_file", "queue_log_file", "job_log_glob")


def _parse_watchers(migration: dict[str, Any], flat: dict[str, Any]) -> list[dict[str, Any]]:
    """``migration.watchers`` with the flat keys as the first watcher (v8).

    The flat ``migration.*`` keys stay the single-watcher form; a list adds the
    other queue watchers of the same project (each with its own runlog dir).
    """
    raw = migration.get("watchers")
    if raw is None:
        main = {"name": "main", **{key: flat.get(key, "") for key in WATCHER_KEYS},
                "watcher_pattern": flat.get("watcher_pattern", "")}
        return [main] if any(main[key] for key in WATCHER_KEYS + ("watcher_pattern",)) else []
    if not isinstance(raw, list):
        raise ProjectError("migration.watchers must be a list")
    watchers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectError(f"migration.watchers[{index}] must be an object")
        name = _as_str(item.get("name") or f"watcher{index}",
                       f"migration.watchers[{index}].name")
        if not re.match(r"^[A-Za-z0-9_.-]+$", name):
            raise ProjectError(f"migration.watchers[{index}].name may only use "
                               "letters, digits, '_', '.', '-'")
        if name in seen:
            raise ProjectError(f"migration.watchers names must be unique: {name!r}")
        seen.add(name)
        entry: dict[str, Any] = {"name": name}
        for key in WATCHER_KEYS:
            if key in item:
                entry[key] = _as_posix_or_empty(item[key] or "",
                                                f"migration.watchers[{index}].{key}")
            else:
                entry[key] = flat.get(key, "")
        entry["watcher_pattern"] = (
            _as_str(item["watcher_pattern"] or "",
                    f"migration.watchers[{index}].watcher_pattern")
            if "watcher_pattern" in item else flat.get("watcher_pattern", ""))
        if not any(entry[key] for key in WATCHER_KEYS + ("watcher_pattern",)):
            continue  # an empty placeholder describes no watcher
        watchers.append(entry)
    return watchers


def watcher_list(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every queue watcher of the project, in config order."""
    watchers = config.get("migration") or config.get("external_watcher") or {}
    return list(watchers.get("watchers") or [])


def monitor_rules(config: dict[str, Any], *, poll: float | None = None) -> dict[str, Any]:
    """The monitor/daemon rule config, derived from this project file alone.

    Single source of truth: the container pattern comes from ``container``, every
    read-only path from ``migration``, poll/exclusions/cap from ``monitor``, and
    ``rules`` only overrides rule parameters.  Nothing is read from a hand-kept
    rules file, so the daemon cannot drift from the project config.
    """
    from wakey import rules as rules_mod

    migration = config.get("migration") or config.get("external_watcher") or {}
    monitor_cfg = config.get("monitor") or {}
    status_file = str(migration.get("status_file") or "")
    job_log_glob = str(migration.get("job_log_glob") or "")
    if not job_log_glob and status_file:
        job_log_glob = posixpath.join(posixpath.dirname(status_file), "jobs", "{job}.log")

    overrides = {str(name): dict(value)
                 for name, value in (config.get("rules") or {}).items()
                 if isinstance(value, dict)}
    watchers = watcher_list(config)
    if watchers:
        watcher = overrides.setdefault("watcher_dead", {})
        for key, source in (("pid_file", "watcher_pid_file"), ("heartbeat_file", "heartbeat_file"),
                            ("drained_file", "drained_file"),
                            ("queue_log_file", "queue_log_file")):
            value = str(migration.get(source) or "")
            if value:
                watcher.setdefault(key, value)
        pattern = str(migration.get("watcher_pattern") or "")
        if pattern:
            watcher.setdefault("process_pattern", pattern)
        watcher.setdefault("max_age_min", WATCHER_MAX_AGE_MIN)

    watch_glob = str(migration.get("watcher_glob") or "")
    if not watch_glob:
        seed = str(migration.get("watcher_pid_file") or "")
        if seed:
            root = posixpath.dirname(posixpath.dirname(seed))
            watch_glob = posixpath.join(root, "runlogs*", "watcher.pid")
    cfg: dict[str, Any] = {
        "project": config.get("project") or "",
        "target": str(monitor_cfg.get("target") or config.get("target") or ""),
        "name_regex": monitor_regex(config),
        "exclude": list(monitor_cfg.get("exclude") or []),
        "poll": float(poll if poll is not None else (monitor_cfg.get("poll") or MONITOR_POLL)),
        "cap_per_rule_per_hour": int(monitor_cfg.get("cap_per_rule_per_hour") or MONITOR_CAP),
        "container_to_job": f"strip prefix: {name_prefix(config)}",
        "status_file": status_file,
        "job_log_glob": job_log_glob,
        "families": dict(config.get("families") or {}),
        "family_match": [dict(entry) for entry in (config.get("family_match") or [])],
        "default_family": str(config.get("default_family") or ""),
        # one watcher_dead episode per queue watcher (v8); the flat keys above
        # stay as the default for rules that read them directly.
        "watchers": watchers,
        "wake_cap_per_hour": int((config.get("wake") or {}).get("cap_per_hour") or 6),
        "watcher_glob": watch_glob,
        "watcher_max_age_min": float(migration.get("watcher_max_age_min", 1440.0)),
        "rules": overrides,
    }
    return rules_mod.normalize_rules(cfg)


def _parse_plan(name: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProjectError(f"plans.{name} must be an object")
    digest = _as_str(raw.get("config_sha256") or "", f"plans.{name}.config_sha256")
    if not re.match(r"^[0-9a-f]{64}$", digest):
        raise ProjectError(f"plans.{name}.config_sha256 must be a sha256 hex digest")
    seeds = raw.get("seeds") or []
    if not isinstance(seeds, list) or not all(isinstance(item, int) for item in seeds):
        raise ProjectError(f"plans.{name}.seeds must be a list of integers")
    return {
        "config_sha256": digest,
        "seeds": list(seeds),
        "card_hours": _as_number(raw.get("card_hours") or 0, f"plans.{name}.card_hours",
                                 low=0.0, high=1e6),
        "approved_by": _as_str(raw.get("approved_by") or "", f"plans.{name}.approved_by"),
        "approved_at": _as_str(raw.get("approved_at") or "", f"plans.{name}.approved_at"),
        "approval_text": _as_str(raw.get("approval_text") or "", f"plans.{name}.approval_text"),
        "approved_by_session": _as_str(raw.get("approved_by_session") or "",
                                       f"plans.{name}.approved_by_session"),
    }


def _as_int_list(value: Any, name: str, *, required: bool = True) -> list[int]:
    if value is None:
        value = []
    if not isinstance(value, list):
        raise ProjectError(f"{name} must be a list of GPU indices")
    if required and not value:
        raise ProjectError(f"{name} must be a non-empty list of GPU indices")
    ids = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ProjectError(f"{name} must contain integers, got {item!r}")
        if not 0 <= item <= 255:
            raise ProjectError(f"{name}: GPU index {item} out of range")
        ids.append(item)
    if len(set(ids)) != len(ids):
        raise ProjectError(f"{name} has duplicate GPU indices")
    return sorted(ids)


# ---------------------------------------------------------------------------
# derived values: container names, patterns, families, plans
# ---------------------------------------------------------------------------

def name_prefix(config: dict[str, Any]) -> str:
    return config["container"]["prefix"]


def container_name(config: dict[str, Any], job: str) -> str:
    if not JOB_RE.match(job):
        raise ProjectError(f"job name must match {JOB_RE.pattern}, got {job!r}")
    name = name_prefix(config) + job
    if not CONTAINER_NAME_RE.match(name):
        raise ProjectError(f"container name {name!r} is not a valid docker name (<= 63 chars)")
    return name


def container_regex(config: dict[str, Any]) -> str:
    return "^" + re.escape(name_prefix(config)) + r"(?P<job>[A-Za-z0-9_.-]+)$"


def match_patterns(config: dict[str, Any]) -> list[str]:
    """Monitor/daemon pattern: the configured prefix first, then legacy names."""
    return [container_regex(config), *config["container"]["legacy_patterns"]]


def job_from_container(config: dict[str, Any], name: str) -> str | None:
    match = re.match(container_regex(config), name)
    return match.group("job") if match else None


def legacy_job(config: dict[str, Any], name: str) -> str | None:
    """Job name for a watch-only legacy container (the legacy names), never launched."""
    for pattern in config["container"]["legacy_patterns"]:
        match = re.match(pattern, name)
        if match:
            return match.group("job")
    return None


def set_container_prefix(config: dict[str, Any], prefix: str) -> dict[str, Any]:
    """Move the current prefix into legacy_patterns and use *prefix* from now on."""
    updated = normalize(config)
    if not PREFIX_RE.match(prefix):
        raise ProjectError(f"container.prefix must match {PREFIX_RE.pattern}, got {prefix!r}")
    old = updated["container"]["prefix"]
    patterns = list(updated["container"]["legacy_patterns"])
    if old and old != prefix:
        old_regex = "^" + re.escape(old) + r"(?P<job>[A-Za-z0-9_.-]+)$"
        if old_regex not in patterns:
            patterns.append(old_regex)
    updated["container"] = {"prefix": prefix, "legacy_patterns": patterns}
    return normalize(updated)


def family_for(config: dict[str, Any], family: str | None = None) -> str:
    name = family or config.get("default_family") or "default"
    if name not in config["families"]:
        raise ProjectError(f"unknown job family {name!r}; configured: "
                           + ", ".join(sorted(config["families"])))
    return name


def family_for_name(config: dict[str, Any], name: str) -> tuple[str, bool]:
    """Family of a job that was launched by the watcher, not submitted here.

    Returns ``(family, matched)``; ``matched`` is False when no pattern in
    ``family_match`` named the job and the default family was assumed.
    """
    for entry in config.get("family_match") or []:
        try:
            if re.search(entry["pattern"], name):
                return family_for(config, entry["family"]), True
        except re.error:
            continue
    return family_for(config, None), False


def timeout_for(config: dict[str, Any], family: str | None = None) -> int:
    return int(config["families"][family_for(config, family)]["timeout_min"])


def image_for(config: dict[str, Any], family: str | None = None) -> str:
    entry = config["families"][family_for(config, family)]
    return entry.get("image") or config["images"]["allow"][0]


def disk_threshold_gb(config: dict[str, Any], family: str | None = None) -> float:
    """Floor plus headroom times the family's expected output."""
    entry = config["families"][family_for(config, family)]
    return float(config["disk"]["min_free_gb"]) + \
        float(config["disk"]["headroom"]) * float(entry["output_gb"])


def job_config_hash(config: dict[str, Any], command: list[str], gpus: list[int],
                    family: str | None = None) -> str:
    """Hash of everything that decides what runs: the plan approval key.

    Family, image, argv, environment, mounts and GPU set.  A plan approves this
    exact combination; changing any of them needs a new approval.
    """
    name = family_for(config, family)
    payload = {
        "family": name,
        "image": image_for(config, name),
        "command": list(command),
        "env": dict(sorted((config.get("env") or {}).items())),
        "gpus": sorted(gpus),
        "mounts": [f"{item['host']}:{item['target']}:{item['mode']}"
                   for item in mount_specs(config, "", "")],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def plan_check(config: dict[str, Any], command: list[str], gpus: list[int],
               family: str | None = None) -> tuple[bool, str]:
    """``(approved, reason)`` for a GPU job; CPU-only jobs need no plan."""
    name = family_for(config, family)
    digest = job_config_hash(config, command, gpus, name)
    if not gpus:
        return True, f"cpu-only: no plan needed (family {name}, config {digest[:12]})"
    plan = (config.get("plans") or {}).get(name)
    if not plan:
        return False, (f"gpu job in family {name} has no approved plan "
                       f"(config sha256 {digest}); approve the plan after a shadow phase")
    if plan["config_sha256"] != digest:
        return False, (f"config changed for family {name}: job hash {digest} != approved "
                       f"{plan['config_sha256']}; a changed configuration needs a new approval")
    return True, (f"plan {name} approved by {plan['approved_by'] or '?'} "
                  f"({plan['approved_at'] or 'no date'}): {plan['card_hours']} card-hours, "
                  f"seeds {plan['seeds']}")


def approve_plan(config: dict[str, Any], family: str, command: list[str], gpus: list[int], *,
                 card_hours: float, seeds: list[int], approved_by: str, approved_at: str,
                 approval_text: str = "", session: str = "") -> dict[str, Any]:
    """Record a plan-level GPU approval for this exact configuration.

    Only the user approves a plan; the CLI refuses to run without the user's exact
    words. ``session`` is recorded so ``wakey doctor`` can flag a plan that was
    approved from an agent session instead of a terminal.
    """
    name = family_for(config, family)
    digest = job_config_hash(config, command, gpus, name)
    plans = dict(config.get("plans") or {})
    plans[name] = {
        "config_sha256": digest,
        "seeds": list(seeds),
        "card_hours": float(card_hours),
        "approved_by": approved_by,
        "approved_at": approved_at,
        "approval_text": approval_text,
        "approved_by_session": session,
    }
    updated = dict(config)
    updated["plans"] = plans
    return normalize(updated)


def effective_gpus(config: dict[str, Any], probed: list[int]) -> list[int]:
    """``gpus.allowed`` is an explicit list of cards that must exist on the server."""
    allowed = config["gpus"]["allowed"]
    if not allowed:
        return []
    unknown = [item for item in allowed if item not in probed]
    if unknown:
        raise ProjectError(f"gpus.allowed names cards {unknown} that the server does not have "
                           f"(it has {probed})")
    return list(allowed)


def max_concurrent(config: dict[str, Any], probed: list[int]) -> int:
    configured = config["gpus"]["max_concurrent"]
    if configured:
        return configured
    return max(1, len(effective_gpus(config, probed)))


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _effective_mounts(config: dict[str, Any], family: str | None) -> list[dict[str, str]]:
    """The mount list one family sees, with its rw override replacing the ro entry."""
    mounts = config["mounts"]
    rw_extra = (mounts.get("rw_by_family") or {}).get(family or "") or []
    extra_targets = {item["target"] for item in rw_extra}
    specs = [item for item in mounts["ro"] if item["target"] not in extra_targets]
    return specs + list(mounts["rw"]) + list(rw_extra)


def family_limit(config: dict[str, Any], family: str | None = None) -> int:
    """How many jobs of this family may run at once (default 1)."""
    entry = (config.get("families") or {}).get(family_for(config, family)) or {}
    try:
        value = int(entry.get("max_concurrent") or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, value)


def mount_specs(config: dict[str, Any], wakey_dir: str, job: str,
                family: str | None = None) -> list[dict[str, str]]:
    """Mounts for one job, ``{job}`` substituted, with the wakey dir kept out.

    The wakey dir, any parent that contains it, and everything below it would
    expose live wakey state.  The one exception is the mock payload directory
    ``<wakey_dir>/mock/`` and its children, and only as a read-only mount.
    ``rw_by_family`` adds read-write mounts for the one family that needs them
    (the HF cache population job); every other family sees those paths read-only.
    """
    wakey = posixpath.normpath(wakey_dir) if wakey_dir else ""
    mock = posixpath.join(wakey, "mock") if wakey else ""
    specs: list[dict[str, str]] = []

    def add(items: list[dict[str, str]], mode: str) -> None:
        for item in items:
            host = posixpath.normpath(str(item["host"]).replace("{job}", job))
            target = posixpath.normpath(str(item["target"]).replace("{job}", job))
            if wakey and (_under(host, wakey) or _under(wakey, host)):
                if _under(host, mock):
                    if mode != "ro":
                        raise ProjectError(
                            f"mount {host} is under the mock directory; only read-only "
                            f"mounts of {mock} are allowed")
                else:
                    raise ProjectError(f"mount {host} would expose the wakey dir {wakey}")
            specs.append({"host": host, "target": target, "mode": mode})

    name = family_for(config, family)
    rw_extra = (config["mounts"].get("rw_by_family") or {}).get(name) or []
    extra_targets = {item["target"] for item in rw_extra}
    add([item for item in config["mounts"]["ro"] if item["target"] not in extra_targets], "ro")
    add(config["mounts"]["rw"], "rw")
    add(rw_extra, "rw")
    return specs


def host_path(config: dict[str, Any], path: str, family: str | None = None) -> str | None:
    """Map a container path back to the host through the declared mounts."""
    specs = (config["mounts"]["ro"] + config["mounts"]["rw"]
             + [item for items in (config["mounts"].get("rw_by_family") or {}).values()
                for item in items])
    best: tuple[int, str, str] | None = None
    for item in specs:
        target = posixpath.normpath(str(item["target"]))
        if _under(path, target):
            if best is None or len(target) > best[0]:
                best = (len(target), str(item["host"]), target)
    if best is None:
        return None
    _, host, target = best
    rest = path[len(target):].lstrip("/")
    return posixpath.normpath(host) if not rest else f"{posixpath.normpath(host)}/{rest}"


SMOKE_LIMITS = {"cpus": "1", "memory": "512m"}
"""Caps for smoke containers, from the approved phase-3b design (AGENTS 6.4/6.5).

They are enforced by the daemon in ``_launch`` and shown by the preflight dry
run, so what is reviewed is what docker receives.
"""

SMOKE_WORKDIR = "/tmp"
"""Smoke containers run in ``/tmp``: they write nothing into the project tree."""


def docker_argv(config: dict[str, Any], command: list[str], job: str, gpus: list[int],
                wakey_dir: str, family: str | None = None, *,
                limits: dict[str, str] | None = None,
                workdir: str | None = None) -> list[str]:
    """Exact ``docker run`` argv for one real job (no shell involved).

    ``--gpus`` takes a CSV device request: ``device=2`` is one field, so the
    inner quotes are part of the argv element (docker's parser splits on the
    comma).  For several cards: ``'"device=2,3"'``.  An empty *gpus* list builds
    a CPU-only container (no ``--gpus``).

    ``resources`` is empty unless the project measured memory and CPU peaks: an
    unmeasured cap kills real work (a ColBERT k-means held 26.4 M points for
    two hours), so no ``--cpus``/``--memory`` is invented here.
    """
    if not command:
        raise ProjectError("empty command")
    name = container_name(config, job)
    args = ["run", "-d", "--name", name,
            "--label", f"wakey.owner={config['owner']}",
            "--label", f"wakey.project={config['project']}",
            "--label", f"wakey.job={job}"]
    if gpus:
        args += ["--gpus", '"device=' + ",".join(str(item) for item in sorted(gpus)) + '"']
    resources = dict(config.get("resources") or {})
    if limits:
        resources.update(limits)
    if "cpus" in resources:
        args += ["--cpus", resources["cpus"]]
    if "memory" in resources:
        args += ["--memory", resources["memory"]]
    if "shm" in resources:
        args += ["--shm-size", resources["shm"]]
    args.append(f"--pull={config['images']['pull']}")
    for spec in mount_specs(config, wakey_dir, job, family):
        args += ["-v", f"{spec['host']}:{spec['target']}:{spec['mode']}"]
    args += ["-w", workdir or config["workdir"]]
    for key, value in sorted(config.get("env", {}).items()):
        args += ["-e", f"{key}={value}"]
    args += [image_for(config, family), *command]
    return args


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------

def find(start: Path | str | None = None) -> Path | None:
    """Walk up from *start* (default cwd) to the first ``wakey.project.json``."""
    current = Path(start or os.getcwd()).resolve()
    for directory in (current, *current.parents):
        candidate = directory / FILE_NAME
        if candidate.is_file():
            return candidate
    return None


def load(path: Path | str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except OSError as err:
        raise ProjectError(f"cannot read {path}: {err}") from None
    except json.JSONDecodeError as err:
        raise ProjectError(f"{path} is not valid JSON: {err}") from None
    return normalize(raw)


def save(path: Path | str, config: dict[str, Any]) -> Path:
    target = Path(path)
    normalized = normalize(config)
    # ``migration`` is a read-only compatibility alias.  New files use the
    # accurate canonical name and do not carry two copies of the same section.
    serialized = {key: value for key, value in normalized.items() if key != "migration"}
    serialized["families"] = {
        name: {key: value for key, value in entry.items() if key != "checkpoint_at"}
        for name, entry in normalized["families"].items()
    }
    text = json.dumps(serialized, indent=2, sort_keys=False) + "\n"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target


def summary(config: dict[str, Any]) -> list[str]:
    """Human lines for ``wakey project show`` / ``validate``."""
    mounts = config["mounts"]["ro"] + config["mounts"]["rw"]
    mounts_line = ", ".join(
        "{host}:{target}:{mode}".format(**spec) for spec in mounts) or "-"
    for name, items in (config["mounts"].get("rw_by_family") or {}).items():
        mounts_line += ("; rw for " + name + ": "
                        + ", ".join("{host}:{target}".format(**spec) for spec in items))
    families = ", ".join(
        f"{name} {entry['timeout_min']}min/{entry['output_gb']:g}GB"
        for name, entry in sorted(config["families"].items()))
    plans = ", ".join(sorted(config.get("plans") or {})) or "-"
    lines = [
        f"project: {config['project']}",
        f"remote: {config['remote'] or '-'}  owner: {config['owner']}",
        f"target: {config['target'] or '-'}",
        f"permissions: submit {'allowed' if submit_allowed(config) else 'disabled'}",
        f"data_root: {config['data_root']}  workdir: {config['workdir']}",
        f"container: {name_prefix(config)}<job>  regex {container_regex(config)}",
        f"gpus: {config['gpus']['allowed'] or 'none'}  "
        f"min_free_mib {config['gpus']['min_free_mib']}  "
        f"free_polls {config['gpus']['free_polls']}  "
        f"max_concurrent {config['gpus']['max_concurrent'] or 'auto'}",
        f"resources: {' '.join(f'{k} {v}' for k, v in sorted(config['resources'].items())) or '-'}",
        f"images: {', '.join(config['images']['allow'])} (pull {config['images']['pull']})",
        f"families: {families}  default {config['default_family']}",
        f"disk: free >= {config['disk']['min_free_gb']:g} GB + "
        f"{config['disk']['headroom']:g}x family output",
        f"inputs: {', '.join(config['inputs']) or '-'}",
        f"outputs: {', '.join(config['outputs']) or '-'}  "
        f"caches: {', '.join(config['caches']) or '-'}",
        f"mounts: {mounts_line}",
        f"env: {' '.join(sorted(config['env'])) or '-'}  "
        f"legacy: {' '.join(config['container']['legacy_patterns']) or '-'}",
        f"plans: {plans}",
        f"migration: {config['migration']['mode']}"
        + (f"  cron guard: {config['migration']['cron_contains']}"
           if config["migration"]["cron_contains"] else ""),
        "monitor: poll "
        f"{config['monitor']['poll']:g}s  cap {config['monitor']['cap_per_rule_per_hour']}/h  "
        f"exclude {', '.join(config['monitor']['exclude']) or '-'}",
        "monitor sources: status "
        f"{config['migration']['status_file'] or '-'}  job log "
        f"{config['migration']['job_log_glob'] or '-'}",
    ]
    return lines
