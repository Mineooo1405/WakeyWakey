"""Read-only preflight for a queued job, plus the GPU decision.

Everything here runs on the **server** through a shell seam and only reads:

* ``ls`` / ``test`` for inputs, sidecars and outputs,
* ``df -Pk`` for free disk,
* ``docker image inspect`` for the image,
* ``bash -n`` / ``python3 -c compile(...)`` for command syntax (``compile`` does
  not write ``__pycache__``),
* ``nvidia-smi`` for GPU memory and compute processes.

Nothing is launched, nothing is written outside stdout.  The seam is
``shell(script) -> (returncode, stdout, stderr)``; the CLI wires it to
:func:`wakey.remote.ssh_shell`, tests wire it to a fake.
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Callable

from wakey import project

Shell = Callable[[str], "tuple[int, str, str]"]

GLOB_CHARS = ("*", "?", "[")
PATTERN_RE = re.compile(r"^[A-Za-z0-9_./*?{}\[\],:-]+$")


def _glob(path: str) -> bool:
    return any(char in path for char in GLOB_CHARS)


def _quote(path: str) -> str:
    if not PATTERN_RE.match(path):
        raise project.ProjectError(f"refusing a path with unexpected characters: {path!r}")
    return shlex.quote(path)


def _call(shell: Shell, script: str) -> "tuple[int, str, str]":
    rc, out, err = shell(script)
    if isinstance(out, bytes):  # ssh_shell bytes mode
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")
    return int(rc), out or "", err or ""


def _tail(text: str, limit: int = 300) -> str:
    return " / ".join(text.strip().splitlines()[-3:])[:limit]


def _container_path(config: dict[str, Any], path: str) -> str:
    """Absolute path as the *container* sees it (relative paths sit in workdir)."""
    return path if path.startswith("/") else f"{config['workdir']}/{path}"


def _resolve(config: dict[str, Any], path: str) -> "tuple[str, str | None]":
    """``(container_path, host_path)``; host_path is None when no mount covers it."""
    container = _container_path(config, path)
    return container, project.host_path(config, container)


def _invisible(name: str, container: str, config: dict[str, Any]) -> dict[str, Any]:
    targets = ", ".join(spec["target"] for spec in config["mounts"]["ro"] + config["mounts"]["rw"])
    return {"name": name, "ok": False,
            "detail": f"{container} is not visible through any mount (targets: {targets})"}


# ---------------------------------------------------------------------------
# individual checks
# ---------------------------------------------------------------------------

def check_inputs(shell: Shell, config: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    """Every input glob must expand to at least one file the container can see."""
    findings = []
    for pattern in patterns:
        name = f"input {pattern}"
        container, path = _resolve(config, pattern)
        if path is None:
            findings.append(_invisible(name, container, config))
            continue
        shown = container if container == path else f"{container} (host {path})"
        try:
            quoted = _quote(path)
        except project.ProjectError as err:
            findings.append({"name": name, "ok": False, "detail": str(err)})
            continue
        if _glob(path):
            script = f"ls -d -- {quoted} 2>/dev/null | wc -l"
            rc, out, err = _call(shell, script)
            try:
                count = int(out.strip() or "0")
            except ValueError:
                count = 0
            ok = rc == 0 and count > 0
            findings.append({"name": name, "ok": ok,
                             "detail": f"{count} file(s) match {shown}" if ok
                             else f"no file matches {shown}" + (f" ({_tail(err)})" if err else "")})
        else:
            script = f"test -e {quoted} && echo yes || echo no"
            rc, out, _ = _call(shell, script)
            ok = out.strip() == "yes"
            findings.append({"name": name, "ok": ok,
                             "detail": f"{shown} exists" if ok else f"missing {shown}"})
    return findings


def check_sidecars(shell: Shell, config: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    """A literal ``.npy`` input must have its ``.json`` sidecar (repo rule)."""
    findings = []
    for pattern in patterns:
        container, path = _resolve(config, pattern)
        if path is None:
            findings.append(_invisible(f"sidecar {pattern}", container, config))
            continue
        if _glob(path) or not path.endswith(".npy"):
            continue
        sidecar = path[:-4] + ".json"
        script = f"test -e {_quote(sidecar)} && echo yes || echo no"
        _, out, _ = _call(shell, script)
        ok = out.strip() == "yes"
        findings.append({"name": f"sidecar {pattern}", "ok": ok,
                         "detail": f"{sidecar} exists" if ok else f"missing sidecar {sidecar}"})
    return findings


def check_outputs(shell: Shell, config: dict[str, Any], job: str,
                  outputs: list[str]) -> list[dict[str, Any]]:
    """Outputs must not exist yet; their nearest existing parent must be writable."""
    findings = []
    for item in outputs:
        container, resolved = _resolve(config, item.replace("{job}", job))
        if resolved is None:
            findings.append(_invisible(f"output {container}", container, config))
            continue
        path = resolved.rstrip("/") or "/"
        shown = container.rstrip("/") if container == path else f"{container.rstrip('/')} (host {path})"
        script = (f"p={_quote(path)}; "
                  "if [ -e \"$p\" ]; then echo exists; exit 0; fi; "
                  "d=$p; while [ ! -d \"$d\" ] && [ \"$d\" != / ]; do d=$(dirname \"$d\"); done; "
                  "if [ -w \"$d\" ]; then echo writable; else echo readonly; fi")
        _, out, _ = _call(shell, script)
        answer = out.strip()
        ok = answer == "writable"
        detail = {"writable": f"{shown} does not exist yet; its parent is writable",
                  "exists": f"{shown} already exists (refusing to overwrite)",
                  "readonly": f"parent of {shown} is not writable"}.get(answer, "no answer")
        findings.append({"name": f"output {container.split(' ')[0]}", "ok": ok, "detail": detail})
    return findings


def check_disk(shell: Shell, config: dict[str, Any],
               family: str | None = None) -> list[dict[str, Any]]:
    """Free space must cover the floor plus 1.5x this family's expected output."""
    _, root = _resolve(config, config["workdir"])
    root = root or config["data_root"]
    _, out, err = _call(shell, f"df -Pk {_quote(root)} | awk 'NR==2 {{print $4}}'")
    try:
        free_kib = int(out.strip().splitlines()[0])
    except (ValueError, IndexError):
        return [{"name": "disk", "ok": False, "detail": f"no df answer for {root} ({_tail(err)})"}]
    free_gb = free_kib / 1024 / 1024
    need = project.disk_threshold_gb(config, family)
    entry = config["families"][project.family_for(config, family)]
    return [{"name": "disk", "ok": free_gb >= need,
             "detail": f"{free_gb:.1f} GB free on {root} (need {need:.1f} GB = "
                       f"{config['disk']['min_free_gb']:g} GB floor + "
                       f"{config['disk']['headroom']:g}x {entry['output_gb']:g} GB "
                       f"for {project.family_for(config, family)})"}]


def check_image(shell: Shell, config: dict[str, Any], image: str) -> list[dict[str, Any]]:
    if image not in config["images"]["allow"]:
        return [{"name": "image", "ok": False,
                 "detail": f"{image} is not in images.allow {config['images']['allow']}"}]
    script = f"docker image inspect -f '{{{{.Id}}}}' {_quote(image)} 2>/dev/null | head -n 1"
    rc, out, err = _call(shell, script)
    image_id = out.strip()
    ok = rc == 0 and bool(image_id)
    return [{"name": "image", "ok": ok,
             "detail": f"{image} present ({image_id[:19]})" if ok
             else f"{image} is not on the server; the queue never pulls ({_tail(err)})"}]


def check_command(shell: Shell, config: dict[str, Any], command: list[str]) -> list[dict[str, Any]]:
    """Syntax-check a script entry point without running it."""
    if not command:
        return [{"name": "command", "ok": False, "detail": "empty command"}]
    findings = []
    for token in command:
        if not token.endswith((".py", ".sh")):
            continue
        container, path = _resolve(config, token)
        if path is None:
            findings.append(_invisible(f"command {token}", container, config))
            continue
        shown = container if container == path else f"{container} (host {path})"
        try:
            quoted = _quote(path)
        except project.ProjectError as err:
            findings.append({"name": f"command {token}", "ok": False, "detail": str(err)})
            continue
        if token.endswith(".sh"):
            rc, _, err = _call(shell, f"test -f {quoted} && bash -n {quoted}")
            ok = rc == 0
            findings.append({"name": f"command {token}", "ok": ok,
                             "detail": f"{shown} passes bash -n" if ok
                             else f"{shown}: bash -n failed ({_tail(err)})"})
        else:
            rc, _, err = _call(shell, "test -f %s && python3 -c 'import sys; "
                                      "compile(open(sys.argv[1]).read(), sys.argv[1], \"exec\")' %s"
                               % (quoted, quoted))
            ok = rc == 0
            findings.append({"name": f"command {token}", "ok": ok,
                             "detail": f"{shown} compiles" if ok
                             else f"{shown}: compile failed ({_tail(err)})"})
    if not findings:
        findings.append({"name": "command", "ok": True,
                         "detail": "no .py/.sh entry point to check (marked unchecked_command)"})
    return findings


def check_env(config: dict[str, Any], env: dict[str, str]) -> list[dict[str, Any]]:
    """Env keys must be allow-listed; values come from the server config only."""
    allowed = set(config.get("env_whitelist") or [])
    unknown = sorted(key for key in env if key not in allowed)
    findings = []
    if unknown:
        findings.append({"name": "env", "ok": False,
                         "detail": f"keys not in env_whitelist: {', '.join(unknown)}"})
    else:
        findings.append({"name": "env", "ok": True,
                         "detail": f"{' '.join(sorted(env)) or 'none'} "
                                   f"(values from the project config on the server)"})
    return findings


# ---------------------------------------------------------------------------
# GPU state and the free-card decision
# ---------------------------------------------------------------------------

def gpu_state(shell: Shell) -> list[dict[str, Any]]:
    """One read-only snapshot: per-card memory and the processes on each card."""
    _, out, _ = _call(shell, "nvidia-smi --query-gpu=index,uuid,memory.used,memory.total "
                             "--format=csv,noheader,nounits")
    cards: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 4:
            continue
        try:
            index, uuid, used, total = int(parts[0]), parts[1], int(parts[2]), int(parts[3])
        except ValueError:
            continue
        cards.append({"index": index, "uuid": uuid, "used_mib": used, "total_mib": total,
                      "procs": []})
    by_uuid = {card["uuid"]: card for card in cards}
    _, out, _ = _call(shell, "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,"
                             "used_memory --format=csv,noheader,nounits")
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        card = by_uuid.get(parts[0])
        if card is None:
            continue
        try:
            used = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        except ValueError:
            used = 0
        card["procs"].append({"pid": parts[1], "name": parts[2], "used_mib": used})
    return cards


def gpu_decision(config: dict[str, Any], cards: list[dict[str, Any]],
                 gpus: list[int] | None = None) -> dict[str, Any]:
    """Which requested cards are free right now, and why not.

    Free = no compute process on the card (any user's) and at least
    ``min_free_mib`` free memory.  A dry-run observes one poll; the daemon needs
    ``free_polls`` consecutive polls before it launches.
    """
    eligible = project.effective_gpus(config, [card["index"] for card in cards])
    if gpus is not None and not gpus:
        return {"wanted": [], "eligible": eligible, "rows": [], "free": [],
                "verdict": "cpu-only: no GPU requested"}
    if not eligible:
        if gpus:
            return {"wanted": sorted(gpus), "eligible": [], "rows": [], "free": [],
                    "verdict": f"refused: gpus {sorted(gpus)} are not in gpus.allowed []"}
        return {"wanted": [], "eligible": [], "rows": [], "free": [],
                "verdict": "cpu-only: gpus.allowed is none"}
    wanted = sorted(gpus) if gpus else eligible
    outside = [item for item in wanted if item not in eligible]
    rows = []
    for card in sorted(cards, key=lambda item: item["index"]):
        if card["index"] not in wanted:
            continue
        free_mib = card["total_mib"] - card["used_mib"]
        busy = bool(card["procs"])
        enough = free_mib >= int(config["gpus"]["min_free_mib"])
        rows.append({"index": card["index"], "free": (not busy) and enough,
                     "busy": busy, "free_mib": free_mib,
                     "procs": card["procs"]})
    free = [row["index"] for row in rows if row["free"]]
    if outside:
        verdict = f"refused: gpus {outside} are not in gpus.allowed {eligible}"
    elif len(free) >= len(wanted):
        verdict = (f"free: {wanted} (one poll; the daemon requires "
                   f"{config['gpus']['free_polls']} consecutive polls)")
    else:
        busy = [row["index"] for row in rows if row["busy"] and row["index"] in wanted]
        small = [row["index"] for row in rows
                 if not row["busy"] and not row["free"] and row["index"] in wanted]
        parts = []
        if busy:
            parts.append(f"busy: {busy}")
        if small:
            parts.append(f"memory below min_free_mib: {small}")
        verdict = f"wait: {wanted} not free ({'; '.join(parts) or 'no data'})"
    return {"wanted": wanted, "eligible": eligible, "rows": rows, "free": free,
            "verdict": verdict}


# ---------------------------------------------------------------------------
# the whole preflight
# ---------------------------------------------------------------------------

def run(shell: Shell, config: dict[str, Any], command: list[str], job: str, *,
        gpus: list[int] | None = None, wakey_dir: str, family: str | None = None,
        inputs: list[str] | None = None, outputs: list[str] | None = None,
        env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run every read-only check and build the argv that *would* be run."""
    inputs = inputs or config["inputs"]
    outputs = outputs or config["outputs"]
    env = config["env"] if env is None else env
    family_name = project.family_for(config, family)
    image = project.image_for(config, family_name)
    checks: list[dict[str, Any]] = []
    checks += check_inputs(shell, config, inputs)
    checks += check_sidecars(shell, config, inputs)
    checks += check_outputs(shell, config, job, outputs)
    checks += check_disk(shell, config, family_name)
    checks += check_image(shell, config, image)
    checks += check_command(shell, config, command)
    checks += check_env(config, env)
    cards = gpu_state(shell)
    decision = gpu_decision(config, cards, gpus)
    argv: list[str] = []
    argv_error = ""
    try:
        # mount validation happens here, before anything could be launched
        project.mount_specs(config, wakey_dir, job, family_name)
        # Family "smoke" is launched by the daemon with the fixed test caps and a
        # /tmp working directory (AGENTS 6.4, approved phase-3b design).  The dry
        # run must show that same argv, or the review compares two commands.
        smoke = family_name == "smoke"
        argv = project.docker_argv(config, command, job, decision["wanted"], wakey_dir,
                                   family_name,
                                   limits=project.SMOKE_LIMITS if smoke else None,
                                   workdir=project.SMOKE_WORKDIR if smoke else None)
    except project.ProjectError as err:
        argv_error = str(err)
        checks.append({"name": "docker argv", "ok": False, "detail": argv_error})
    if argv:
        checks.append({"name": "docker argv", "ok": True, "detail": "built (not run)"})
    gpu_ok = not decision["verdict"].startswith(("refused", "wait"))
    return {"ok": all(check["ok"] for check in checks) and gpu_ok and bool(argv),
            "checks": checks, "gpus": decision, "argv": argv, "image": image,
            "job": job, "family": family_name,
            "timeout_min": project.timeout_for(config, family_name),
            "unchecked_command": not any(
                token.endswith((".py", ".sh")) for token in command)}
