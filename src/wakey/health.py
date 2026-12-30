"""One-line laptop health from the DSH plugin's persisted telemetry."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time
from pathlib import Path
from typing import Any

STALE_AFTER_S = 10 * 60.0
STARTUP_GRACE_S = 2 * 60.0
_PLUGIN_STATE = "wakey-plugin-state.json"
_DELIVERY_LOG_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\s+(?:followup|steer):\s"
)


@dataclass(frozen=True)
class HealthReport:
    ok: bool
    problems: tuple[str, ...]
    metrics: tuple[str, ...]
    starting: bool = False

    def line(self) -> str:
        body = " ".join(self.metrics)
        if self.ok:
            return f"{'STARTING' if self.starting else 'OK'} {body}"
        return f"PROBLEM {'; '.join(self.problems)} | {body}"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _ms(value: Any) -> float | None:
    """Parse epoch seconds/milliseconds or an ISO timestamp into epoch ms."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        return number if number >= 1e11 else number * 1000.0
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        number = float(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp() * 1000.0
    if number <= 0:
        return None
    return number if number >= 1e11 else number * 1000.0


def format_age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{sec}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes}m"


def _iso_ms(value: float | None) -> str:
    if value is None or value <= 0:
        return "never"
    return datetime.fromtimestamp(value / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _norm_path(value: str) -> str:
    return value.replace("\\", "/").rstrip("/").lower()


def last_delivery_from_log(path: Path) -> float | None:
    """Fallback for state written before lastDeliveryAt was persisted."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 131072))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        match = _DELIVERY_LOG_LINE.match(line)
        if match:
            return _ms(match.group(1))
    return None


def assess(
    plugin_state: Any,
    pins: Any,
    remotes: Any = None,
    *,
    now_ms: float | None = None,
    last_delivery_fallback: float | None = None,
) -> HealthReport:
    """Assess persisted bridge state without running any remote or lab command."""
    stamp = float(now_ms) if now_ms is not None else time.time() * 1000.0
    data = _mapping(plugin_state)
    pins_map = _mapping(pins)
    remote_doc = _mapping(remotes)
    remotes_map = _mapping(remote_doc.get("remotes", remote_doc))
    health = _mapping(data.get("health"))
    problems: list[str] = []
    metrics: list[str] = []
    starting = False

    updated = _ms(health.get("updatedAt"))
    if updated is None:
        problems.append("plugin: no health telemetry (app restart with the updated plugin needed)")
        metrics.append("plugin=no-telemetry")
    else:
        plugin_age = max(0.0, (stamp - updated) / 1000.0)
        metrics.append(f"plugin_age={format_age(plugin_age)}")
        if plugin_age > STALE_AFTER_S:
            problems.append(f"plugin: telemetry is {format_age(plugin_age)} old (>10m)")

    daemons = _mapping(health.get("daemons"))
    started = _ms(health.get("startedAt"))
    first_keepalive = _ms(health.get("lastKeepaliveAt"))
    awaiting_first_keepalive = started is not None and first_keepalive is None
    if awaiting_first_keepalive:
        startup_age = max(0.0, (stamp - started) / 1000.0)
        if startup_age <= STARTUP_GRACE_S:
            starting = True
            metrics.append("daemon=starting")
        else:
            metrics.append("daemon=none")
            problems.append("daemon: no keepalive within 2m startup grace")
    elif not daemons:
        metrics.append("daemon=none")
        problems.append("daemon: no heartbeat snapshot")
    else:
        for project, raw in sorted(daemons.items()):
            row = _mapping(raw)
            status = str(row.get("status") or "").strip().lower()
            # A planned stop is not a failure once the project has no route.
            # Keep a stopped daemon with a route, any crash, and all untracked
            # states in the normal health checks.
            if status == "stopped" and project not in pins_map:
                metrics.append(f"daemon={project}:retired")
                continue
            last_tick = _ms(row.get("last_tick_at"))
            age = max(0.0, (stamp - last_tick) / 1000.0) if last_tick is not None else None
            alive = row.get("pid_alive") is True and status != "stopped"
            state = "alive" if alive else ("stopped" if status == "stopped" else "dead")
            metrics.append(f"daemon={project}:{state},tick_age={format_age(age)}")
            if not alive:
                problems.append(f"daemon {project}: not alive")
            if age is None:
                problems.append(f"daemon {project}: last tick age is unknown")
            elif age > STALE_AFTER_S:
                problems.append(f"daemon {project}: tick is stale ({format_age(age)} > 10m)")

    streams = _mapping(health.get("streams"))
    expected = set(remotes_map)
    seen_streams = set(streams)
    if not expected and not seen_streams:
        metrics.append("stream=none")
    for remote in sorted(expected - seen_streams):
        metrics.append(f"stream={remote}:no-snapshot")
        problems.append(f"stream {remote}: no connection snapshot")
    for remote, raw in sorted(streams.items()):
        if not isinstance(raw, dict):
            continue
        row = raw
        if row.get("stable") is True:
            last_line = _ms(row.get("last_line_at"))
            age = max(0.0, (stamp - last_line) / 1000.0) if last_line is not None else None
            metrics.append(f"stream={remote}:stable,data_age={format_age(age)}")
            continue
        unstable_since = _ms(row.get("unstable_since"))
        if row.get("stable") is not True and unstable_since is not None:
            reconnects = row.get("reconnects")
            repeated = row.get("unhealthy") is True or (
                isinstance(reconnects, (int, float)) and not isinstance(reconnects, bool)
                and reconnects >= 2)
            unstable_age = max(0.0, (stamp - unstable_since) / 1000.0)
            if repeated:
                count = int(reconnects) if isinstance(reconnects, (int, float)) \
                    and not isinstance(reconnects, bool) else "repeated"
                state = f"unhealthy,reconnects={count}"
            else:
                state = "connected" if row.get("connected") is True else "reconnecting"
            metrics.append(f"stream={remote}:{state},unstable_age={format_age(unstable_age)}")
            if unstable_age > STALE_AFTER_S:
                problems.append(
                    f"stream {remote}: no stable stream for {format_age(unstable_age)} (>10m)")
            continue
        connected = row.get("connected") is True
        last_line = _ms(row.get("last_line_at"))
        age = max(0.0, (stamp - last_line) / 1000.0) if last_line is not None else None
        state = "connected" if connected else "disconnected"
        metrics.append(f"stream={remote}:{state},data_age={format_age(age)}")
        if not connected:
            problems.append(f"stream {remote}: disconnected")
        if age is None:
            problems.append(f"stream {remote}: last data age is unknown")
        elif age > STALE_AFTER_S:
            problems.append(f"stream {remote}: stale ({format_age(age)} > 10m without data)")

    live_rows = data.get("liveSessions") if isinstance(data.get("liveSessions"), list) else []
    live = {row.get("id"): row for row in live_rows if isinstance(row, dict) and row.get("id")}
    workspaces = _mapping(data.get("workspaces"))
    if not pins_map:
        metrics.append("pin=none")
    for project, raw in sorted(pins_map.items()):
        session = (raw.strip() if isinstance(raw, str)
                   else str(raw.get("session") or "").strip() if isinstance(raw, dict) else "")
        forced = isinstance(raw, dict) and raw.get("force") is True
        if not session or session not in live:
            metrics.append(f"pin={project}:not-live")
            problems.append(f"pin {project}: {session or '(empty)'} is not live")
            continue
        cwd = live[session].get("cwd")
        workspace = workspaces.get(project)
        if not forced and isinstance(cwd, str) and isinstance(workspace, str) and cwd and workspace \
                and _norm_path(cwd) != _norm_path(workspace):
            metrics.append(f"pin={project}:wrong-workspace")
            problems.append(f"pin {project}: cwd {cwd} is not workspace {workspace}")
        else:
            metrics.append(f"pin={project}:live")

    pending_times: list[float] = []
    pending_count = 0

    def best_effort_notice(row: object) -> bool:
        """A session_replaced courtesy to a retired session, never a job wake."""
        return isinstance(row, dict) and (
            str(row.get("rule") or "") == "session_replaced"
            or str(row.get("label") or "") == "session_replaced")

    for rows in _mapping(data.get("pending")).values():
        if not isinstance(rows, list):
            continue
        kept = [row for row in rows if not best_effort_notice(row)]
        pending_count += len(kept)
        pending_times.extend(ts for row in kept if isinstance(row, dict)
                             if (ts := _ms(row.get("ts"))) is not None)
    workspace_pending = data.get("workspacePending")
    workspace_pending = workspace_pending if isinstance(workspace_pending, list) else []
    workspace_pending = [row for row in workspace_pending if not best_effort_notice(row)]
    pending_count += len(workspace_pending)
    pending_times.extend(ts for row in workspace_pending if isinstance(row, dict)
                         if (ts := _ms(row.get("ts"))) is not None)

    held_times: list[float] = []
    held_count = 0
    for rows in _mapping(data.get("held")).values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if best_effort_notice(row):
                continue
            held_count += 1
            ts = _ms(row.get("ts"))
            if ts is not None:
                held_times.append(ts)
    queue_times = pending_times + held_times
    oldest = max(0.0, (stamp - min(queue_times)) / 1000.0) if queue_times else None
    metrics.extend([
        f"pending={pending_count}",
        f"held={held_count}",
        f"oldest_pending_held={format_age(oldest) if oldest is not None else 'none'}",
    ])
    undeliverable = data.get("undeliverable")
    undeliverable = undeliverable if isinstance(undeliverable, list) else []
    undeliverable = [row for row in undeliverable if not best_effort_notice(row)]
    metrics.append(f"undeliverable={len(undeliverable)}")
    for raw in undeliverable:
        if not isinstance(raw, dict):
            continue
        ident = str(raw.get("id") or raw.get("key") or "(no id)")
        project = str(raw.get("project") or "(none)")
        target = str(raw.get("target") or "(none)")
        rule = str(raw.get("rule") or raw.get("label") or "(none)")
        reason = str(raw.get("reason") or "no reason recorded")
        problems.append(
            f"undeliverable wake {ident}: project={project} target={target} "
            f"rule={rule} reason={reason}")

    delivered = _ms(data.get("lastDeliveryAt"))
    if delivered is None:
        delivered = _ms(last_delivery_fallback)
    if delivered is None:
        metrics.append("last_delivery=never")
    else:
        metrics.append(f"last_delivery={_iso_ms(delivered)},age={format_age(max(0.0, (stamp - delivered) / 1000.0))}")

    return HealthReport(ok=not problems, problems=tuple(problems), metrics=tuple(metrics),
                        starting=starting and not problems)


def assess_home(home: Path, *, now_ms: float | None = None) -> HealthReport:
    from wakey.util import read_json
    from wakey import pinning

    state_path = home / _PLUGIN_STATE
    try:
        data = read_json(state_path, {}) or {}
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    data, _hosts_error = pinning.merge_runtime_snapshot(
        home, data, now_ms=time.time() * 1000.0 if now_ms is None else now_ms)
    routes = pinning.effective_routes(home, data)
    issues = pinning.consistency_issues(home, data)
    remotes_doc = read_json(home / "remotes.json", {}) or {}
    remotes = remotes_doc.get("remotes") if isinstance(remotes_doc, dict) else {}
    fallback = last_delivery_from_log(home / "wakey-plugin.log")
    report = assess(data, routes, remotes, now_ms=now_ms, last_delivery_fallback=fallback)
    if not issues:
        return report
    return HealthReport(ok=False, problems=report.problems + tuple(issues),
                        metrics=report.metrics, starting=False)
