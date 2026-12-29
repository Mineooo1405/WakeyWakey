"""The project queue: server-side state, rows, chains and transitions.

Phase 2 only: a submitted job becomes a row in ``pending``, ``ready`` or
``blocked`` and **nothing launches** — there is no dispatcher yet. Every write is
atomic (``write_json``: temp file + ``os.replace``) and leaves one line in
``queue.log`` and one in the audit log, so the dispatcher of phase 3 can pick the
state up without guessing.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from wakey import guard, project, state
from wakey.util import read_json, write_json

QUEUE_DIR = "queue"
PROJECTS_DIR = "projects"
STATUSES = ("pending", "ready", "blocked", "launching", "running",
            "done", "failed", "timed_out", "cancelled", "skipped", "unknown",
            "launch_failed")
ACTIVE = ("pending", "ready", "blocked", "launching", "running")
# "unknown" ends a row that finished with no exit code anywhere (container gone,
# no status-table row, no event); it is terminal but never a failure.
TERMINAL = ("done", "failed", "timed_out", "cancelled", "skipped", "unknown",
            "launch_failed")
LOG_MAX_BYTES = 20 * 1024 * 1024

Shell = Callable[[str], "tuple[int, str, str]"]
Args = Callable[[list[str]], "tuple[int, str, str]"]


class QueueError(Exception):
    """A submission, cancel or queue command the queue refuses."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if ts is None else ts))


def wakey_dir() -> Path:
    """The project's wakey dir on the server (``WAKEY_DIR`` or ``WAKEY_HOME/..``)."""
    raw = os.environ.get("WAKEY_DIR")
    if raw:
        return Path(raw).resolve()
    home = state.home()
    return home.parent if home.name == "state" else home


def queue_root(project_name: str) -> Path:
    return state.home() / QUEUE_DIR / project_name


def jobs_dir(project_name: str) -> Path:
    return queue_root(project_name) / "jobs"


def chains_dir(project_name: str) -> Path:
    return queue_root(project_name) / "chains"


def incoming_dir(project_name: str) -> Path:
    return queue_root(project_name) / "incoming"


def queue_log_path(project_name: str) -> Path:
    return queue_root(project_name) / "queue.log"


def paused_path(project_name: str) -> Path:
    return queue_root(project_name) / "paused"


def archive_dir(project_name: str, when: str) -> Path:
    return queue_root(project_name) / "archive" / when[:7]


def projects_dir() -> Path:
    return state.home() / PROJECTS_DIR


def config_path(project_name: str) -> Path:
    return projects_dir() / f"{project_name}.json"


def ensure_dirs(project_name: str) -> None:
    for directory in (projects_dir(), queue_root(project_name), jobs_dir(project_name),
                      chains_dir(project_name), incoming_dir(project_name),
                      queue_root(project_name) / "archive"):
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def new_job_id(project_name: str, *, now: float | None = None,
               token: str | None = None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(time.time() if now is None else now))
    return f"{project_name}-{stamp}-{(token or secrets.token_hex(2))[:4]}"


def _rotate_log(project_name: str, path: Path) -> "Path | None":
    """Move an oversized queue.log into archive/ (never truncate)."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= LOG_MAX_BYTES:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target_dir = archive_dir(project_name, time.strftime("%Y-%m", time.gmtime()))
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(target_dir, 0o700)
    except OSError:
        return None
    target = target_dir / f"queue-{stamp}.log"
    try:
        os.replace(path, target)
    except OSError:
        return None
    return target


def append_log(project_name: str, action: str, **fields: Any) -> None:
    """One JSON line per transition; append-only, 600, rotated at 20 MB."""
    path = queue_log_path(project_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log(project_name, path)
    row = {"at": iso(), "action": action, **{k: v for k, v in fields.items() if v is not None}}
    line = json.dumps(row, sort_keys=True) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def audit(action: str, target: str = "") -> None:
    """Server audit line (guard) with a local fallback for tests and laptops."""
    try:
        if guard.active():
            guard.audit(action, target)
            return
    except guard.Refused:
        pass
    path = state.home() / "audit.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{iso()} session={os.environ.get(state.ENV_SESSION) or 'terminal'} "
                     f"action={action} target={target}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------

def row_path(project_name: str, job_id: str) -> Path:
    return jobs_dir(project_name) / f"{job_id}.json"


def read_row(project_name: str, job_id: str) -> dict[str, Any]:
    row = read_json(row_path(project_name, job_id), {}) or {}
    if not row:
        raise QueueError(f"no job {job_id!r} in project {project_name!r}", 2)
    return row


def all_rows(project_name: str) -> list[dict[str, Any]]:
    """Every row in the project, oldest first; a broken row is skipped, not fatal."""
    rows: list[dict[str, Any]] = []
    directory = jobs_dir(project_name)
    if not directory.is_dir():
        return rows
    for path in sorted(directory.glob("*.json")):
        data = read_json(path, {}) or {}
        if isinstance(data, dict) and data.get("job_id"):
            rows.append(data)
    rows.sort(key=lambda row: (str(row.get("submitted_at") or ""), str(row.get("job_id"))))
    return rows


def write_row(row: dict[str, Any]) -> Path:
    project_name = str(row["project"])
    row["updated_at"] = iso()
    path = row_path(project_name, str(row["job_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, row)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def list_rows(project_name: str) -> list[dict[str, Any]]:
    directory = jobs_dir(project_name)
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        row = read_json(path, {}) or {}
        if row.get("job_id"):
            rows.append(row)
    rows.sort(key=lambda item: (str(item.get("submitted_at") or ""), str(item["job_id"])))
    return rows


def archive_row(project_name: str, job_id: str) -> Path:
    """Move one finished row into archive/<yyyy-mm>/rows/ (never deleted)."""
    path = row_path(project_name, job_id)
    target_dir = archive_dir(project_name, iso()[:7]) / "rows"
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except OSError:
        pass
    target = target_dir / path.name
    os.replace(path, target)
    return target


def default_project() -> str:
    """The only configured project, for commands that may omit --project."""
    try:
        names = sorted(path.stem for path in projects_dir().glob("*.json"))
    except OSError:
        names = []
    if len(names) == 1:
        return names[0]
    if not names:
        raise QueueError(f"no project configs in {projects_dir()}; run wakey project init",
                         2)
    raise QueueError(f"several projects ({', '.join(names)}); pass --project", 2)


def _transition(row: dict[str, Any], status: str, reason: str = "") -> dict[str, Any]:
    history = list(row.get("history") or [])
    history.append({"at": iso(), "status": status, "reason": reason})
    row = dict(row)
    row["status"] = status
    row["reason"] = reason
    row["history"] = history[-20:]
    return row


# ---------------------------------------------------------------------------
# spec validation
# ---------------------------------------------------------------------------

def _as_str_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise QueueError(f"spec.{name} must be a list of strings")
    return [item for item in value if item]


def _as_int_list(value: Any, name: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, int) for item in value):
        raise QueueError(f"spec.{name} must be a list of integers")
    return list(value)


def normalize_spec(config: dict[str, Any], spec: dict[str, Any], *,
                   now: float | None = None) -> dict[str, Any]:
    """Validate one submission and fill the recorded defaults."""
    if not isinstance(spec, dict):
        raise QueueError("spec must be a JSON object")
    if not project.submit_allowed(config):
        raise QueueError(
            f"refused: project {config.get('project')!r} has no submit rights "
            "(permissions.submit is false); the operator must widen it", 3)
    command = _as_str_list(spec.get("command"), "command")
    if not command:
        raise QueueError("spec.command is empty")
    name = str(spec.get("name") or "").strip()
    if not name:
        raise QueueError("spec.name is empty")
    try:
        container = project.container_name(config, name)
    except project.ProjectError as err:
        raise QueueError(f"spec.name {name!r}: {err}")
    family = project.family_for(config, spec.get("family") or None)
    gpus = _as_int_list(spec.get("gpus"), "gpus")
    allowed = config["gpus"]["allowed"]
    outside = [card for card in gpus if card not in allowed]
    if outside:
        raise QueueError(f"gpus {outside} are outside gpus.allowed {allowed}")
    env = spec.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                            for k, v in env.items()):
        raise QueueError("spec.env must map strings to strings")
    chain = str(spec.get("chain") or "").strip()
    deps = _as_str_list(spec.get("deps") or spec.get("after"), "deps")
    mode = str(spec.get("mode") or ("chain" if chain or deps else "agent"))
    if mode not in ("agent", "chain"):
        raise QueueError("spec.mode must be 'agent' or 'chain'")
    attempt = spec.get("attempt") if isinstance(spec.get("attempt"), int) else 1
    job_id = str(spec.get("job_id") or "").strip() or new_job_id(config["project"], now=now)
    if not job_id or "/" in job_id or job_id in (".", ".."):
        raise QueueError(f"bad job_id {job_id!r}")
    # submit-time expectation: free text for the checkpoint digest and the wall
    # time the job is expected to take (the clock fallback of the checkpoint)
    expect = " ".join(str(spec.get("expect") or "").split())[:400]
    expect_min = spec.get("expect_min")
    if expect_min is not None:
        try:
            expect_min = float(expect_min)
        except (TypeError, ValueError) as err:
            raise QueueError(f"spec.expect_min must be a number, got {expect_min!r}") from err
        if not (0 < expect_min <= 10080):
            raise QueueError("spec.expect_min must be between 0 and 10080 minutes")
    return {
        "job_id": job_id,
        "project": config["project"],
        "name": name,
        "family": family,
        "expect": expect,
        "expect_min": expect_min,
        "chain": chain,
        "deps": deps,
        "image": project.image_for(config, family),
        "command": command,
        "workdir": config["workdir"],
        "gpus": gpus,
        "timeout_min": int(spec.get("timeout_min") or project.timeout_for(config, family)),
        "env": env,
        "inputs": _as_str_list(spec.get("inputs"), "inputs") or list(config["inputs"]),
        "outputs": _as_str_list(spec.get("outputs"), "outputs") or list(config["outputs"]),
        "mode": mode,
        "attempt": attempt,
        "resubmitted_from": spec.get("resubmitted_from") or None,
        "submitted_by": str(spec.get("submitted_by") or ""),
        "submitted_at": str(spec.get("submitted_at") or iso(now)),
    }


def blocked_reason(result: dict[str, Any]) -> str:
    failures = [f"{check['name']}: {check['detail']}" for check in result.get("checks") or []
                if not check.get("ok")]
    if not result.get("ok") and not failures:
        failures.append(str(result.get("gpus", {}).get("verdict") or "preflight failed"))
    return "; ".join(failures[:3])


def plan_for(config: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any] | None:
    if not spec["gpus"]:
        return None
    plan = (config.get("plans") or {}).get(spec["family"]) or {}
    return {"family": spec["family"], "config_sha256": plan.get("config_sha256", ""),
            "approved_at": plan.get("approved_at", ""),
            "approved_by": plan.get("approved_by", "")}


# ---------------------------------------------------------------------------
# add / cancel / pause / status
# ---------------------------------------------------------------------------

def add_job(config: dict[str, Any], spec: dict[str, Any], preflight: dict[str, Any], *,
            wakey_dir_text: str, now: float | None = None) -> dict[str, Any]:
    """Record one submission. Never launches; the status is pending/ready/blocked."""
    project_name = config["project"]
    spec = normalize_spec(config, spec, now=now)
    ensure_dirs(project_name)
    wakey_dir_path = Path(wakey_dir_text or wakey_dir())
    ok, plan_reason = project.plan_check(config, spec["command"], spec["gpus"],
                                        spec["family"])
    if not ok:
        audit("queue-refuse", f"project={project_name} name={spec['name']} reason=plan")
        raise QueueError(f"refused: {plan_reason}", 3)
    if row_path(project_name, spec["job_id"]).exists():
        raise QueueError(f"job {spec['job_id']} already exists", 2)
    missing = [dep for dep in spec["deps"]
               if not row_path(project_name, dep).exists()]
    if missing:
        raise QueueError(f"spec.deps names unknown jobs {missing}", 2)
    dep_rows = {dep: read_row(project_name, dep) for dep in spec["deps"]}
    if not spec["chain"]:
        for item in dep_rows.values():
            if item.get("chain"):
                spec = {**spec, "chain": str(item["chain"])}
                break
    failed = [dep for dep, item in dep_rows.items()
              if item.get("status") in ("failed", "timed_out", "cancelled", "skipped",
                                        "launch_failed")]
    unknown = [dep for dep, item in dep_rows.items()
               if item.get("status") == "unknown"]
    waiting = [dep for dep, item in dep_rows.items()
               if item.get("status") not in TERMINAL]
    if not preflight.get("ok"):
        status, reason = "blocked", blocked_reason(preflight)
    elif failed:
        status, reason = "skipped", "a dependency did not finish: " + ", ".join(failed)
    elif unknown:
        # A dependency with no exit code is not a failure, but running this job
        # on top of it would be a guess; the user decides.
        status, reason = "blocked", "a dependency ended without an exit code: " + \
            ", ".join(unknown)
    elif waiting:
        status, reason = "pending", "waiting for " + ", ".join(waiting)
    else:
        status, reason = "ready", "preflight passed"
    row = {
        **spec,
        "status": status,
        "reason": reason,
        "plan": plan_for(config, spec),
        "preflight": {"ok": bool(preflight.get("ok")), "image": preflight.get("image", ""),
                      "timeout_min": preflight.get("timeout_min", 0),
                      "verdict": (preflight.get("gpus") or {}).get("verdict", ""),
                      "failures": [check["name"] for check in preflight.get("checks") or []
                                   if not check.get("ok")],
                      "argv": preflight.get("argv") or []},
        "container": project.container_name(config, spec["name"]),
        "launch": None,
        "history": [],
    }
    row = _transition(row, status, reason)
    path = write_row(row)
    write_json(config_path(project_name), config)
    try:
        os.chmod(config_path(project_name), 0o600)
    except OSError:
        pass
    append_log(project_name, "submit", job=spec["job_id"], status=status, reason=reason,
               name=spec["name"], family=spec["family"], gpus=spec["gpus"])
    audit("queue-submit", f"project={project_name} job={spec['job_id']} status={status}")
    if spec["chain"]:
        chain_add(project_name, spec["chain"], spec["job_id"])
    return {**row, "path": str(path), "wakey_dir": str(wakey_dir_path)}


def chain_add(project_name: str, chain: str, job_id: str) -> dict[str, Any]:
    path = chains_dir(project_name) / f"{chain}.json"
    data = read_json(path, {}) or {}
    members = list(data.get("members") or [])
    if job_id not in members:
        members.append(job_id)
    data = {"chain": chain, "project": project_name,
            "created_at": data.get("created_at") or iso(), "members": members,
            "updated_at": iso()}
    write_json(path, data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    append_log(project_name, "chain-add", chain=chain, job=job_id)
    return data


def chain_status(project_name: str, chain: str) -> dict[str, Any]:
    path = chains_dir(project_name) / f"{chain}.json"
    data = read_json(path, {}) or {}
    if not data:
        raise QueueError(f"no chain {chain!r} in project {project_name!r}", 2)
    members = []
    for job_id in data.get("members") or []:
        row = read_json(row_path(project_name, job_id), {}) or {"job_id": job_id,
                                                                "status": "missing"}
        members.append({"job_id": job_id, "status": row.get("status", "missing"),
                        "name": row.get("name", "")})
    states = {member["status"] for member in members}
    if states & {"failed", "timed_out", "launch_failed"}:
        state_name = "failed"
    elif "cancelled" in states:
        state_name = "cancelled"
    elif states <= set(TERMINAL):
        state_name = "done"
    elif states & {"running", "launching"}:
        state_name = "running"
    else:
        state_name = "pending"
    return {"chain": chain, "project": project_name, "state": state_name,
            "members": members}


def find_row(project_name: str, ref: str) -> dict[str, Any]:
    """A row by job id, or by job name when exactly one active row carries it.

    ``wakey cancel`` and ``wakey remote cancel`` take either form; a name that
    matches several active rows is refused so a typo cannot cancel the wrong job.
    """
    ref = str(ref or "").strip()
    if not ref:
        raise QueueError("empty job reference", 2)
    if row_path(project_name, ref).is_file():
        return read_row(project_name, ref)
    matches = [row for row in all_rows(project_name) if str(row.get("name") or "") == ref]
    if not matches:
        raise QueueError(f"no job or row named {ref!r} in project {project_name!r}", 2)
    active = [row for row in matches if row.get("status") not in TERMINAL]
    if len(active) > 1:
        raise QueueError(
            f"{ref!r} names {len(active)} active rows; pass the row id instead", 2)
    return active[0] if active else matches[-1]


def cancel_job(project_name: str, job_id: str, *, reason: str = "",
               now: float | None = None) -> dict[str, Any]:
    row = find_row(project_name, job_id)
    job_id = str(row.get("job_id") or job_id)
    if row.get("status") in TERMINAL:
        raise QueueError(f"job {job_id} is already {row['status']}", 1)
    # A running GPU row this queue did not launch belongs to the project watcher;
    # cancelling it would stop work we do not own (AGENTS 6.3/6.4).  CPU rows and
    # rows the daemon launched itself are ours to cancel.
    if (row.get("status") == "running" and (row.get("gpus") or [])
            and not row.get("launched_by")):
        raise QueueError(
            f"job {job_id} runs on GPUs and was not launched by this queue "
            "(watcher-owned); cancel refused", 3)
    flag = state.job_dir(job_id) / "CANCEL"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(json.dumps({"at": iso(now), "reason": reason or "user"}) + "\n",
                    encoding="utf-8")
    status = "cancelled" if row.get("status") in ("pending", "ready", "blocked") \
        else "cancel_requested"
    row = _transition(row, status, reason or "cancelled by user")
    write_row(row)
    append_log(project_name, "cancel", job=job_id, status=status, reason=reason)
    audit("queue-cancel", f"project={project_name} job={job_id} status={status}")
    return row


def pause(project_name: str, *, reason: str = "", now: float | None = None) -> dict[str, Any]:
    ensure_dirs(project_name)
    data = {"paused": True, "at": iso(now), "reason": reason or "user",
            "session": os.environ.get(state.ENV_SESSION) or "terminal"}
    write_json(paused_path(project_name), data)
    append_log(project_name, "pause", reason=reason)
    audit("queue-pause", f"project={project_name}")
    return data


def resume(project_name: str, *, reason: str = "", now: float | None = None) -> dict[str, Any]:
    ensure_dirs(project_name)
    data = {"paused": False, "at": iso(now), "reason": reason or "user",
            "session": os.environ.get(state.ENV_SESSION) or "terminal"}
    write_json(paused_path(project_name), data)
    append_log(project_name, "resume", reason=reason)
    audit("queue-resume", f"project={project_name}")
    return data


def is_paused(project_name: str) -> bool:
    data = read_json(paused_path(project_name), {}) or {}
    return bool(data.get("paused"))


def summary(project_name: str) -> dict[str, Any]:
    rows = list_rows(project_name)
    counts = {status: 0 for status in STATUSES}
    for row in rows:
        counts[str(row.get("status") or "unknown")] = \
            counts.get(str(row.get("status") or "unknown"), 0) + 1
    chains = []
    directory = chains_dir(project_name)
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            data = read_json(path, {}) or {}
            if data.get("chain"):
                chains.append(chain_status(project_name, str(data["chain"])))
    return {"project": project_name, "queue_dir": str(queue_root(project_name)),
            "paused": is_paused(project_name), "counts": counts, "jobs": rows,
            "chains": chains}


def find_job(project_name: str, job_id: str) -> dict[str, Any]:
    return read_row(project_name, job_id)


def render_status(data: dict[str, Any], *, job_id: str = "") -> str:
    lines = [f"project: {data['project']}  queue: {data['queue_dir']}  "
             f"paused: {'yes' if data['paused'] else 'no'}"]
    counts = data["counts"]
    order = [name for name in STATUSES if counts.get(name)]
    lines.append("  ".join(f"{name}={counts[name]}" for name in order) or "empty queue")
    jobs = data["jobs"]
    if job_id:
        jobs = [row for row in jobs if row.get("job_id") == job_id]
    for row in jobs:
        gpus = ",".join(str(card) for card in row.get("gpus") or []) or "cpu"
        lines.append(f"  {row['job_id']:<28} {str(row.get('status')):<10} "
                     f"{str(row.get('family')):<14} gpus {gpus:<8} "
                     f"{row.get('name', '')}"
                     + (f"  -- {row['reason']}" if row.get("reason") else ""))
    for chain in data.get("chains") or []:
        members = " -> ".join(f"{m['job_id']}[{m['status']}]" for m in chain["members"])
        lines.append(f"  chain {chain['chain']}: {chain['state']}  {members}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# submission from the laptop: upload one envelope, let the server add the row
# ---------------------------------------------------------------------------

def envelope(config: dict[str, Any], spec: dict[str, Any]) -> bytes:
    return json.dumps({"config": config, "spec": spec}, sort_keys=True,
                      indent=2).encode("utf-8")


def upload_script(project_name: str, job_id: str, payload_b64: str) -> str:
    target = incoming_dir(project_name) / f"{job_id}.json"
    return ("mkdir -p %s && printf %%s %s | base64 -d > %s && chmod 600 %s"
            % (_q(incoming_dir(project_name)), _q(payload_b64), _q(target), _q(target)))


def _q(text: Any) -> str:
    import shlex
    return shlex.quote(str(text))


def submit(shell: Shell, run: Args, config: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Upload the envelope over *shell*, add the row with *run*, return its JSON."""
    import base64
    if not project.submit_allowed(config):
        raise QueueError(
            f"refused: project {config.get('project')!r} has no submit rights "
            "(permissions.submit is false); the operator must widen it", 3)
    payload = envelope(config, spec)
    job_id = str(spec["job_id"])
    project_name = config["project"]
    uploaded = shell(upload_script(project_name, job_id,
                                   base64.b64encode(payload).decode("ascii")))
    rc, out, err = uploaded
    if int(rc) != 0:
        raise QueueError(f"upload failed (exit {rc}): {(err or out or '').strip()[:400]}", 1)
    path = str(incoming_dir(project_name) / f"{job_id}.json")
    rc, out, err = run(["queue", "add", "--file", path, "--json"])
    if int(rc) != 0:
        raise QueueError((err or out or "queue add failed").strip()[:800], int(rc))
    text = (out or "").strip()
    if not text:
        raise QueueError("queue add printed nothing", 1)
    for candidate in (text, text.splitlines()[-1]):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise QueueError(f"queue add returned no JSON: {text[:400]}", 1)


def add_from_file(path: str) -> dict[str, Any]:
    """Server side: read one uploaded envelope and record the job."""
    data = read_json(path, {}) or {}
    if not data.get("config") or not data.get("spec"):
        raise QueueError(f"{path} is not a submit envelope (config + spec)")
    config = project.normalize(data["config"])
    spec = data["spec"]
    spec.setdefault("project", config["project"])
    if spec["project"] != config["project"]:
        raise QueueError("the envelope mixes two projects")
    spec = normalize_spec(config, spec)
    from wakey import preflight as preflight_mod
    result = preflight_mod.run(lambda script: _server_shell(script), config,
                               spec["command"], spec["name"], gpus=spec["gpus"],
                               wakey_dir=str(wakey_dir()), family=spec["family"],
                               inputs=spec["inputs"], outputs=spec["outputs"],
                               env=spec["env"])
    return add_job(config, spec, result, wakey_dir_text=str(wakey_dir()))


def _server_shell(script: str) -> "tuple[int, str, str]":
    """Read-only preflight commands run directly on the server."""
    import subprocess
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                          timeout=120)
    return proc.returncode, proc.stdout, proc.stderr
