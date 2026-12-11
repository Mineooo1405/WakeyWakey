"""Per-project configuration: ``wakey.project.json``.

One file per project, committed in the project repo, read by every wakey
command.  The server never reads the laptop copy: ``wakey submit`` uploads a
validated copy to ``<wakey dir>/state/projects/<project>.json`` (phase 2) and
the daemon reads only that.

This module is pure: no ssh, no docker, no filesystem writes except
:func:`save`.  Probing a remote (owner, data dir, images, GPU ids) lives in
:mod:`wakey.project_probe`; preflight and argv building live in
:mod:`wakey.preflight`.

Naming: one scheme for every project.  A job's container is
``wakey-<owner>-<project>-<job>``, and the match pattern is *derived* from it,
never configured separately.  Old container names (``da_*``) can be listed in
``legacy_patterns`` and are watched only — never launched, never stopped.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any

FILE_NAME = "wakey.project.json"
VERSION = 1
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
JOB_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CPUS_RE = re.compile(r"^[1-9][0-9]{0,2}(\.5)?$")
MEMORY_RE = re.compile(r"^[1-9][0-9]{0,5}[mg]$", re.I)
MODES = ("shadow", "smoke", "owner")
PULL_MODES = ("never",)
DEFAULT_MIGRATION = {"status_file": "", "watcher_pid_file": "", "mode": "shadow"}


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
        out.append({"host": posixpath.normpath(host), "target": posixpath.normpath(target),
                    "mode": name})
    return out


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


def normalize(config: Any) -> dict[str, Any]:
    """Validate one project file and fill in every default."""
    if not isinstance(config, dict):
        raise ProjectError("project file must be a JSON object")
    version = config.get("version", VERSION)
    if version != VERSION:
        raise ProjectError(f"unsupported project version {version!r}")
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
    }

    data_root = _abs_posix(_as_str(config.get("data_root") or "", "data_root"), "data_root")
    out["data_root"] = data_root
    workdir = _as_str(config.get("workdir") or "", "workdir")
    if not workdir:
        base = os.path.basename(out["repo"].replace("\\", "/").rstrip("/")) if out["repo"] else ""
        workdir = f"{data_root}/{base}" if base else data_root
    out["workdir"] = _abs_posix(workdir, "workdir")

    resources = config.get("resources") or {}
    if not isinstance(resources, dict):
        raise ProjectError("resources must be an object")
    cpus = str(resources.get("cpus", "6"))
    memory = str(resources.get("memory", "48g")).lower()
    shm = str(resources.get("shm", "16g")).lower()
    if not CPUS_RE.match(cpus):
        raise ProjectError(f"resources.cpus must look like 6 or 3.5, got {cpus!r}")
    for name, value in (("memory", memory), ("shm", shm)):
        if not MEMORY_RE.match(value):
            raise ProjectError(f"resources.{name} must look like 48g or 512m, got {value!r}")
    if int(shm[:-1]) * (1024 if shm.endswith("g") else 1) > int(memory[:-1]) * (
            1024 if memory.endswith("g") else 1):
        raise ProjectError("resources.shm must not exceed resources.memory")
    out["resources"] = {"cpus": cpus, "memory": memory, "shm": shm}

    gpus = config.get("gpus") or {}
    if not isinstance(gpus, dict):
        raise ProjectError("gpus must be an object")
    allowed = gpus.get("allowed", "all")
    if allowed == "all":
        out["gpus"] = {
            "allowed": "all",
            "min_free_mib": _as_int(gpus.get("min_free_mib", 20000), "gpus.min_free_mib",
                                    low=0, high=1_000_000),
            "free_polls": _as_int(gpus.get("free_polls", 2), "gpus.free_polls", low=1, high=10),
            "max_concurrent": _as_int(gpus.get("max_concurrent", 0), "gpus.max_concurrent",
                                      low=0, high=64),
            "timeout_min": _as_int(gpus.get("timeout_min", 720), "gpus.timeout_min",
                                   low=1, high=10080),
        }
    else:
        ids = _as_int_list(allowed, "gpus.allowed")
        out["gpus"] = {
            "allowed": ids,
            "min_free_mib": _as_int(gpus.get("min_free_mib", 20000), "gpus.min_free_mib",
                                    low=0, high=1_000_000),
            "free_polls": _as_int(gpus.get("free_polls", 2), "gpus.free_polls", low=1, high=10),
            "max_concurrent": _as_int(gpus.get("max_concurrent", 0), "gpus.max_concurrent",
                                      low=0, high=64),
            "timeout_min": _as_int(gpus.get("timeout_min", 720), "gpus.timeout_min",
                                   low=1, high=10080),
        }

    images = config.get("images") or {}
    if not isinstance(images, dict):
        raise ProjectError("images must be an object")
    allow = _str_list(images.get("allow"), "images.allow")
    if not allow:
        raise ProjectError("images.allow must list at least one image already on the server")
    pull = str(images.get("pull", "never"))
    if pull not in PULL_MODES:
        raise ProjectError(f"images.pull must be one of {', '.join(PULL_MODES)}")
    out["images"] = {"allow": allow, "pull": pull}

    out["inputs"] = _str_list(config.get("inputs"), "inputs")
    out["outputs"] = _str_list(config.get("outputs"), "outputs")
    out["caches"] = [_abs_posix(item, "caches") for item in _str_list(config.get("caches"), "caches")]
    out["min_free_gb"] = _as_int(config.get("min_free_gb", 50), "min_free_gb", low=0, high=1_000_000)
    for pattern in out["inputs"]:
        if pattern.startswith("/"):
            _abs_posix(pattern, "inputs")
    for item in out["outputs"]:
        if item.startswith("/"):
            _abs_posix(item, "outputs")

    mounts = config.get("mounts") or {}
    if not isinstance(mounts, dict):
        raise ProjectError("mounts must be an object with ro and rw lists")
    ro = _parse_mounts(mounts.get("ro"), "ro")
    rw = _parse_mounts(mounts.get("rw"), "rw")
    explicit = bool(ro or rw)
    if not ro:
        ro = [{"host": data_root, "target": data_root, "mode": "ro"}]
    if not rw:
        rw = [{"host": path, "target": path, "mode": "rw"} for path in _default_rw(out, data_root)]
    if not explicit:
        if not _under(out["workdir"], data_root):
            raise ProjectError(
                f"workdir {out['workdir']} must be inside data_root {data_root}, "
                "or declare mounts so the container path can differ")
        for spec in rw:
            if not _under(spec["host"], data_root) or not _under(spec["target"], data_root):
                raise ProjectError(
                    f"read-write mount {spec['host']}:{spec['target']} must be inside "
                    f"data_root {data_root}")
    targets: dict[str, str] = {}
    for spec in ro + rw:
        if spec["target"] == "/" or spec["host"] == "/":
            raise ProjectError("mounting / is never allowed; name the paths the job needs")
        if spec["target"] in targets:
            raise ProjectError(
                f"two mounts share the container path {spec['target']}: "
                f"{targets[spec['target']]} and {spec['host']}")
        targets[spec["target"]] = spec["host"]
    if not any(_under(out["workdir"], spec["target"]) for spec in ro + rw):
        raise ProjectError(
            f"workdir {out['workdir']} is not visible through any mount; "
            "add a mount whose target contains it")
    out["mounts"] = {"ro": ro, "rw": rw}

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

    legacy = _str_list(config.get("legacy_patterns"), "legacy_patterns")
    for pattern in legacy:
        try:
            compiled = re.compile(pattern)
        except re.error as err:
            raise ProjectError(f"legacy_patterns: bad regex {pattern!r}: {err}") from None
        if "job" not in compiled.groupindex:
            raise ProjectError(f"legacy_patterns: {pattern!r} needs a (?P<job>...) group")
    out["legacy_patterns"] = legacy

    migration = config.get("migration") or {}
    if not isinstance(migration, dict):
        raise ProjectError("migration must be an object")
    mode = str(migration.get("mode", "shadow"))
    if mode not in MODES:
        raise ProjectError(f"migration.mode must be one of {', '.join(MODES)}")
    out["migration"] = {"mode": mode,
                        "status_file": _as_str(migration.get("status_file") or "", "status_file"),
                        "watcher_pid_file": _as_str(migration.get("watcher_pid_file") or "",
                                                   "watcher_pid_file")}
    return out


def _as_int_list(value: Any, name: str) -> list[int]:
    if not isinstance(value, list) or not value:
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
# derived values: container names, patterns, mounts
# ---------------------------------------------------------------------------

def name_prefix(config: dict[str, Any]) -> str:
    return f"wakey-{config['owner']}-{config['project']}-"


def container_name(config: dict[str, Any], job: str) -> str:
    if not JOB_RE.match(job):
        raise ProjectError(f"job name must match {JOB_RE.pattern}, got {job!r}")
    return name_prefix(config) + job


def container_regex(config: dict[str, Any]) -> str:
    """The match pattern is derived from the naming scheme, not configured."""
    return "^" + re.escape(name_prefix(config)) + r"(?P<job>[A-Za-z0-9_.-]+)$"


def job_from_container(config: dict[str, Any], name: str) -> str | None:
    match = re.match(container_regex(config), name)
    return match.group("job") if match else None


def legacy_job(config: dict[str, Any], name: str) -> str | None:
    """Job name for a watch-only legacy container (``da_*``), never launched."""
    for pattern in config.get("legacy_patterns") or []:
        match = re.match(pattern, name)
        if match:
            return match.group("job")
    return None


def effective_gpus(config: dict[str, Any], probed: list[int]) -> list[int]:
    """``gpus.allowed`` is either ``all`` (every probed card) or an explicit list."""
    allowed = config["gpus"]["allowed"]
    if allowed == "all":
        return sorted(probed)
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


def _default_rw(config: dict[str, Any], data_root: str) -> list[str]:
    """Read-write paths when the file declares no mounts: outputs and caches."""
    paths: list[str] = []
    for item in config.get("outputs") or []:
        paths.append(item if item.startswith("/") else f"{data_root}/{item}")
    for item in config.get("caches") or []:
        paths.append(item if item.startswith("/") else f"{data_root}/{item}")
    out: list[str] = []
    for path in paths:
        norm = posixpath.normpath(path)
        if norm not in out:
            out.append(norm)
    return out


def mount_specs(config: dict[str, Any], wakey_dir: str, job: str) -> list[dict[str, str]]:
    """Mounts for one job, ``{job}`` substituted, with the wakey dir kept out.

    A mount whose host contains the wakey dir (or sits inside it) would expose
    ``audit.log``, ``state/`` and the pyz to the container, so it is refused.
    """
    wakey = posixpath.normpath(wakey_dir)
    specs: list[dict[str, str]] = []
    for mode in ("ro", "rw"):
        for item in (config.get("mounts") or {}).get(mode) or []:
            host = posixpath.normpath(str(item["host"]).replace("{job}", job))
            target = posixpath.normpath(str(item["target"]).replace("{job}", job))
            if _under(host, wakey) or _under(wakey, host):
                raise ProjectError(f"mount {host} would expose the wakey dir {wakey}")
            specs.append({"host": host, "target": target, "mode": mode})
    return specs


def host_path(config: dict[str, Any], path: str) -> str | None:
    """Map a container path back to the host through the declared mounts."""
    best: tuple[int, str, str] | None = None
    for mode in ("ro", "rw"):
        for item in (config.get("mounts") or {}).get(mode) or []:
            target = posixpath.normpath(str(item["target"]))
            if _under(path, target):
                if best is None or len(target) > best[0]:
                    best = (len(target), str(item["host"]), target)
    if best is None:
        return None
    _, host, target = best
    rest = path[len(target):].lstrip("/")
    return posixpath.normpath(host) if not rest else f"{posixpath.normpath(host)}/{rest}"



def docker_argv(config: dict[str, Any], command: list[str], job: str, gpus: list[int],
                wakey_dir: str) -> list[str]:
    """Exact ``docker run`` argv for one real job (no shell involved).

    ``--gpus`` takes a CSV device request: ``device=2`` is one field, so the
    inner quotes are part of the argv element (docker's parser splits on the
    comma).  For several cards: ``'"device=2,3"'``.  An empty *gpus* list builds
    a CPU-only container (no ``--gpus``); phase 2 decides whether the queue may
    launch one.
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
    args += ["--cpus", config["resources"]["cpus"],
             "--memory", config["resources"]["memory"],
             "--shm-size", config["resources"]["shm"],
             f"--pull={config['images']['pull']}"]
    for spec in mount_specs(config, wakey_dir, job):
        args += ["-v", f"{spec['host']}:{spec['target']}:{spec['mode']}"]
    args += ["-w", config["workdir"]]
    for key, value in sorted(config.get("env", {}).items()):
        args += ["-e", f"{key}={value}"]
    args += [config["images"]["allow"][0], *command]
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
    text = json.dumps(normalize(config), indent=2, sort_keys=False) + "\n"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target


def summary(config: dict[str, Any]) -> list[str]:
    """Human lines for ``wakey project show`` / ``validate``."""
    allowed = config["gpus"]["allowed"]
    mounts = config["mounts"]["ro"] + config["mounts"]["rw"]
    mounts_line = ", ".join(
        "{host}:{target}:{mode}".format(**spec) for spec in mounts) or "-"
    return [
        f"project: {config['project']}",
        f"remote: {config['remote'] or '-'}  owner: {config['owner']}",
        f"target: {config['target'] or '-'}",
        f"data_root: {config['data_root']}  workdir: {config['workdir']}",
        f"container: {name_prefix(config)}<job>  regex {container_regex(config)}",
        f"gpus: {allowed if allowed != 'all' else 'all'}  "
        f"min_free_mib {config['gpus']['min_free_mib']}  "
        f"free_polls {config['gpus']['free_polls']}  "
        f"timeout_min {config['gpus']['timeout_min']}",
        f"resources: cpus {config['resources']['cpus']}  memory {config['resources']['memory']}  "
        f"shm {config['resources']['shm']}",
        f"images: {', '.join(config['images']['allow'])} (pull {config['images']['pull']})",
        f"inputs: {', '.join(config['inputs']) or '-'}",
        f"outputs: {', '.join(config['outputs']) or '-'}  "
        f"caches: {', '.join(config['caches']) or '-'}",
        f"mounts: {mounts_line}",
        f"env: {' '.join(sorted(config['env'])) or '-'}  "
        f"legacy: {' '.join(config['legacy_patterns']) or '-'}",
        f"migration: {config['migration']['mode']}",
    ]
