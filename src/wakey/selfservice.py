"""Project-agent self service: bring coverage up and add job families.

The local CLI is the operator-facing entry point; project agents get two
high-level operations instead of a list of remote commands:

``wakey up --project P``
    validate the workspace config, publish an allowed change, ensure one
    observe-only daemon, register this live session and confirm the plugin
    stream before saying ``coverage ready``.

``wakey family add --project P --match PREFIX ...``
    edit the local project config, publish it through the same allowlist and
    wait for the running observer to adopt it at a tick boundary.

No operation here writes to the lab except through wakey's declared files
(project config, audit log and the daemon launcher).  A project agent cannot
stop a daemon, change mounts/GPU/wake policy, run a job or launch smoke rows.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable

from wakey import archives, checkpoint, configchange, health, pinning, project, state
from wakey import remote as remote_mod
from wakey.util import read_json


class SelfServiceError(RuntimeError):
    """A self-service call did not reach a confirmed ready state."""


class FamilyError(SelfServiceError):
    """Invalid or conflicting ``wakey family add`` arguments."""


WAIT_DEFAULT = 20.0
INTERVAL_DEFAULT = 0.25


@dataclass(frozen=True)
class Context:
    project: str
    cwd: Path
    home: Path
    path: Path
    config: dict[str, Any]
    workspace: str
    remote: str
    session: str


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _resolve(project_name: str, cwd: str | Path | None = None,
             home: str | Path | None = None) -> Context:
    root = Path(home).resolve() if home is not None else state.home()
    here = Path(cwd or os.getcwd()).resolve()
    path = project.find(here)
    if path is None:
        raise SelfServiceError(
            f"project {project_name}: no {project.FILE_NAME} in {here} or its parents; "
            f"next: create {here / project.FILE_NAME} (observe-only template in "
            f"docs/self-service.md), then run `wakey up --project {project_name}` again")
    try:
        config = project.load(path)
    except (project.ProjectError, OSError) as err:
        raise SelfServiceError(f"invalid {project.FILE_NAME}: {err}") from err
    declared = str(config.get("project") or "")
    if declared != project_name:
        raise SelfServiceError(
            f"{path} declares project {declared!r}, not {project_name!r}")
    workspace = pinning._workspace_from_target(config.get("target"))
    if not workspace:
        raise SelfServiceError(f"project {project_name} has no workspace in target")
    if pinning.normalize_workspace(str(here)) != pinning.normalize_workspace(workspace):
        raise SelfServiceError(
            f"project {project_name} workspace is {workspace}; run from that workspace "
            f"(current cwd {here})")
    session = str(os.environ.get(state.ENV_SESSION) or "").strip()
    if not session:
        raise SelfServiceError(f"session is required (set {state.ENV_SESSION})")
    remote_name = str(config.get("remote") or "")
    if not remote_name:
        raise SelfServiceError(f"project {project_name} has no remote in its config")
    return Context(project_name, here, root, Path(path), config, workspace,
                    remote_name, session)


def _check_live(ctx: Context) -> None:
    """Refuse before any remote action when this is not the project's live session."""
    try:
        loaded = read_json(ctx.home / pinning.PLUGIN_STATE_FILE, {}) or {}
        data = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError) as err:
        raise SelfServiceError(f"cannot read plugin live snapshot: {err}") from err
    ok, reason = pinning.check_pin(
        ctx.project, ctx.session, data=data, home=ctx.home,
        workspace=ctx.workspace)
    if not ok:
        raise SelfServiceError(reason)


def _audit_local(home: Path, action: str, project_name: str,
                 target: str, session: str, detail: str = "") -> Path:
    """Append to the local WAKEY_HOME audit, including refused/repeated calls."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "audit.log"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    safe_action = re.sub(r"[^a-z0-9._-]+", "_", action.lower())
    safe_target = re.sub(r"[^A-Za-z0-9._:/\\-]+", "_", target)
    clean = _one_line(detail)
    line = (f"{stamp} session={session or '-'} action={safe_action} "
            f"target={safe_target}" + (f" detail={clean}" if clean else "") + "\n")
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
    return path


def _remote_audit(ctx: Context, action: str) -> None:
    """Every authenticated self-service call leaves a lab audit line too."""
    try:
        remote_mod.audit_agent_call(ctx.remote, action, ctx.project, ctx.session)
    except Exception as exc:  # RemoteError or transport error
        raise SelfServiceError(f"cannot audit {action}: {_one_line(exc)}") from exc


def _fetch_checked(ctx: Context) -> bytes | None:
    try:
        return remote_mod.fetch_project_config(ctx.remote, ctx.project)
    except Exception as exc:
        raise SelfServiceError(f"cannot read lab project config: {_one_line(exc)}") from exc


def bootstrap_refusal(config: dict[str, Any]) -> str:
    """Local-only safety rules for the very first lab config of a project.

    The first publication grants no execution powers at all.  Widening an
    existing project remains an operator action; an agent cannot bootstrap a
    launcher, a mount or a queue right.
    """
    prefix = str((config.get("container") or {}).get("prefix") or "")
    if len(prefix) < 3:
        return (f"new-project bootstrap refuses prefix {prefix!r}: it is too short; "
                "it must be at least 3 characters and end with '_'")
    if not prefix.endswith("_"):
        return (f"new-project bootstrap refuses prefix {prefix!r}: it does not end with '_'; "
                "prefix must be at least 3 characters and end with '_'")
    if (config.get("gpus") or {}).get("allowed") or (config.get("plans") or {}):
        return ("new-project bootstrap refuses GPU launch: gpus.allowed and plans must be empty")
    mounts = config.get("mounts") or {}
    if mounts.get("ro") or mounts.get("rw") or mounts.get("rw_by_family"):
        return "new-project bootstrap refuses mounts: the first lab config must have no mounts"
    if project.submit_allowed(config):
        return ("new-project bootstrap refuses submit rights: permissions.submit must be "
                "false for the first lab config")
    return ""


def bootstrap_conflict_refusal(config: dict[str, Any], other_prefixes: dict[str, str],
                               containers: list[str]) -> str:
    """Lab-only safety rules: a new prefix must be disjoint and unused."""
    prefix = str((config.get("container") or {}).get("prefix") or "")
    for other in sorted(other_prefixes):
        other_prefix = str(other_prefixes[other] or "")
        # Both directions matter: "new_" overlaps an existing "new_lab_" and
        # "n_" overlaps "new_"; selecting the shortest or longest is not enough.
        if prefix.startswith(other_prefix) or other_prefix.startswith(prefix):
            return (f"new-project bootstrap refuses prefix {prefix!r}: it overlaps "
                    f"project {other!r} prefix {other_prefix!r} on the lab")
    for container in sorted(containers):
        if container.startswith(prefix):
            return (f"new-project bootstrap refuses prefix {prefix!r}: container "
                    f"{container!r} already exists on the lab")
    return ""


def _lab_project_prefixes(ctx: Context) -> dict[str, str]:
    try:
        inventory = remote_mod.list_project_configs(ctx.remote)
    except Exception as exc:
        raise SelfServiceError(
            f"cannot verify lab project prefixes for {ctx.remote}: {_one_line(exc)}") from exc
    found: dict[str, str] = {}
    for name, raw in inventory.items():
        try:
            other = project.normalize(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, project.ProjectError) as exc:
            raise SelfServiceError(
                f"cannot verify prefix overlap: lab project config {name!r} is invalid "
                f"({_one_line(exc)}); refusing to overwrite or guess") from exc
        found[name] = str(other["container"]["prefix"])
    return found


def _sync_config(ctx: Context, *, allow_bootstrap: bool = False) -> dict[str, Any]:
    """Push the local config only when its bytes differ, with a change allowlist.

    ``allow_bootstrap`` is passed only by ``up``.  With no server baseline it
    may create the first config after the observe-only safety checks and the
    lab prefix/container collision checks.  ``family add`` never bootstraps.
    """
    raw = ctx.path.read_bytes()
    old_raw = _fetch_checked(ctx)
    uploaded = False
    if old_raw is None:
        if not allow_bootstrap:
            raise SelfServiceError(
                f"project {ctx.project} has no lab config to diff against; "
                "only `wakey up` may publish a safe observe-only first config")
        blocked = bootstrap_refusal(ctx.config)
        if blocked:
            raise SelfServiceError(blocked)
        prefixes = _lab_project_prefixes(ctx)
        try:
            containers = remote_mod.list_container_names(ctx.remote)
        except Exception as exc:
            raise SelfServiceError(
                f"cannot verify lab containers for prefix {ctx.config['container']['prefix']!r}: "
                f"{_one_line(exc)}") from exc
        blocked = bootstrap_conflict_refusal(ctx.config, prefixes, containers)
        if blocked:
            raise SelfServiceError(blocked)
        try:
            remote_mod.create_project_config(ctx.remote, ctx.project, raw)
        except Exception as exc:
            raise SelfServiceError(f"cannot create first lab project config: {_one_line(exc)}") from exc
        uploaded = True
        check = _fetch_checked(ctx)
        if check != raw:
            raise SelfServiceError("sha256 check after config upload did not match local bytes")
        return {"uploaded": uploaded, "sha256": hashlib.sha256(raw).hexdigest(),
                "bootstrapped": True}
    if old_raw != raw:
        try:
            old = project.normalize(json.loads(old_raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, project.ProjectError) as exc:
            raise SelfServiceError(
                f"lab project config is invalid; refusing to overwrite it: {_one_line(exc)}") from exc
        blocked = configchange.refusal(old, ctx.config)
        if blocked:
            raise SelfServiceError(
                f"{blocked}; lab config was not changed (only families/family_match/"
                "default_family are project-agent fields)")
    if old_raw != raw:
        try:
            remote_mod.upload_project_config(ctx.remote, ctx.project, raw)
        except Exception as exc:
            raise SelfServiceError(f"cannot publish project config: {_one_line(exc)}") from exc
        uploaded = True
        check = _fetch_checked(ctx)
        if check != raw:
            raise SelfServiceError("sha256 check after config upload did not match local bytes")
    return {"uploaded": uploaded, "sha256": hashlib.sha256(raw).hexdigest()}


def _rows(ctx: Context) -> list[dict[str, Any]]:
    try:
        rows = remote_mod.daemon_status_rows(ctx.remote, ctx.project)
    except Exception as exc:
        raise SelfServiceError(f"cannot read {ctx.project} daemon status: {_one_line(exc)}") from exc
    return [row for row in rows if str(row.get("project") or "") == ctx.project]


def _non_observer(row: dict[str, Any]) -> bool:
    """Only observer modes are safe for project agents (never smoke-only launcher)."""
    return row.get("pid_alive") is True and str(row.get("mode") or "") not in ("observe", "shadow")


def _wait_daemon(ctx: Context, daemon_id: str, sha: str, *, wait_s: float,
                 interval: float, sleep: Callable[[float], None],
                 clock: Callable[[], float]) -> dict[str, Any]:
    deadline = clock() + max(0.0, float(wait_s))
    last = f"daemon {daemon_id} has no heartbeat yet"
    while True:
        row = next((item for item in _rows(ctx)
                    if str(item.get("id") or "") == daemon_id), None)
        if row is None:
            last = f"daemon {daemon_id} has no heartbeat yet"
        elif row.get("pid_alive") is not True:
            last = (f"daemon {daemon_id} is not alive "
                    f"(status {row.get('status') or 'unknown'})")
        elif row.get("reload_error"):
            raise SelfServiceError(f"daemon {daemon_id} reload failed: {row.get('reload_error')}")
        elif row.get("config_sha256") == sha:
            return row
        else:
            last = (f"daemon {daemon_id} has not loaded config sha256 {sha[:12]} "
                    f"(generation {row.get('config_generation') or '?'})")
        now = clock()
        if now >= deadline:
            raise SelfServiceError(last)
        sleep(max(0.0, min(float(interval), deadline - now)))


def _build_report(row: dict[str, Any]) -> list[str]:
    """Show which pinned archive the reused observer runs vs this laptop build.

    An old observer stays alive: the warning is informational, never a signal
    or a reason to start a second daemon.
    """
    running = str(row.get("build") or "").strip().lower()[:12]
    current = str(archives.current_build_id() or "").strip().lower()[:12]
    if running and current:
        status = "current" if running == current else "outdated"
    else:
        status = "unknown"
    return [f"running build: {running or 'unknown'}",
            f"current build: {current or 'unknown'}",
            f"build: {status}"]


def _rules_report(config: dict[str, Any]) -> list[str]:
    """One line for the rules that will run, and a warning for a coverage gap."""
    from wakey import rules as rules_mod

    normalized = project.monitor_rules(config)
    summary = rules_mod.rules_summary(normalized)
    lines = [f"rules: {summary or 'none'}"]
    if (rules_mod.enabled_rule(normalized, "stall") is None
            and rules_mod.enabled_rule(normalized, "log_silent") is None):
        lines.append("warning: neither stall nor log_silent is enabled; "
                     "a hung container will not wake anyone")
    return lines


def _coverage_problem(report: health.HealthReport, ctx: Context) -> str:
    metrics = list(report.metrics)
    problems = list(report.problems)
    relevant = [item for item in problems
                if item.startswith(f"pin {ctx.project}")
                or item.startswith(f"daemon {ctx.project}")
                or item.startswith(f"stream {ctx.remote}")
                or item.startswith("plugin")]
    if relevant:
        return relevant[0]
    pin_token = f"pin={ctx.project}:live"
    if pin_token not in metrics:
        metric = next((m for m in metrics if m.startswith(f"pin={ctx.project}:")), "")
        return (next((p for p in problems if p.startswith(f"pin {ctx.project}")), "")
                or f"{metric or f'pin {ctx.project}'} is not live")
    daemon_prefix = f"daemon={ctx.project}:alive"
    if not any(m == daemon_prefix or m.startswith(daemon_prefix + ",") for m in metrics):
        metric = next((m for m in metrics if m.startswith(f"daemon={ctx.project}:")), "")
        return (next((p for p in problems if p.startswith(f"daemon {ctx.project}")), "")
                or f"daemon {ctx.project} is not reported alive ({metric or 'no snapshot'})")
    stream = next((m for m in metrics if m.startswith(f"stream={ctx.remote}:")), "")
    if not stream:
        return f"stream {ctx.remote}: no connection snapshot"
    status = stream.split(f"stream={ctx.remote}:", 1)[1].split(",", 1)[0]
    if status not in ("stable", "connected"):
        return f"stream {ctx.remote}: {status}"
    return ""


def _wait_coverage(ctx: Context, *, wait_s: float, interval: float,
                   sleep: Callable[[float], None],
                   clock: Callable[[], float]) -> None:
    deadline = clock() + max(0.0, float(wait_s))
    last = "plugin has not published a fresh coverage snapshot"
    while True:
        try:
            report = health.assess_home(ctx.home)
        except Exception as exc:  # malformed telemetry must not crash the CLI
            last = f"cannot assess plugin health: {_one_line(exc)}"
        else:
            problem = _coverage_problem(report, ctx)
            if not problem:
                return
            last = problem
        now = clock()
        if now >= deadline:
            raise SelfServiceError(last)
        sleep(max(0.0, min(float(interval), deadline - now)))


def up(project_name: str, *, cwd: str | Path | None = None,
       home: str | Path | None = None, wait_s: float = WAIT_DEFAULT,
       interval: float = INTERVAL_DEFAULT, sleep: Callable[[float], None] = time.sleep,
       clock: Callable[[], float] = time.monotonic) -> str:
    """Bring one project's observer coverage up; return the exact success line."""
    root = Path(home).resolve() if home is not None else state.home()
    session = str(os.environ.get(state.ENV_SESSION) or "").strip()
    try:
        _audit_local(root, "up", project_name, f"project:{project_name}", session)
    except OSError as exc:
        raise SelfServiceError(f"cannot write local audit log: {_one_line(exc)}") from exc
    try:
        return _up_flow(project_name, cwd, root, wait_s=wait_s, interval=interval,
                        sleep=sleep, clock=clock)
    except SelfServiceError as exc:
        try:
            _audit_local(root, "up-refused", project_name, f"project:{project_name}",
                         session, str(exc))
        except OSError:
            pass
        raise


def _up_flow(project_name: str, cwd: str | Path | None, root: Path, *,
             wait_s: float, interval: float, sleep: Callable[[float], None],
             clock: Callable[[], float]) -> str:
    ctx = _resolve(project_name, cwd, root)
    _check_live(ctx)
    _remote_audit(ctx, "up")
    rows = _rows(ctx)
    alive = [row for row in rows if row.get("pid_alive") is True]
    unsafe = next((row for row in alive if _non_observer(row)), None)
    if unsafe is not None:
        raise SelfServiceError(
            f"daemon {unsafe.get('id')} is alive in mode {unsafe.get('mode')}; "
            "project agents may not stop it or start a launcher")
    # Leave a running smoke-only daemon (and even its config) untouched.  The
    # check above precedes any upload, start or registration.
    synced = _sync_config(ctx, allow_bootstrap=True)
    if alive:
        current = sorted(alive, key=lambda row: str(row.get("id") or ""))[-1]
        daemon_id = str(current.get("id") or "")
        if not daemon_id:
            raise SelfServiceError("an alive daemon heartbeat has no id")
    else:
        try:
            started = remote_mod.start_daemon(
                ctx.remote, project=project_name, shadow=False, mode="observe")
        except Exception as exc:
            raise SelfServiceError(f"cannot start observer daemon: {_one_line(exc)}") from exc
        daemon_id = str(started.get("job_id") or "")
        if not daemon_id:
            raise SelfServiceError("daemon launcher returned no id")
    row = _wait_daemon(ctx, daemon_id, synced["sha256"], wait_s=wait_s,
                       interval=interval, sleep=sleep, clock=clock)
    if row.get("mode") not in ("observe", "shadow"):
        raise SelfServiceError(
            f"daemon {daemon_id} mode {row.get('mode')} is not an observer mode")
    try:
        pinning.register(project_name, ctx.session, now=time.time(),
                         home=ctx.home, cwd=str(ctx.cwd))
    except Exception as exc:
        raise SelfServiceError(f"cannot register this session: {_one_line(exc)}") from exc
    _wait_coverage(ctx, wait_s=wait_s, interval=interval, sleep=sleep, clock=clock)
    return "\n".join(["coverage ready", *_build_report(row), *_rules_report(ctx.config)])


def _family_name(prefix: str) -> str:
    name = re.sub(r"[^a-z0-9_-]+", "_", prefix.lower()).strip("_-")
    digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:8]
    if not name:
        name = "prefix_" + digest
    if not re.match(r"^[a-z0-9]", name):
        name = "prefix_" + digest
    if len(name) > 32:
        # Keep a short readable stem and a deterministic suffix for uniqueness.
        name = name[:23].rstrip("_-") + "_" + digest
    if not project.PROJECT_RE.fullmatch(name):
        raise FamilyError(f"cannot derive a family name from prefix {prefix!r}")
    return name


def add_family_config(config: dict[str, Any], match: str, *,
                      steps: int | None = None, expect_min: float | None = None,
                      progress_at: float | None = None,
                      progress_regex: str | None = None) -> tuple[dict[str, Any], str, str]:
    """Pure family edit: return (normalized config, family name, literal pattern).

    ``match`` is a literal job-name prefix after ``da_``; it is escaped into a
    regex and prepended so the new rule wins over older broader patterns.
    Existing rows are not rewritten.  A new family has progress disabled unless
    ``progress_at`` is supplied; absent progress settings never inherit the old
    generic 25% default.
    """
    prefix = str(match or "")
    if not prefix or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-" for ch in prefix):
        raise FamilyError("--match must be a non-empty literal prefix of a job name after da_")
    try:
        cfg = project.normalize(config)
    except project.ProjectError as exc:
        raise FamilyError(str(exc)) from exc
    if steps is not None and int(steps) <= 0:
        raise FamilyError("steps must be a positive integer")
    if expect_min is not None and (not math.isfinite(float(expect_min)) or float(expect_min) <= 0):
        raise FamilyError("expect_min must be a positive finite number")
    if expect_min is not None and float(expect_min) > 5040:
        raise FamilyError("--expect-min is too large for the default timeout; keep it <= 5040")
    if progress_at is not None and not (math.isfinite(float(progress_at)) and 0 <= float(progress_at) <= 1):
        raise FamilyError("progress_at must be a fraction in [0, 1]")
    pattern = "^" + re.escape(prefix)
    existing_row = next((row for row in cfg["family_match"] if row.get("pattern") == pattern), None)
    family = str(existing_row.get("family")) if existing_row else _family_name(prefix)
    families = cfg["families"]
    existing = families.get(family)
    if existing is not None and existing_row is None:
        raise FamilyError(
            f"family {family!r} already exists without a rule for {pattern}; "
            "choose a different --match prefix instead of reusing its allocation")
    if existing is None:
        entry: dict[str, Any] = {
            "timeout_min": max(60, int(math.ceil(float(expect_min) * 2)))
            if expect_min is not None else 60,
            "output_gb": 5.0, "max_concurrent": 1,
            "progress_check_at": float(progress_at) if progress_at is not None else 0.0,
        }
    else:
        entry = dict(existing)
    if steps is not None:
        entry["total_steps"] = int(steps)
    if expect_min is not None:
        entry["expect_min"] = float(expect_min)
    if progress_at is not None:
        entry["progress_check_at"] = float(progress_at)
    if progress_regex is not None:
        entry["progress_regex"] = str(progress_regex)
    if float(entry.get("progress_check_at") or 0.0) > 0 and not entry.get("progress_regex"):
        # Make the standard WAKEY line explicit instead of relying on a parser
        # fallback.  A bare "50%" does not contain the named step group.
        entry["progress_regex"] = checkpoint.STANDARD_PROGRESS_RE.pattern
    if progress_regex is not None and not str(progress_regex).strip():
        entry.pop("progress_regex", None)
    if progress_regex is not None and float(entry.get("progress_check_at") or 0.0) <= 0:
        raise FamilyError("--progress-regex needs --progress-at with a fraction in (0, 1]")
    families[family] = entry
    if existing_row is None:
        cfg["family_match"].insert(0, {"pattern": pattern, "family": family})
    try:
        normalized = project.normalize(cfg)
    except project.ProjectError as exc:
        raise FamilyError(str(exc)) from exc
    return normalized, family, pattern


def family_add(project_name: str, match: str, *, steps: int | None = None,
               expect_min: float | None = None, progress_at: float | None = None,
               progress_regex: str | None = None, cwd: str | Path | None = None,
               home: str | Path | None = None, wait_s: float = WAIT_DEFAULT,
               interval: float = INTERVAL_DEFAULT, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> str:
    """Edit, publish and confirm a family without restarting the observer."""
    root = Path(home).resolve() if home is not None else state.home()
    session = str(os.environ.get(state.ENV_SESSION) or "").strip()
    try:
        _audit_local(root, "family-add", project_name, f"project:{project_name}", session)
    except OSError as exc:
        raise SelfServiceError(f"cannot write local audit log: {_one_line(exc)}") from exc
    try:
        return _family_add_flow(
            project_name, match, cwd, root, steps=steps, expect_min=expect_min,
            progress_at=progress_at, progress_regex=progress_regex,
            wait_s=wait_s, interval=interval, sleep=sleep, clock=clock)
    except SelfServiceError as exc:
        try:
            _audit_local(root, "family-add-refused", project_name,
                         f"project:{project_name}", session, str(exc))
        except OSError:
            pass
        raise


def _family_add_flow(project_name: str, match: str, cwd: str | Path | None, root: Path, *,
                     steps: int | None, expect_min: float | None,
                     progress_at: float | None, progress_regex: str | None,
                     wait_s: float, interval: float, sleep: Callable[[float], None],
                     clock: Callable[[], float]) -> str:
    ctx = _resolve(project_name, cwd, root)
    _check_live(ctx)
    _remote_audit(ctx, "family-add")
    updated, family, pattern = add_family_config(
        ctx.config, match, steps=steps, expect_min=expect_min,
        progress_at=progress_at, progress_regex=progress_regex)
    try:
        project.save(ctx.path, updated)
        reloaded = project.load(ctx.path)
    except (OSError, project.ProjectError) as exc:
        raise SelfServiceError(f"cannot save local project config: {_one_line(exc)}") from exc
    ctx = Context(ctx.project, ctx.cwd, ctx.home, ctx.path, reloaded, ctx.workspace,
                  ctx.remote, ctx.session)
    synced = _sync_config(ctx)
    rows = _rows(ctx)
    alive = [row for row in rows if row.get("pid_alive") is True]
    unsafe = next((row for row in alive if _non_observer(row)), None)
    if unsafe is not None:
        raise SelfServiceError(
            f"family {family} saved and published, but daemon {unsafe.get('id')} is "
            f"mode {unsafe.get('mode')}; it was not stopped")
    if not alive:
        return f"family {family}: saved (pattern {pattern}); observer not running — run wakey up"
    current = sorted(alive, key=lambda row: str(row.get("id") or ""))[-1]
    daemon_id = str(current.get("id") or "")
    row = _wait_daemon(ctx, daemon_id, synced["sha256"], wait_s=wait_s,
                       interval=interval, sleep=sleep, clock=clock)
    return (f"family {family}: saved (pattern {pattern}); daemon {daemon_id} "
            f"reloaded config generation {row.get('config_generation')}")
