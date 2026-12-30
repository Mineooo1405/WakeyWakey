"""Project daemon, phase 3a: shadow decisions only.

The daemon replaces the per-project monitor process: one process per project,
same rules and the same event stream, plus dispatch decisions.  In shadow mode
(``--shadow``, the only mode this build ships) it *decides* and records what it
would do:

    would_launch job=... gpus=... reason=...
    would_wait job=... reason=gpu_busy|preflight|plan|deps|max_concurrent|shadow

Nothing is launched, no container is stopped, no process is signalled, and no
file outside the wakey dir is written.  The dispatch path is deliberately absent
instead of hidden behind a flag: ``_launch`` raises, so a future real run cannot
be enabled by a typo.

The free-card rule needs ``gpus.free_polls`` consecutive polls, a multi-card job
reserves the whole set at once, and two ready rows in one tick cannot claim the
same card (the second one waits with ``gpu_busy``).

Shadow input (read-only): the watcher's plan file and ``queue_status.tsv`` from
``migration``; their pending jobs are mirrored as rows with ``shadow: true`` so
they are counted and reported but never dispatchable.  Running ``da_*`` containers
are adopted as ``running`` rows.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Callable

from wakey import (checkpoint, configchange, digest, events, guard, monitor, preflight, project,
                   queue, state)
from wakey.util import pid_alive, proc_start, read_json, write_json

SHADOW_REASON = "shadow mode: decisions only"
MODES = ("shadow", "smoke-only", "observe")
# ``observe`` is the self-service project mode: it only watches containers and
# never launches or removes one.  Unlike the legacy shadow/smoke-only modes it
# can stop itself when there has been no project container for seven days; the
# next ``wakey up`` starts a new observer with a fresh idle window.
IDLE_STOP_SECONDS = 7 * 24 * 60 * 60
SMOKE_FAMILY = "smoke"
SMOKE_JOB_PREFIX = "smoke_"
SMOKE_LIMITS = dict(project.SMOKE_LIMITS)
SMOKE_WORKDIR = project.SMOKE_WORKDIR
GPU_ENV_KEYS = ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES")
# "unknown" is terminal for a row whose exit code no source could supply; it is
# not a failure and must not be counted as one.
TERMINAL = ("done", "failed", "timed_out", "cancelled", "skipped", "unknown",
            "launch_failed")
ACTIVE = ("launching", "running")
SUMMARY_SECONDS = 3600.0
# Per-stream cap for the container logs kept in the job folder on the lab.
CONTAINER_LOG_MAX_BYTES = 1024 * 1024


class DaemonError(RuntimeError):
    """The daemon cannot run (bad config, missing project file)."""


class DaemonStopped(RuntimeError):
    """STOP present, or SIGTERM/SIGINT."""


class DaemonIdle(DaemonStopped):
    """An observer has had no project container for seven days."""


def _wall_clock() -> float:
    return time.time()


def checkpoint_one_line(value: Any, limit: int = 200) -> str:
    """The submit-time expectation, on one line, for the checkpoint digest."""
    return " ".join(str(value or "").split())[:limit]


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _shell(script: str) -> "tuple[int, str, str]":
    """Read-only shell on the server; the daemon runs where the jobs run."""
    import subprocess

    try:
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as err:  # pragma: no cover - env dependent
        return 1, "", str(err)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------

class DaemonState:
    """Small, persisted tick memory: card polls, reserved sets, warned keys."""

    FIELDS = ("polls", "cards", "free_cards", "ticks", "skipped", "decisions",
              "checkpointed", "last_summary_at", "progress", "events_since", "die",
              "idle_since")

    def __init__(self) -> None:
        self.polls: dict[str, int] = {}
        self.cards: list[dict[str, Any]] = []
        self.free_cards: list[int] = []
        self.ticks = 0
        self.skipped: dict[str, str] = {}
        self.decisions: dict[str, str] = {}
        self.checkpointed: dict[str, str] = {}
        self.last_summary_at = 0.0
        # v8: incremental ``docker logs`` cursors per container and the last
        # ``docker events`` watermark (epoch seconds).
        self.progress: dict[str, dict[str, Any]] = {}
        self.events_since = 0.0
        # container -> {"exit": code, "at": epoch} from ``docker events … die``
        self.die: dict[str, dict[str, Any]] = {}
        # Observe-only lifetime window.  None until the first tick has checked
        # the container list; then it is the last tick that saw a container (or
        # the first empty tick).  It is persisted, not derived from process age.
        self.idle_since: float | None = None

    def load(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        self.polls = {str(key): int(value) for key, value in (data.get("polls") or {}).items()
                      if isinstance(value, int)}
        self.cards = list(data.get("cards") or [])
        self.free_cards = [int(item) for item in (data.get("free_cards") or [])
                           if isinstance(item, (int, str)) and str(item).isdigit()]
        self.ticks = int(data.get("ticks") or 0)
        self.skipped = {str(k): str(v) for k, v in (data.get("skipped") or {}).items()}
        self.decisions = {str(k): str(v) for k, v in (data.get("decisions") or {}).items()}
        self.checkpointed = {str(k): str(v)
                             for k, v in (data.get("checkpointed") or {}).items()}
        self.progress = {str(k): dict(v) for k, v in (data.get("progress") or {}).items()
                         if isinstance(v, dict)}
        try:
            self.events_since = float(data.get("events_since") or 0.0)
        except (TypeError, ValueError):
            self.events_since = 0.0
        self.die = {str(k): dict(v) for k, v in (data.get("die") or {}).items()
                    if isinstance(v, dict)}
        try:
            self.last_summary_at = float(data.get("last_summary_at") or 0.0)
        except (TypeError, ValueError):
            self.last_summary_at = 0.0
        value = data.get("idle_since")
        try:
            self.idle_since = float(value) if value is not None else None
        except (TypeError, ValueError):
            self.idle_since = None

    def as_dict(self) -> dict[str, Any]:
        return {"polls": self.polls, "cards": self.cards, "ticks": self.ticks,
                "free_cards": self.free_cards,
                "skipped": self.skipped, "decisions": self.decisions,
                "checkpointed": self.checkpointed,
                "progress": self.progress, "events_since": self.events_since,
                "die": self.die,
                "last_summary_at": self.last_summary_at,
                "idle_since": self.idle_since}


# ---------------------------------------------------------------------------
# the daemon
# ---------------------------------------------------------------------------

class Daemon:
    def __init__(self, project_name: str, config: dict[str, Any],
                 rules_config: dict[str, Any] | None = None,
                 job_id: str = "", *, shadow: bool = True, mode: str = "",
                 runner: monitor.Runner | None = None,
                 shell: Callable[[str], "tuple[int, str, str]"] | None = None,
                 read_text: Callable[[str], "str | None"] | None = None,
                 log_tail: Callable[[str], str] | None = None,
                 emit: Callable[[dict[str, Any]], None] | None = None,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 config_path: str | Path | None = None):
        self.project = project_name
        self.config = config
        self.mode = str(mode or ("shadow" if shadow else "live"))
        if self.mode not in MODES:
            raise DaemonError(f"unknown daemon mode {self.mode!r}; modes: {', '.join(MODES)}")
        if self.mode == "live":
            raise DaemonError("mode live is not implemented; use shadow or smoke-only")
        self.shadow = self.mode in ("shadow", "observe")
        self.job_id = job_id or ("d" + time.strftime("%Y%m%d-%H%M%S") + "-"
                                 + os.urandom(2).hex())
        self.directory = state.job_dir(self.job_id)
        self.runner = runner or monitor.Runner()
        self.shell = shell or _shell
        self.read_text = read_text or _read_text
        self.log_tail = log_tail or checkpoint.read_tail
        self.emit = emit or self._default_emit
        self.clock = clock or _wall_clock
        self.sleep = sleep or _sleep
        # Hot-reload is keyed by the exact bytes of the server-side project
        # config.  A direct Daemon(...) in an old test has no path and simply
        # keeps its constructor snapshot, as before.
        self.config_path = Path(config_path) if config_path is not None else None
        self._config_sha256 = ""
        if self.config_path is not None:
            try:
                self._config_sha256 = hashlib.sha256(self.config_path.read_bytes()).hexdigest()
            except OSError:
                self._config_sha256 = ""
        self.config_generation = 1 if self._config_sha256 else 0
        self.reload_error = ""
        self._last_reload_attempt = ""
        self.state = DaemonState()
        self._load()
        rules_cfg = dict(rules_config or {})
        # The top-level project target is the source of truth.  Older callers
        # passed a rules config whose target was empty (or only set
        # monitor.target); keep one canonical value for the daemon and every
        # event it or its monitor publishes.
        self.target = str(config.get("target") or rules_cfg.get("target") or "")
        rules_cfg["project"] = project_name
        rules_cfg["target"] = self.target
        rules_cfg.setdefault("name_regex", project.container_regex(config))
        rules_cfg.setdefault("exclude", [])
        rules_cfg.setdefault("poll", 60)
        self.rules_config = rules_cfg
        self.poll = float(rules_cfg.get("poll") or 60)
        self.monitor = monitor.Monitor(rules_cfg, self.job_id, runner=self.runner,
                                       emit=self.emit, clock=self.clock, sleep=self.sleep,
                                       die=self._die_lookup,
                                       skip_exit=self._launched_by_daemon,
                                       exit_row=self._exit_row,
                                       archive_exit=self._archive_exit_logs)
        self.reconciled = False
        self.since: float | None = None
        # The docker-events cursor, the last-seen containers and the exits
        # already reported live in the project's episodes file, not in this
        # daemon: a restart must neither lose nor repeat an exit that happened
        # while no engine was running.
        self.previous_tick = self._cursor_value("last_tick")
        self.die_window: list[dict[str, Any]] = []
        self.delivered: dict[str, float] = dict(self._cursor_value("delivered") or {})

    # -- persistence -------------------------------------------------------

    def _state_path(self) -> Path:
        return self.directory / "daemon.json"

    def _load(self) -> None:
        self.state.load(read_json(self._state_path(), {}) or {})

    def _save(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        write_json(self._state_path(), self.state.as_dict())

    # -- hot config --------------------------------------------------------

    def _reload_config(self) -> bool:
        """Adopt changed job-family rules at a tick boundary, preserving state.

        The monitor, its saved container/log cursors, episode ledger and
        checkpoint marks are not recreated.  Thus a reload cannot make a
        still-running container look new or allow the same exit to be published
        twice.  A bad or operator-only change is reported in the heartbeat and
        the last good config keeps running; ``wakey up`` surfaces that error.
        """
        if self.config_path is None:
            return False
        try:
            raw = self.config_path.read_bytes()
        except OSError as err:
            self.reload_error = f"cannot read project config {self.config_path}: {err}"
            return False
        digest = hashlib.sha256(raw).hexdigest()
        if digest == self._config_sha256:
            # Reverting a bad edit back to the last good bytes clears the
            # warning without pretending that a new generation was loaded.
            if self.reload_error:
                self.reload_error = ""
                guard.audit("daemon-config-reload",
                            f"id={self.job_id} project={self.project} sha256={digest} "
                            f"generation={self.config_generation} reverted")
            self._last_reload_attempt = ""
            return False
        if digest == self._last_reload_attempt and self.reload_error:
            return False  # already refused these exact bytes; do not spam the log
        self._last_reload_attempt = digest
        try:
            new_config = project.load(self.config_path)
            if new_config.get("project") != self.project:
                raise project.ProjectError(
                    f"declares project {new_config.get('project')!r}, not {self.project!r}")
            blocked = configchange.blocked_changes(self.config, new_config)
            if blocked:
                raise configchange.ConfigChangeError(
                    "restart or operator action required for " + ", ".join(blocked[:8]))
            new_rules = rules_for(new_config)
            new_rules.setdefault("project", self.project)
            new_rules.setdefault("name_regex", project.container_regex(new_config))
            new_rules.setdefault("exclude", [])
            new_rules.setdefault("poll", 60)
            new_rules.setdefault("target", str(new_config.get("target") or ""))
            # ``--poll`` is an explicit operator runtime override.  It is not
            # part of the project config and survives a family-only reload.
            new_rules["poll"] = self.poll
        except (OSError, ValueError, project.ProjectError,
                configchange.ConfigChangeError, DaemonError) as err:
            self.reload_error = str(err)
            guard.audit("daemon-config-refused",
                        f"id={self.job_id} project={self.project} sha256={digest} "
                        f"reason={self.reload_error}")
            return False
        # Commit only after validation and normalization both succeeded.
        self.monitor.reload_config(new_rules)
        self.config = new_config
        self.rules_config = new_rules
        self.poll = float(new_rules.get("poll") or 60)
        self._config_sha256 = digest
        self.config_generation += 1
        self.reload_error = ""
        self._last_reload_attempt = ""
        guard.audit("daemon-config-reload",
                    f"id={self.job_id} project={self.project} sha256={digest} "
                    f"generation={self.config_generation}")
        return True

    # -- project cursor ----------------------------------------------------

    def _episodes_group(self) -> dict[str, Any]:
        return self.monitor.episodes.data.setdefault("containers", {})

    def _cursor_value(self, key: str) -> Any:
        return self._episodes_group().get(key)

    def _save_cursor(self, now: float, seen: dict[str, str] | None = None) -> None:
        """Store the cursor and the reported exits for the next engine."""
        cutoff = float(now) - 7 * 86400.0
        self.delivered = {key: float(value) for key, value in self.delivered.items()
                          if float(value) >= cutoff}
        group = self._episodes_group()
        group["since"] = float(now)
        group["last_tick"] = float(now)
        group["delivered"] = dict(self.delivered)
        if seen is not None:
            group["seen"] = dict(seen)
        try:
            self.monitor.episodes.touch()
            self.monitor.episodes.save()
        except OSError:
            pass

    def _mark_delivered(self, job: str, name: str, container_id: str = "",
                        when: float | None = None) -> None:
        """Record one reported exit by immutable id so a name heir is fresh.

        New callers always supply the full id.  The name form is written only
        by legacy callers without one, for compatibility with older state.
        """
        stamp = float(when if when is not None else self.clock())
        if not job:
            return
        cid = self._container_key(container_id)
        self.delivered[f"{job}|id:{cid}" if cid else f"{job}|{name}"] = stamp

    def _die_lookup(self, container: str, container_id: str = "") -> dict[str, Any]:
        """Only exit evidence matching the requested immutable id is usable."""
        cid = self._container_key(container_id)
        if cid:
            entry = (self.state.die.get(f"id:{cid}") or self.state.die.get(cid)
                     or self.state.die.get(container) or {})
            if isinstance(entry, dict):
                entry_id = self._container_key(entry.get("id"))
                if entry_id and entry_id == cid:
                    return entry
            return {}
        entry = self.state.die.get(container) or {}
        return entry if isinstance(entry, dict) else {}

    def _seed_delivered_from_log(self) -> None:
        """Adopt the exits the stream already reports into the delivered set.

        The first start after the upgrade has no project cursor and no delivered
        map, while the previous engine still reported exits.  Reading them back
        from the event log is what stops that start from sending seven of them
        again (2026-12-14 16:52: pn_k2_*, pn_k4_s0/s2, pn_k8_s0/s1).
        """
        try:
            text = state.stream_path().read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        stamp = float(self.clock())
        for line in text.splitlines()[-4000:]:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if str(event.get("rule") or "") != "container_exited":
                continue
            job = str(event.get("job") or "")
            evidence = event.get("evidence") or {}
            container = str(evidence.get("container") or "")
            if not job or not container:
                continue
            cid = self._container_key(evidence.get("container_id"))
            self.delivered.setdefault(f"{job}|id:{cid}" if cid else f"{job}|{container}", stamp)

    # -- lifecycle ---------------------------------------------------------

    def _start_meta(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        meta = state.load_meta(self.directory)
        meta.update({
            "id": self.job_id, "kind": "daemon", "status": "running",
            "pid": os.getpid(), "pid_start": proc_start(os.getpid()),
            "started_at": self.clock(), "heartbeat_at": self.clock(),
            "project": self.project, "mode": self.mode,
            "shadow": self.shadow, "poll_s": self.poll,
            "target": str(self.config.get("target") or ""),
            "config_sha256": self._config_sha256,
            "config_generation": self.config_generation,
            "reload_error": self.reload_error,
            "command": "daemon run",
            "params": {"project": self.project, "mode": self.mode, "shadow": self.shadow,
                       "poll": self.poll},
        })
        state.save_meta(self.directory, meta)

    def _finish_meta(self, status: str) -> None:
        now = self.clock()
        meta = state.load_meta(self.directory)
        meta.update({"status": status, "heartbeat_at": now, "ended_at": now})
        state.save_meta(self.directory, meta)
        guard.audit("daemon-stop", f"id={self.job_id} status={status} "
                                   f"project={self.project}")
        self._heartbeat(now, status=status)

    def _heartbeat(self, now: float, *, status: str = "running") -> None:
        state.write_daemon_heartbeat(
            self.project, pid=os.getpid(), pid_start=proc_start(os.getpid()),
            started_at=state.load_meta(self.directory).get("started_at", now),
            last_tick_at=now, tick_s=self.poll, poll_s=self.poll,
            mode=self.mode, shadow=self.shadow,
            status=status, target=str(self.rules_config.get("target") or ""),
            id=self.job_id, ticks=self.state.ticks,
            config_sha256=self._config_sha256,
            config_generation=self.config_generation,
            reload_error=self.reload_error,
            idle_since=self.state.idle_since)

    def _default_emit(self, event: dict[str, Any]) -> None:
        event["project"] = self.project
        event["target"] = self.target
        event.setdefault("wake_cap_per_hour", self.rules_config.get("wake_cap_per_hour"))
        stored = events.append_stream(self.job_id, "monitor", **event)
        event.setdefault("seq", stored.get("seq"))
        event.setdefault("id", stored.get("id"))

    def _emit(self, event: dict[str, Any]) -> None:
        """Stamp the routing envelope even for callers with a custom sink."""
        event["project"] = self.project
        event["target"] = self.target
        self.emit(event)

    # -- one tick ----------------------------------------------------------

    def tick(self) -> list[dict[str, Any]]:
        scoped_stop = self.directory / "STOP"
        if guard.stop_requested() or scoped_stop.exists():
            raise DaemonStopped(str(scoped_stop) if scoped_stop.exists() else guard.STOP_FILE)
        # Adopt a changed family table before this tick's classification and
        # checkpoint pass.  The monitor object and all persisted cursors stay.
        self._reload_config()
        now = self.clock()
        # 1. the rules, exactly as the monitor runs them (container_exited,
        #    queue_empty, stall, early_error, ...)
        previous = list(self.monitor.state.running)
        # 1a. exit codes of containers that died since the last tick: a --rm
        #     container is gone before inspect, but its die event still carries one.
        #     Read BEFORE the rules so the container_exited event itself has the
        #     code (es750c_s0/s2 were reported unknown_failure while the die map
        #     and the queue row already said exit 0, 2026-12-14).
        self._read_die_events(now)
        emitted = self.monitor.tick()
        current = list(self.monitor.state.containers)
        # 1a2. a row closed unknown is re-checked for a few ticks: the watcher's
        #      status row may arrive after the container is gone
        self._correct_unknown(now)
        # 1b. a row we adopted must not stay active after its container is gone
        self._close_launched(now)
        # 2. first tick only: report jobs that ended while nobody was watching.
        # The launcher path above owns a launched row's archive and close; the
        # shared exit ledger stops reconcile from publishing it a second time.
        if not self.reconciled:
            emitted.extend(self._reconcile(now))
        self._close_finished(now, previous, current, emitted)
        # 3. docker ps already happened inside the monitor tick; adopt what it saw
        self._adopt(now, list(self.monitor.state.containers))
        # 3p. the last-seen set belongs to the project, so the next start knows
        #     which containers were running when this one stopped
        seen = dict(getattr(self.monitor.state, "running_ids", {}) or {})
        self._save_cursor(now, seen=seen)
        # 3c. self-service observer lifetime: seven days since the last tick
        #     that saw a project container.  The idle window is persisted and
        #     survives a daemon restart; an operator command or a fresh start
        #     after expiry gets a new window.
        if self.mode == "observe":
            if current:
                self.state.idle_since = now
            elif self.state.idle_since is None:
                self.state.idle_since = now
            try:
                idle_for = now - float(self.state.idle_since)
            except (TypeError, ValueError):
                self.state.idle_since = now
                idle_for = 0.0
            if idle_for >= IDLE_STOP_SECONDS:
                self._save()
                raise DaemonIdle(
                    f"no project containers for {idle_for:.0f}s "
                    f"(limit {IDLE_STOP_SECONDS}s); wakey up starts a fresh observer")
        # 3b. one mid-job checkpoint per job: the log says how far it got
        self._checkpoint(now)
        # 4. read-only GPU snapshot, then the dispatch decision
        cards = preflight.gpu_state(self.shell)
        self._update_polls(cards)
        # 4b. shadow input first: the watcher's plan order is what the decision
        #     uses, so mirror before deciding and prune rows that left the plan
        self._mirror(now)
        rows = self._ordered_rows()
        decisions = self._decide(rows, cards)
        # 5. the summary below counts the rows that remain after pruning
        rows = queue.all_rows(self.project)
        self._log_decisions(now, decisions, rows, cards)
        # 5b. dispatch: only a smoke-only daemon starts anything, and only a
        #     family smoke row; every other decision stays a decision
        if self.mode == "smoke-only":
            self._dispatch(now, decisions)
        # 6. persist + heartbeat
        self.state.ticks += 1
        self.state.cards = [{"index": card["index"], "used_mib": card["used_mib"],
                             "free_mib": card["total_mib"] - card["used_mib"],
                             "busy": bool(card["procs"]),
                             "procs": len(card["procs"])} for card in cards]
        self._save()
        self._heartbeat(now)
        meta = state.load_meta(self.directory)
        meta["heartbeat_at"] = now
        state.save_meta(self.directory, meta)
        return decisions

    # -- cards -------------------------------------------------------------

    def _update_polls(self, cards: list[dict[str, Any]]) -> None:
        """Count consecutive free polls per card (the 2-poll confirmation)."""
        eligible = set(project.effective_gpus(self.config,
                                              [card["index"] for card in cards]))
        min_free = int(self.config["gpus"]["min_free_mib"])
        seen: dict[str, int] = {}
        for card in cards:
            index = str(card["index"])
            if int(card["index"]) not in eligible:
                continue
            free = (not card["procs"]
                    and (card["total_mib"] - card["used_mib"]) >= min_free)
            seen[index] = (self.state.polls.get(index, 0) + 1) if free else 0
        self.state.polls = seen

    def _free_cards(self, cards: list[dict[str, Any]]) -> set[int]:
        need = int(self.config["gpus"].get("free_polls") or 1)
        free = set()
        for card in cards:
            if int(card["index"]) not in project.effective_gpus(
                    self.config, [card["index"] for card in cards]):
                continue
            if self.state.polls.get(str(card["index"]), 0) >= need:
                free.add(int(card["index"]))
        return free

    # -- decisions ---------------------------------------------------------

    def _active(self, rows: list[dict[str, Any]]) -> int:
        return sum(1 for row in rows if str(row.get("status")) in ACTIVE)

    def _ordered_rows(self) -> list[dict[str, Any]]:
        """Decision order: owned rows FIFO, shadow rows in the watcher's plan order.

        The row file is read in ``(submitted_at, job_id)`` order, and every shadow
        row of one plan rewrite shares a submitted_at, so that tie-break used to be
        alphabetical: the daemon would hand the four slots to the alphabetically
        first jobs instead of the four the watcher was about to start.  The plan
        index recorded by ``_mirror`` replaces it.
        """
        rows = queue.all_rows(self.project)
        owned = [row for row in rows if not row.get("shadow")]
        shadow = [row for row in rows if row.get("shadow")]
        owned.sort(key=lambda row: (str(row.get("submitted_at") or ""),
                                    str(row.get("job_id") or "")))
        shadow.sort(key=lambda row: (self._plan_position(row),
                                     str(row.get("name") or row.get("job_id") or "")))
        return owned + shadow

    @staticmethod
    def _plan_position(row: dict[str, Any]) -> int:
        """The row's position in the watcher plan; a row without one sorts last."""
        value = row.get("plan_index")
        if value is None:
            return 10 ** 6
        try:
            return int(value)
        except (TypeError, ValueError):
            return 10 ** 6

    def _decide(self, rows: list[dict[str, Any]], cards: list[dict[str, Any]]
                ) -> list[dict[str, Any]]:
        free = self._free_cards(cards)
        reserved: set[int] = set()
        active = self._active(rows)
        gpu_limit = project.max_concurrent(self.config, list(free) or
                                           project.effective_gpus(
                                               self.config, [c["index"] for c in cards]))
        # CPU-only jobs are bounded per family, never by gpus.max_concurrent:
        # a family's ``max_concurrent`` (default 1) is the only cap they see.
        gpu_running = sum(1 for row in rows
                          if str(row.get("status")) in ACTIVE and (row.get("gpus") or []))
        family_running: dict[str, int] = {}
        for row in rows:
            if str(row.get("status")) not in ACTIVE or (row.get("gpus") or []):
                continue
            name = self._row_family(row)
            family_running[name] = family_running.get(name, 0) + 1
        status_by_id = {str(row.get("job_id")): str(row.get("status")) for row in rows}
        out: list[dict[str, Any]] = []
        rank = 0
        for row in rows:
            status = str(row.get("status"))
            if status in TERMINAL or status in ACTIVE:
                continue
            rank += 1
            job = str(row.get("job_id"))
            gpus = [int(item) for item in (row.get("gpus") or [])]
            base = {"job": job, "gpus": gpus, "rank": rank}
            family = self._row_family(row)
            limit = project.family_limit(self.config, family)
            if row.get("shadow"):
                # A shadow row is never dispatched, but its first eligible scan is
                # recorded as a would_launch: that is the line the watcher's real
                # launch is paired with when the shadow window is evaluated.  The
                # watcher gives every job a card, so the row is eligible only when
                # at least one card is free, and the decision carries that free set.
                # A shadow row takes a slot exactly like an owned row: the owner has
                # the same max_concurrent, so the shadow must not enjoy more.
                reason = "shadow"
                if self._deps_block(row, status_by_id) or active >= gpu_limit or not free:
                    out.append({**base, "action": "wait", "reason": reason,
                                "shadow": True})
                    continue
                active += 1
                out.append({**base, "action": "launch", "reason": reason,
                            "shadow": True})
                continue
            if not project.submit_allowed(self.config):
                out.append({**base, "action": "wait", "reason": "submit-disabled"})
                continue
            blocked = self._deps_block(row, status_by_id)
            if blocked:
                out.append({**base, "action": "wait", "reason": "deps"})
                continue
            if status == "pending":
                out.append({**base, "action": "wait", "reason": "deps"})
                continue
            if status == "blocked":
                out.append({**base, "action": "wait", "reason": "preflight"})
                continue
            planned, _detail = project.plan_check(self.config,
                                                  list(row.get("command") or []), gpus,
                                                  row.get("family"))
            if not planned:
                out.append({**base, "action": "wait", "reason": "plan"})
                continue
            if gpus:
                # A GPU job is bounded by gpus.max_concurrent (it reserves cards);
                # the family limit is the CPU-only cap below.
                if gpu_running >= gpu_limit:
                    out.append({**base, "action": "wait", "reason": "max_concurrent"})
                    continue
            elif family_running.get(family, 0) >= limit:
                out.append({**base, "action": "wait", "reason": "max_concurrent"})
                continue
            if gpus:
                missing = [item for item in gpus if item not in free]
                taken = [item for item in gpus if item in reserved]
                if missing or taken:
                    out.append({**base, "action": "wait", "reason": "gpu_busy"})
                    continue
                reserved.update(gpus)
            if gpus:
                gpu_running += 1
            else:
                family_running[family] = family_running.get(family, 0) + 1
            if self.shadow:
                action, reason = "launch", SHADOW_REASON
            elif self.mode == "smoke-only" and not gpus and family == SMOKE_FAMILY:
                action, reason = "launch", "dispatch"
            elif self.mode == "smoke-only":
                # Every GPU job, and every non-smoke job, stays a decision only.
                action, reason = "would_launch", "smoke-only"
            else:  # pragma: no cover - every mode is covered above
                action, reason = "would_launch", self.mode
            out.append({**base, "action": action, "reason": reason, "family": family})
        return out

    def _row_family(self, row: dict[str, Any]) -> str:
        try:
            return project.family_for(self.config, row.get("family"))
        except project.ProjectError:
            return "default"

    def _deps_block(self, row: dict[str, Any], status_by_id: dict[str, str]) -> bool:
        for dep in row.get("deps") or []:
            if status_by_id.get(str(dep)) not in ("done",):
                return True
        return False

    def _log_decisions(self, now: float, decisions: list[dict[str, Any]],
                       rows: list[dict[str, Any]], cards: list[dict[str, Any]]) -> None:
        """Log a decision only when it changes for that job, plus one summary per hour."""
        free = sorted(self._free_cards(cards))
        scan = self.state.ticks + 1
        if free != sorted(int(item) for item in self.state.free_cards):
            self.state.free_cards = list(free)
            queue.append_log(self.project, "cards", free=free,
                             used=sum(1 for card in cards if card.get("procs")),
                             scan=scan, shadow=self.shadow, daemon=self.job_id)
        seen: set[str] = set()
        changed = 0
        for decision in decisions:
            job = str(decision["job"])
            seen.add(job)
            if decision.get("shadow"):
                # one would_launch per shadow row, whatever the free set was
                key = "shadow|%s" % decision["action"]
            else:
                key = "%s|%s|%s" % (decision["action"], decision["reason"],
                                    ",".join(str(item) for item in decision["gpus"]))
            if self.state.decisions.get(job) == key:
                continue
            self.state.decisions[job] = key
            changed += 1
            launching = decision["action"] in ("launch", "would_launch")
            extra = {"rank": decision["rank"]} if launching else {}
            queue.append_log(self.project,
                             "would_launch" if launching else "would_wait",
                             job=job, gpus=decision["gpus"], reason=decision["reason"],
                             cards=free if decision.get("shadow") else None,
                             scan=scan,
                             shadow=self.shadow, daemon=self.job_id, **extra)
        for job in list(self.state.decisions):
            if job not in seen:
                del self.state.decisions[job]
        if now - float(self.state.last_summary_at or 0.0) < SUMMARY_SECONDS:
            return
        self.state.last_summary_at = now
        shadow_rows = sum(1 for row in rows if row.get("shadow"))
        queue.append_log(self.project, "summary", daemon=self.job_id, shadow=self.shadow,
                         detail=f"rows={len(rows)} shadow_rows={shadow_rows} "
                                f"active={self._active(rows)} "
                                f"free={free} changed={changed}")

    # -- checkpoint --------------------------------------------------------

    def _checkpoint(self, now: float) -> list[dict[str, Any]]:
        """One wake per running job at the family's ``checkpoint_at`` (default a quarter).

        Progress comes from the family's ``progress_regex`` over the job log; a
        family without one falls back to the clock against ``expect_min``.  A
        nan/inf loss wakes at once.  Shadow mode only records ``would_checkpoint``.
        """
        migration = self.config.get("migration") or {}
        glob = str(migration.get("job_log_glob") or "")
        # No watcher log is fine: ``_progress_text`` falls back to container stdout
        # (a job started outside the watcher, es750c 2026-12-14).
        target = self.target
        fired: list[dict[str, Any]] = []
        for row in queue.all_rows(self.project):
            job = str(row.get("job_id") or "")
            name = str(row.get("name") or "")
            # A shadow row (adopted, not launched by us) is exactly the one whose
            # progress we cannot see any other way, so it is not skipped here; it
            # only logs ``would_checkpoint`` instead of waking.
            if str(row.get("status")) not in ACTIVE or not job:
                continue
            if job in self._checkpointed() or name.startswith("smoke_"):
                continue
            try:
                family = project.family_for(self.config, row.get("family"))
            except project.ProjectError as exc:
                # a row written under an older config: no family, no checkpoint
                self._log_skip(job, str(exc))
                continue
            entry = (self.config.get("families") or {}).get(family) or {}
            try:
                checkpoint_at = float(entry.get(
                    "progress_check_at", entry.get("checkpoint_at", 0.25)))
            except (TypeError, ValueError):
                checkpoint_at = 0.25
            if checkpoint_at <= 0.0:
                # "checkpoint off": a pass with no progress lines has no percent to
                # wake at; container_exited already covers its end.
                continue
            try:
                expect_min = float(row.get("expect_min") or entry.get("expect_min") or 0.0)
            except (TypeError, ValueError):
                continue
            # Any family with a positive declared expectation may ask for a
            # progress check.  The old fixed 30-minute floor silently dropped
            # short planned runs (for example trace: expect_min=12) even when
            # their configured progress point was reached.  A missing/zero
            # expectation still leaves no clock basis for a progress wake.
            if expect_min <= 0.0:
                continue
            percent = 100.0 * checkpoint_at
            try:
                pattern = checkpoint.compile_progress(str(entry.get("progress_regex") or ""))
            except checkpoint.CheckpointError as exc:
                self._log_skip(job, str(exc))
                continue
            cid = self._container_key(row.get("container_id"))
            text = self._progress_text(name, glob, cid or str(row.get("container") or ""))
            lines = text.splitlines()
            points = checkpoint.parse_points(lines, pattern)
            started = row.get("started_at")
            try:
                elapsed = max(0.0, now - float(started))
            except (TypeError, ValueError):
                elapsed = 0.0
            summary = checkpoint.summarise(points, total_steps=entry.get("total_steps"),
                                           header_steps=checkpoint.header_total(lines),
                                           stop_at=checkpoint.header_stop_at(lines),
                                           expect_min=expect_min, elapsed_s=elapsed)
            kind = checkpoint.should_fire(
                summary, bad_loss=checkpoint.is_bad_loss(summary.get("loss")),
                percent=percent)
            if not kind:
                continue
            self._mark_checkpointed(job, kind)
            event = {
                "rule": "progress_check",
                "label": "nan_loss" if kind == "nan" else "progress_check",
                "target": target,
                "project": self.project,
                "monitor_id": self.job_id,
                "job": name,
                "job_name": name,
                "container_id": cid,
                "expect": checkpoint_one_line(row.get("expect")),
                "evidence": {**summary, "job": name,
                             "container_id": cid,
                             "expect": checkpoint_one_line(row.get("expect"))},
            }
            # Legacy shadow mode is dry-run only.  An observe daemon is also
            # self.shadow for launch decisions (it never dispatches), but its
            # adopted rows are real project containers: their progress_check is
            # a real wake.  Only the legacy shadow mode / watcher shadow rows
            # keep the would_progress_check preview.
            if self.mode == "shadow" or row.get("shadow"):
                queue.append_log(self.project, "would_progress_check", job=job,
                                 reason=kind, percent=summary.get("percent"),
                                 percent_source=summary.get("percent_source"),
                                 eta_min=(summary.get("eta_s") or 0) / 60.0 or None,
                                 expect_min=expect_min, scan=self.state.ticks + 1,
                                 shadow=True, daemon=self.job_id)
                self._log_skip(job, f"shadow: would_progress_check reason={kind}")
                continue
            event["digest"] = digest.render_monitor_event(event)
            self._emit(event)
            guard.audit("progress_check", f"job={job} reason={kind}")
            queue.append_log(self.project, "progress_check", job=job, reason=kind,
                             percent=summary.get("percent"), daemon=self.job_id)
            fired.append(event)
        return fired

    def _progress_text(self, name: str, fallback: str = "", container: str = "") -> str:
        """Lines to parse for progress: a watcher's job log, else container stdout.

        The queue watcher writes ``runlogs/jobs/<job>.log``; a container started
        outside it (es750c, 2026-12-14) has nothing there, so read its stdout with
        ``docker logs --timestamps`` and keep a cursor in the daemon state.
        """
        patterns = [str(watcher.get("job_log_glob") or "")
                    for watcher in project.watcher_list(self.config)]
        if fallback:
            patterns.append(fallback)
        for pattern in patterns:
            if not pattern:
                continue
            text = self.log_tail(pattern.format(job=name))
            if text:
                return text
        # The job log is named after the job; the container stdout after the
        # container (``da_<job>`` for an adopted row).
        return self._container_stdout(container or name)

    def _container_stdout(self, name: str) -> str:
        """Incremental container stdout (progress + the p179 header once)."""
        entry = self.state.progress.setdefault(name, {"since": 0.0, "lines": []})
        since = entry.get("since") or 0.0
        argv = ["docker", "logs", "--timestamps"]
        argv += ["--since", monitor.iso_utc(float(since))] if since else ["--tail", "2000"]
        argv.append(name)
        proc = self.runner.run(argv)
        text = (proc.stdout or "") if proc.returncode == 0 else ""
        if isinstance(text, bytes):
            text = text.decode(errors="replace")
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        if not lines:
            return "\n".join(entry.get("lines") or [])
        newest = since
        fresh: list[str] = []
        for line in lines:
            stamp, _, body = line.partition(" ")
            moment = monitor.parse_log_ts(stamp)
            if moment is None:
                body = line
            if moment is not None and moment <= since:
                continue
            if moment is not None and moment > newest:
                newest = moment
            fresh.append(body)
        window = list(entry.get("lines") or []) + fresh
        entry["lines"] = window[-400:]
        entry["since"] = newest
        return "\n".join(entry["lines"])

    # -- checkpoint memory (survives a daemon restart) ----------------------

    def _checkpointed(self) -> dict[str, str]:
        record = self.monitor.episodes.data.get("checkpointed_jobs")
        jobs = record.get("jobs") if isinstance(record, dict) else None
        if not isinstance(jobs, dict):
            return {}
        return {str(k): str(v) for k, v in jobs.items()}

    def _mark_checkpointed(self, job: str, kind: str) -> None:
        jobs = self._checkpointed()
        jobs[job] = kind
        # The project episodes file outlives the daemon id, so a restart at the
        # same step does not announce the same checkpoint twice (v8).
        self.monitor.episodes.set("checkpointed_jobs", {"jobs": jobs})
        self.monitor.episodes.save()
        self.state.checkpointed[job] = kind

    def _log_skip(self, job: str, reason: str) -> None:
        try:
            queue.append_log(self.project, "progress_check-skip", job=job, reason=reason,
                             daemon=self.job_id)
        except OSError:  # pragma: no cover - defensive
            pass

    # -- dispatch (smoke-only) ---------------------------------------------

    def _dispatch(self, now: float, decisions: list[dict[str, Any]]) -> None:
        """Start the family smoke rows the decision marked for launch."""
        if not project.submit_allowed(self.config):
            return
        for decision in decisions:
            if decision["action"] != "launch" or decision.get("shadow"):
                continue
            try:
                row = queue.read_row(self.project, str(decision["job"]))
            except queue.QueueError:
                continue
            if str(row.get("status")) in ACTIVE or str(row.get("status")) in TERMINAL:
                continue
            self._launch(row, now)

    def _launch(self, row: dict[str, Any], now: float) -> dict[str, Any] | None:
        """Start one smoke container, or refuse and record why (AGENTS 6.4, 6.6)."""
        if not project.submit_allowed(self.config):
            return None
        job = str(row.get("job_id") or "")
        name = str(row.get("name") or "")
        if str(row.get("status")) in ACTIVE or str(row.get("status")) in TERMINAL:
            return None
        family = self._row_family(row)
        gpus = [int(item) for item in (row.get("gpus") or [])]
        prefix = project.name_prefix(self.config)
        if family != SMOKE_FAMILY:
            return self._refuse(job, f"family {family!r} is not {SMOKE_FAMILY!r}")
        if gpus:
            return self._refuse(job, f"row reserves gpus {gpus}")
        if not name.startswith(SMOKE_JOB_PREFIX):
            return self._refuse(job, f"job name {name!r} lacks the {SMOKE_JOB_PREFIX!r} prefix")
        container = project.container_name(self.config, name)
        if not container.startswith(prefix + SMOKE_JOB_PREFIX):
            return self._refuse(
                job, f"container {container!r} lacks the {prefix + SMOKE_JOB_PREFIX!r} prefix")
        # guard.STOP_FILE is relative ("STOP") because the server side runs with the
        # wakey dir as its working directory; the daemon resolves it under the home.
        for stop in (state.home() / "STOP", self.directory / "STOP",
                     state.job_dir(job) / "STOP"):
            if Path(stop).exists():
                return self._refuse(job, f"STOP present: {stop}")
        env_keys = {str(key) for key in (row.get("env") or {})}
        env_keys |= {str(key) for key in (self.config.get("env") or {})}
        gpu_env = sorted(key for key in env_keys if key.upper() in GPU_ENV_KEYS)
        if gpu_env:
            return self._refuse(job, f"GPU env in the row: {', '.join(gpu_env)}")
        command = [str(part) for part in (row.get("command") or [])]
        if any(str(part).startswith("--gpus") for part in command):
            return self._refuse(job, "the command carries --gpus")
        try:
            argv = project.docker_argv(self.config, command, name, [],
                                       state.home().as_posix(),
                                       family, limits=SMOKE_LIMITS, workdir=SMOKE_WORKDIR)
        except project.ProjectError as err:
            return self._refuse(job, f"argv refused: {err}")
        owner_label = f"wakey.owner={self.config['owner']}"
        if "--gpus" in argv:
            return self._refuse(job, "the argv carries --gpus")
        if owner_label not in argv:
            return self._refuse(job, f"the argv lacks the {owner_label} label")
        script = " ".join(shlex.quote(part) for part in ["docker", *argv])
        # A name conflict must never turn into permission to remove a container
        # that existed before this launch attempt, even if it carries our labels.
        probe_rc, _probe_out, _probe_err = self.shell(
            "docker inspect -f '{{.Name}}' " + shlex.quote(container))
        preexisting = probe_rc == 0
        rc, out, err = self.shell(script)
        if rc != 0:
            detail = ((err or out).strip() or f"docker run exited {rc}")[-4000:]
            cleanup = ("preexisting" if preexisting
                       else self._remove_launch_container(row, container))
            row.update({"status": "launch_failed", "ended_at": now, "container": container,
                        "launched": False, "launch_exit_code": rc, "launch_error": detail,
                        "launch_cleanup": cleanup,
                        "reason": f"launch_failed: docker run exited {rc}: {detail}"})
            row.setdefault("history", []).append(
                {"at": queue.iso(now), "status": "launch_failed",
                 "reason": f"docker run exited {rc}", "docker_rc": rc,
                 "error": detail, "cleanup": cleanup, "container": container})
            queue.write_row(row)
            queue.append_log(self.project, "launch-failed", job=job, container=container,
                             docker_rc=rc, error=detail, cleanup=cleanup,
                             daemon=self.job_id, mode=self.mode)
            guard.audit("launch-failed", f"job={job} container={container} docker_rc={rc} "
                        f"cleanup={cleanup}")
            self._emit_launch_failed(row, rc, detail, container, cleanup)
            return None
        # ``docker run`` prints the full id; the id, not the reusable name, is
        # the exit-ledger key.  Older rows recover it from docker inspect.
        created_id = self._container_key(
            str(out or "").strip().splitlines()[-1].strip() if out else "")
        row.update({"status": "running", "started_at": now, "container": container,
                    "container_id": created_id,
                    "launched": True, "launched_by": self.job_id,
                    "reason": "launched by the queue (smoke-only)"})
        row.setdefault("history", []).append(
            {"at": queue.iso(now), "status": "running", "reason": "launch",
             "container": container, "argv": argv})
        queue.write_row(row)
        queue.append_log(self.project, "launch", job=job, container=container,
                         family=family, gpus=[], daemon=self.job_id, mode=self.mode)
        guard.audit("launch", f"job={job} container={container} family={family} gpus=none")
        return row

    def _refuse(self, job: str, reason: str) -> None:
        queue.append_log(self.project, "launch-refused", job=job, reason=reason,
                         daemon=self.job_id, mode=self.mode)
        guard.audit("launch-refused", f"job={job} reason={reason}")
        return None

    def _container_state(self, name: str) -> dict[str, Any] | None:
        """``docker inspect`` one container we may own; None when it is gone."""
        if not name:
            return None
        rc, out, _err = self.shell(
            "docker inspect -f '{{json .State}}' " + shlex.quote(name))
        if rc != 0:
            return None
        try:
            payload = json.loads(out.strip() or "{}")
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def _container_id(self, name: str) -> str:
        """Full immutable id for the exit ledger (the name can be reused)."""
        if not name or not name.startswith(project.name_prefix(self.config)):
            return ""
        rc, out, _err = self.shell(
            "docker inspect -f '{{.Id}}' " + shlex.quote(name))
        return str(out or "").strip() if rc == 0 else ""

    def _remove_container(self, name: str, expected_id: str = "") -> bool:
        """Remove exactly the container id recorded at launch, never a name heir.

        Docker may reuse a name immediately.  Resolve the name only to verify
        it still denotes the recorded immutable id, then remove by that full
        id so a replacement between inspect and rm cannot be targeted.
        """
        if not name.startswith(project.name_prefix(self.config) + SMOKE_JOB_PREFIX):
            self._remove_refused(name, "name prefix")
            return False
        cid = self._container_key(expected_id)
        if not cid:
            self._remove_refused(name, "no recorded container id")
            return False
        actual = self._container_key(self._container_id(name))
        if not actual or actual != cid:
            self._remove_refused(
                name, f"container id mismatch: recorded {cid!r}, current {actual!r}")
            return False
        rc, out, _err = self.shell(
            'docker inspect -f \'{{index .Config.Labels "wakey.owner"}}\' '
            + shlex.quote(name))
        owner = (out or "").strip()
        if rc != 0 or owner != self.config["owner"]:
            self._remove_refused(name, f"owner label {owner!r}")
            return False
        # Re-check immediately before the destructive action.  The command
        # still addresses the immutable id, not the reusable name.
        current = self._container_key(self._container_id(name))
        if current != cid:
            self._remove_refused(
                name, f"container id changed: recorded {cid!r}, current {current!r}")
            return False
        rc, out, err = self.shell("docker rm " + shlex.quote(cid))
        if rc != 0:
            self._remove_refused(name, f"docker rm failed: {(err or out).strip()[-120:]}")
            return False
        queue.append_log(self.project, "remove", container=name, container_id=cid,
                         daemon=self.job_id)
        guard.audit("remove", f"container={name} id={cid}")
        return True

    def _remove_launch_container(self, row: dict[str, Any], name: str) -> str:
        """Remove a failed launch's container only after checking our name and labels.

        The caller has already checked that no container with this name existed
        before ``docker run``.  A failed inspect means ``docker run`` created
        nothing (for example a missing image), so there is nothing to remove.
        Return ``removed``, ``absent``, or ``refused`` for the row's audit trail.
        """
        if not name.startswith(project.name_prefix(self.config) + SMOKE_JOB_PREFIX):
            self._remove_refused(name, "name prefix")
            return "refused"
        rc, out, _err = self.shell(
            "docker inspect -f '{{json .Config.Labels}}' " + shlex.quote(name))
        if rc != 0:
            return "absent"
        try:
            labels = json.loads((out or "").strip() or "{}")
        except ValueError:
            labels = None
        expected = {"wakey.owner": str(self.config.get("owner") or ""),
                    "wakey.project": self.project,
                    "wakey.job": str(row.get("name") or "")}
        if not isinstance(labels, dict) or any(
                labels.get(key) != value for key, value in expected.items()):
            self._remove_refused(name, f"failed-launch labels {labels!r}")
            return "refused"
        actual = self._container_key(self._container_id(name))
        if not actual:
            self._remove_refused(name, "failed-launch created no recorded container id")
            return "refused"
        # The failed creation is still our own iff it did not exist before the
        # probe and its labels name this exact project/job.  Record its id on
        # the row first; all later deletion checks use that immutable id.
        row["container_id"] = actual
        return "removed" if self._remove_container(name, actual) else "refused"

    def _remove_refused(self, name: str, reason: str) -> None:
        queue.append_log(self.project, "remove-refused", container=name, reason=reason,
                         daemon=self.job_id)
        guard.audit("remove-refused", f"container={name} reason={reason}")

    def _save_container_logs(self, row: dict[str, Any], *, rc: int, stdout: Any,
                             stderr: Any) -> dict[str, Any]:
        """Keep stdout and stderr in the queue job folder before removing a container.

        Keep the newest bytes of each stream up to ``CONTAINER_LOG_MAX_BYTES``.
        Any failure is returned as evidence and tells the caller not to remove the
        container: its logs are the only remaining diagnostic copy.
        """
        if rc != 0:
            detail = " ".join(str(stderr or stdout or "").split())[-240:]
            return {"logs_error": f"docker logs rc={rc}: {detail or 'no detail'}"}
        job_id = str(row.get("job_id") or "")
        if not job_id or "/" in job_id or "\\" in job_id or job_id in (".", ".."):
            return {"logs_error": f"invalid job_id for log folder: {job_id!r}"}
        directory = state.job_dir(job_id) / "container-logs"
        targets = {
            "logs_stdout": directory / "stdout.log",
            "logs_stderr": directory / "stderr.log",
        }
        streams = {"logs_stdout": stdout, "logs_stderr": stderr}
        truncated = False
        try:
            directory.mkdir(parents=True, exist_ok=True)
            for key, target in targets.items():
                value = streams[key]
                if isinstance(value, bytes):
                    raw = value
                else:
                    raw = str(value or "").encode("utf-8", "replace")
                if len(raw) > CONTAINER_LOG_MAX_BYTES:
                    raw = raw[-CONTAINER_LOG_MAX_BYTES:]
                    truncated = True
                target.write_bytes(raw)
        except (OSError, ValueError) as err:
            return {"logs_error": f"{type(err).__name__}: {str(err)[:200]}"}
        return {"logs_dir": str(directory),
                "logs_stdout": str(targets["logs_stdout"]),
                "logs_stderr": str(targets["logs_stderr"]),
                **({"logs_truncated": True} if truncated else {})}

    def _launched_by_daemon(self, name: str, container_id: str = "") -> bool:
        """An active row this daemon launched owns its archive-then-close path."""
        cid = self._container_key(container_id)
        return any(
            str(row.get("status")) in ACTIVE and row.get("launched")
            and str(row.get("container") or "") == name
            and (not cid or self._container_key(row.get("container_id")) == cid)
            for row in queue.all_rows(self.project))

    def _exit_row(self, container: str, job: str = "",
                  container_id: str = "") -> dict[str, Any] | None:
        """The active queue row for this immutable container, if owned here."""
        cid = self._container_key(container_id)
        for row in queue.all_rows(self.project):
            if str(row.get("status")) not in ACTIVE:
                continue
            if cid:
                if self._container_key(row.get("container_id")) == cid:
                    return row
                continue
            if str(row.get("container") or "") == container:
                return row
        return None

    def _archive_exit_logs(self, row: dict[str, Any], rc: int, stdout: Any,
                           stderr: Any) -> dict[str, Any]:
        """Archive an adopted row's logs before its exit is published."""
        archive = self._save_container_logs(row, rc=rc, stdout=stdout, stderr=stderr)
        if archive.get("logs_error"):
            row["container_logs_error"] = archive["logs_error"]
        else:
            row["container_logs"] = archive
        try:
            queue.write_row(row)
        except (OSError, queue.QueueError) as err:
            row["container_logs_error"] = f"row update failed: {type(err).__name__}: {err}"
        return archive

    def _close_launched(self, now: float) -> None:
        """Close and remove the smoke containers this daemon launched."""
        for row in queue.all_rows(self.project):
            if str(row.get("status")) not in ACTIVE or not row.get("launched"):
                continue
            name = str(row.get("container") or "")
            cid = self._container_key(row.get("container_id"))
            if not cid:
                # A historical row without a recorded id is not permission to
                # inspect, archive or remove whichever container has its name.
                continue
            died = self._die_lookup(name, cid)
            state_now = self._container_state(cid)
            if state_now is None:
                resolved = monitor.resolve_finished(name, str(row.get("name") or ""),
                                                    removed=True,
                                                    die_code=monitor._as_int(died.get("exit")),
                                                    started_at=row.get("started_at"),
                                                    die_at=died.get("at"), tick=now)
                self._close_row(row, now, resolved["exit_code"], resolved["state"],
                                resolved["source"], name, emit=True,
                                label=resolved["label"],
                                duration=resolved["duration_s"],
                                ended_at=resolved["ended_at"],
                                die_code=monitor._as_int(died.get("exit")),
                                die_at=died.get("at"), die_id=str(died.get("id") or ""))
                self._mark_delivered(str(row.get("name") or ""), name, cid)
                continue
            if state_now.get("Running"):
                continue
            code = state_now.get("ExitCode")
            try:
                exit_code = int(code) if code is not None else None
            except (TypeError, ValueError):
                exit_code = None
            # Read both channels from the same full ``docker logs`` call.  The
            # old path classified stdout alone, losing the traceback on stderr;
            # it also passed an empty scan to resolve_finished, so a WAKEY
            # loss=nan line was labelled unknown_failure.
            log_rc, log_out, log_err = self.shell(
                "docker logs " + shlex.quote(cid))
            log_text = "".join(
                item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item or "")
                for item in (log_out, log_err))
            scan = digest.clip_lines(log_text.splitlines()) if log_rc == 0 else []
            archive = self._save_container_logs(
                row, rc=log_rc, stdout=log_out, stderr=log_err)
            if archive.get("logs_error"):
                row["container_logs_error"] = archive["logs_error"]
            else:
                row["container_logs"] = archive
            info = {"id": cid,
                    "running": False, "status": str(state_now.get("Status") or "exited"),
                    "oom_killed": state_now.get("OOMKilled") is True,
                    "started_at": state_now.get("StartedAt"),
                    "finished_at": state_now.get("FinishedAt"),
                    "exit_code": exit_code}
            resolved = monitor.resolve_finished(
                name, str(row.get("name") or ""), info=info,
                scan=scan, started_at=row.get("started_at"),
                die_at=died.get("at"), tick=now)
            self._close_row(row, now, resolved["exit_code"], resolved["state"],
                            resolved["source"], name, emit=True,
                            label=resolved["label"],
                            duration=resolved["duration_s"], scan=scan,
                            ended_at=resolved["ended_at"], info=info,
                            die_code=monitor._as_int(died.get("exit")),
                            die_at=died.get("at"), die_id=str(died.get("id") or ""))
            self._mark_delivered(str(row.get("name") or ""), name, cid)
            if archive.get("logs_error"):
                self._remove_refused(name, "container logs were not saved: "
                                     + str(archive["logs_error"]))
            else:
                self._remove_container(name, cid)

    # -- adopt -------------------------------------------------------------

    def _close_finished(self, now: float, previous: list[str], current: list[str],
                        emitted: list[dict[str, Any]]) -> None:
        """Close the row of an adopted job whose container is gone.

        A row adopted from a running container is only its shadow in the queue;
        when the container disappears (or a ``container_exited`` event fires for
        it) the row must reach a terminal state, otherwise ``active`` counts
        ghosts and the queue refuses to launch although no container runs.  The
        exit code decides done vs failed; the source is recorded.

        A restarted daemon has no memory of the containers it saw before, so an
        adopted row whose container is not in ``docker ps`` now is closed on the
        first tick: from the status table when it already says the job ended, and
        as ``container disappeared`` when the table has no row either.  Rows the
        queue launched itself are never closed here (the table may be stale).
        """
        exited: dict[str, dict[str, Any]] = {}
        for event in emitted:
            if str(event.get("rule") or "") != "container_exited":
                continue
            evidence = event.get("evidence") or {}
            cid = self._container_key(evidence.get("container_id"))
            if cid:
                exited[cid] = event
                self._mark_delivered(str(evidence.get("job") or ""),
                                     str(evidence.get("container") or ""), cid)
        rows = queue.all_rows(self.project)
        table = self._status_by_job()
        closed: set[str] = set()
        live_ids = set((getattr(self.monitor.state, "running_ids", {}) or {}).values())
        for row in rows:
            if str(row.get("status")) not in ACTIVE or not row.get("adopted"):
                continue
            if str(row.get("job_id") or "") in closed:
                continue
            name = str(row.get("container") or "")
            cid = self._container_key(row.get("container_id"))
            job = str(row.get("name") or project.job_from_container(self.config, name) or "")
            if cid:
                if cid in live_ids:
                    continue
                event = exited.get(cid) or {}
                # If the label now belongs to another id, a name-keyed watcher
                # status row is about the newcomer and is not this run's evidence.
                scoped_table = {} if name in current else table
                exit_code, state_text, source, duration, ended_at = self._exit_info(
                    name, job, scoped_table, event or None,
                    started_at=row.get("started_at"), now=now, container_id=cid)
                self._close_row(row, now, exit_code, state_text, source, name,
                                duration=duration, seq=event.get("seq"),
                                label=event.get("label"), ended_at=ended_at)
                closed.add(str(row.get("job_id") or ""))
                self._mark_delivered(job, name, cid)
                continue
            # Legacy adopted rows have no recorded id.  They may be closed from
            # disappearance/status as before, but never used to remove a
            # container and never matched to any cid-bearing exit event.
            if not name or name in current:
                continue
            exit_code, state_text, source, duration, ended_at = self._exit_info(
                name, job, table, None,
                started_at=row.get("started_at"), now=now)
            self._close_row(row, now, exit_code, state_text, source, name,
                            duration=duration, ended_at=ended_at)
            self._mark_delivered(job, name)

    def _exit_info(self, name: str, job: str, table: dict[str, dict[str, str]],
                   event: dict[str, Any] | None, *,
                   started_at: Any = None,
                   now: float | None = None,
                   container_id: str = ""
                   ) -> tuple[int | None, str, str, float | None, float | None]:
        """Exit code, status text and source for a container that is gone.

        Delegates to :func:`monitor.resolve_finished` so the row uses the same
        precedence as the event: event -> inspect -> docker events die ->
        per-watcher status table -> unknown.
        """
        entry = table.get(job) or {}
        if not entry:
            stripped = project.job_from_container(self.config, name)
            entry = table.get(stripped or "") or {}
        status = {**entry,
                  "exit_code": _column(entry, "exit_code", "exit", "code"),
                  "state": _column(entry, "state", "status", "result"),
                  "time_utc": _column(entry, "time_utc", "time", "ended_utc"),
                  "duration_s": _column(entry, "duration_s", "duration", "wall_s",
                                        "seconds")} if entry else None
        died = self._die_lookup(name, container_id)
        die_code = monitor._as_int(died.get("exit"))
        resolved = monitor.resolve_finished(
            name, job, event=event or None, die_code=die_code,
            status=status, status_path="", removed=True,
            started_at=started_at, die_at=died.get("at"), tick=now)
        state_text = resolved["state"]
        if state_text == "removed":
            state_text = "unknown"
        return (resolved["exit_code"], state_text, resolved["source"],
                resolved["duration_s"], resolved["ended_at"])

    def _read_die_events(self, now: float) -> None:
        """Record exit codes from ``docker events … die`` for our containers only.

        Read-only and local: the daemon filters to the project's container prefix,
        so another user's containers are never inspected.  ``--until`` makes the
        query return immediately instead of streaming.
        """
        prefix = project.name_prefix(self.config)
        if not prefix:
            return
        since = (float(self._cursor_value("since") or 0.0) or self.previous_tick
                 or self._previous_heartbeat() or (now - 3600.0))
        argv = ["docker", "events",
                "--since", str(int(since)), "--until", str(int(now) + 1),
                "--filter", "type=container", "--filter", "event=die",
                "--format",
                "{{.Time}}|{{.Actor.Attributes.name}}|{{.Actor.Attributes.exitCode}}"
                "|{{.Actor.ID}}"]
        proc = self.runner.run(argv)
        self.state.events_since = now
        text = (proc.stdout or "") if proc.returncode == 0 else ""
        if isinstance(text, bytes):
            text = text.decode(errors="replace")
        for line in text.splitlines():
            parts = [item.strip() for item in line.split("|")]
            if len(parts) < 3 or not parts[1].startswith(prefix):
                continue
            try:
                code = int(parts[2])
            except (TypeError, ValueError):
                continue
            container_id = parts[3] if len(parts) > 3 else ""
            try:
                when = float(parts[0])
            except (TypeError, ValueError):
                when = float(now)
            cid = self._container_key(container_id)
            if not cid:
                continue
            self.state.die[f"id:{cid}"] = {"exit": code, "at": when, "id": cid,
                                            "name": parts[1]}
            self.die_window.append({"container": parts[1], "exit": code,
                                    "id": container_id, "time": when})
        if len(self.state.die) > 200:
            keep = sorted(self.state.die.items(),
                          key=lambda item: float(item[1].get("at") or 0.0))[-200:]
            self.state.die = dict(keep)
        self.die_window = self.die_window[-200:]
        self._save_cursor(now)

    def _status_by_job(self) -> dict[str, dict[str, str]]:
        """The project's status tables merged, keyed by job name (one read each).

        A project may run several queue watchers (v8), each with its own runlog
        dir: every ``status_file`` is read in config order and a later watcher's
        row wins for the same job name.
        """
        migration = self.config.get("migration") or {}
        files = [str(w.get("status_file") or "")
                 for w in project.watcher_list(self.config)]
        flat = str(migration.get("status_file") or "")
        if flat and flat not in files:
            files.append(flat)
        by_job: dict[str, dict[str, str]] = {}
        for status_file in files:
            if not status_file:
                continue
            for row in monitor.parse_status_rows(self.read_text(status_file) or ""):
                job = _column(row, "job", "name", "container", "run")
                if job:
                    by_job[job] = row
        return by_job

    def _close_row(self, row: dict[str, Any], now: float, exit_code: int | None,
                   state_text: str, source: str, container: str,
                   emit: bool = False, duration: float | None = None,
                   label: str | None = None, seq: int | None = None,
                   scan: list[str] | None = None,
                   ended_at: float | None = None,
                   info: dict[str, Any] | None = None,
                   die_code: int | None = None,
                   die_at: Any = None,
                   die_id: str = "") -> dict[str, Any] | None:
        if exit_code is None and state_text in ("unknown", "removed"):
            status = "unknown"
        else:
            ok = exit_code == 0 or state_text == "done"
            status = "done" if ok else "failed"
        row["status"] = status
        if status == "unknown":
            row["reason"] = (f"unknown: container {container or '?'} gone, "
                             f"no exit code ({source})")
        else:
            row["reason"] = f"{status}: container {container or '?'} gone ({source})"
        row["ended_at"] = ended_at if ended_at is not None else now
        # The wake carried these from the start; the row kept neither, so a job
        # could not be inspected after the container was removed (2026-12-14).
        row["exit_code"] = exit_code
        row["exit_source"] = source
        try:
            started = float(row.get("started_at") or 0.0)
        except (TypeError, ValueError):
            started = 0.0
        if duration is not None:
            row["duration_s"] = duration
        else:
            row["duration_s"] = round(max(0.0, now - started), 3) if started else None
        row.setdefault("history", []).append(
            {"at": queue.iso(now), "status": status, "reason": row["reason"],
             "exit_code": exit_code, "source": source})
        queue.write_row(row)
        queue.append_log(self.project, "close", job=str(row.get("job_id")),
                         container=container, status=status, source=source,
                         exit_code=exit_code)
        event = None
        if emit:
            event = self._emit_exit(
                row, now, exit_code, state_text, source, container,
                label=label, scan=scan, info=info, die_code=die_code,
                die_at=die_at, die_id=die_id)
        if status == "unknown":
            self._add_pending(now, row, container,
                              seq if seq is not None else (event or {}).get("seq"))
        return event

    def _emit_exit(self, row: dict[str, Any], now: float, exit_code: int | None,
                   state_text: str, source: str, container: str, *,
                   label: str | None = None, scan: list[str] | None = None,
                   info: dict[str, Any] | None = None,
                   die_code: int | None = None, die_at: Any = None,
                   die_id: str = "") -> dict[str, Any] | None:
        """Close-path adapter: publication happens only in the shared emitter."""
        del exit_code, state_text, source  # resolved again from the best source
        return self.monitor.emit_container_exit(
            now, container, str(row.get("name") or ""), info=info, probe=False,
            status=None, die_code=die_code, die_at=die_at, die_id=die_id,
            started_at=row.get("started_at"), scan=scan, row=row,
            label=label)

    def _emit_launch_failed(self, row: dict[str, Any], rc: int, detail: str,
                            container: str, cleanup: str) -> dict[str, Any]:
        """Publish one immediate, never-held wake for a container Docker did not start."""
        job = str(row.get("name") or "")
        evidence = {"container": container, "docker_rc": rc, "error": detail,
                    "cleanup": cleanup}
        if cleanup == "preexisting":
            evidence["preexisting"] = True
        if row.get("container_id"):
            evidence["container_id"] = self._container_key(row.get("container_id"))
        event = {"rule": "launch_failed", "label": "launch_failed",
                 "job": job, "job_name": job,
                 "target": str(self.config.get("target") or ""),
                 "project": self.project, "monitor_id": self.job_id,
                 "source": "docker run", "evidence": evidence,
                 "log_tail": detail.splitlines()[-20:], "log_scan": []}
        event["digest"] = digest.render_monitor_event(event)
        self._emit(event)
        return event

    # -- pending unknown: a correction a few ticks later --------------------

    PENDING_TICKS = 5

    def _load_pending(self) -> list[dict[str, Any]]:
        data = read_json(state.pending_unknown_path(self.project), {}) or {}
        pending = data.get("pending")
        if not isinstance(pending, list):
            return []
        return [dict(item) for item in pending if isinstance(item, dict)]

    def _save_pending(self, pending: list[dict[str, Any]]) -> None:
        path = state.pending_unknown_path(self.project)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, {"project": self.project, "pending": pending,
                          "written_at": state.iso_now()})
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _add_pending(self, now: float, row: dict[str, Any], container: str,
                     seq: Any) -> None:
        """Record a row closed as unknown so a later status row can correct it."""
        job = str(row.get("name") or "")
        if not job or not container:
            return
        pending = self._load_pending()
        if any(str(item.get("job")) == job and str(item.get("container")) == container
               for item in pending):
            return
        pending.append({"job": job, "job_id": str(row.get("job_id") or ""),
                        "container": container,
                        "container_id": self._container_key(row.get("container_id")),
                        "closed_at": float(now),
                        "ticks_left": self.PENDING_TICKS, "seq": seq})
        self._save_pending(pending)

    def _correct_unknown(self, now: float) -> list[dict[str, Any]]:
        """Re-check pending unknown rows: die events and the status tables.

        One correction event per row (``correction_of`` = the unknown event's
        seq), the row is updated, nothing is ever downgraded from done to
        failed, and an entry that gets no source in five ticks expires silently.
        """
        pending = self._load_pending()
        if not pending:
            return []
        table = self._status_by_job()
        rows = queue.all_rows(self.project)
        by_id = {str(row.get("job_id") or ""): row for row in rows if row.get("job_id")}
        emitted: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        for entry in pending:
            job = str(entry.get("job") or "")
            container = str(entry.get("container") or "")
            cid = self._container_key(entry.get("container_id"))
            died = self._die_lookup(container, cid)
            die_code = monitor._as_int(died.get("exit"))
            status_entry = table.get(job) or {}
            if not status_entry and container:
                try:
                    stripped = project.job_from_container(self.config, container)
                except project.ProjectError:
                    stripped = ""
                status_entry = table.get(stripped or "") or {}
            status = {**status_entry,
                      "exit_code": _column(status_entry, "exit_code", "exit", "code"),
                      "state": _column(status_entry, "state", "status", "result"),
                      "time_utc": _column(status_entry, "time_utc", "time", "ended_utc"),
                      "duration_s": _column(status_entry, "duration_s", "duration",
                                            "wall_s", "seconds")} if status_entry else None
            candidate = by_id.get(str(entry.get("job_id") or ""))
            row = candidate
            if row is not None and (str(row.get("status")) != "unknown"
                                    or (cid and self._container_key(row.get("container_id")) != cid)):
                row = None
            if not cid and container:
                # A pending entry written before ids were recorded cannot be
                # applied to a different later run merely because the name matches.
                row = None
            resolved = monitor.resolve_finished(container, job, die_code=die_code,
                                                status=status, status_path="",
                                                started_at=(row or {}).get("started_at"),
                                                die_at=died.get("at"), tick=now)
            if not (resolved["exit_code"] is not None
                    or resolved["state"] in monitor.FINISHED_STATES):
                left = int(entry.get("ticks_left") or 0) - 1
                if left > 0:
                    entry["ticks_left"] = left
                    keep.append(entry)
                continue
            if candidate is not None and str(candidate.get("status")) == "done" \
                    and not (resolved["exit_code"] == 0 or resolved["state"] == "done"):
                # never done -> failed: drop the pending entry, leave the row
                continue
            event = self.monitor.emit_container_exit(
                now, container, job, status=status, status_path="", die_code=die_code,
                die_at=died.get("at"), die_id=cid,
                started_at=(row or {}).get("started_at"), row=row,
                correction_of=entry.get("seq"), previous="unknown",
                note="correction: previously reported unknown")
            if event is None:
                continue
            evidence = event.get("evidence") or {}
            resolved = {"exit_code": evidence.get("exit_code"),
                        "state": evidence.get("status") or "exited",
                        "source": str(event.get("source") or ""),
                        "label": str(event.get("label") or ""),
                        "duration_s": evidence.get("duration_s"),
                        "ended_at": evidence.get("ended_at")}
            emitted.append(event)
            guard.audit("correction",
                        f"job={job} container={container} "
                        f"exit={resolved['exit_code']} "
                        f"correction_of={entry.get('seq')} source={resolved['source']}")
            queue.append_log(self.project, "correction", job=job,
                             container=container, exit_code=resolved["exit_code"],
                             status=resolved["state"], source=resolved["source"],
                             correction_of=entry.get("seq"))
            if row is not None:
                self._close_row(row, now, resolved["exit_code"], resolved["state"],
                                resolved["source"], container, duration=resolved["duration_s"],
                                label=resolved["label"], ended_at=resolved["ended_at"])
                row["correction_of"] = entry.get("seq")
                queue.write_row(row)
        self._save_pending(keep)
        return emitted

    @staticmethod
    def _container_key(value: Any) -> str:
        """Canonical Docker id used in queue rows (never a display name)."""
        return monitor._id_key(str(value or ""))

    def _adopted_job_id(self, job: str, cid: str, rows: list[dict[str, Any]]) -> str:
        """A fresh, deterministic id for a newly observed Docker run.

        Determinism by full id makes a daemon restart idempotent; the name is
        only readable decoration.  If an unrelated row happens to own the
        friendly id, lengthen the id suffix (then disambiguate) rather than
        overwriting that row.
        """
        rows_by_id = {str(row.get("job_id") or ""): row for row in rows}
        prefix = f"{self.project}-adopted-"
        # Keep journal filenames within their 128-character safe limit.
        stem_max = max(1, 96 - len(prefix) - len(job))
        stem = job[:stem_max]
        for width in (12, 16, 24, 64, len(cid)):
            suffix = cid[:width] or "noid"
            candidate = f"{prefix}{stem}-{suffix}"
            existing = rows_by_id.get(candidate)
            if existing is None or self._container_key(existing.get("container_id")) == cid:
                return candidate
        base = candidate
        number = 2
        while f"{base}-{number}" in rows_by_id:
            number += 1
        return f"{base}-{number}"

    def _adopt(self, now: float, containers: list[str]) -> None:
        for name in containers:
            job = project.job_from_container(self.config, name)
            if job is None:
                continue
            family, matched = project.family_for_name(self.config, job)
            self._note_family(job, family, matched)
            # What the container says about itself: the cards it holds and when it
            # really started.  The id from this same inspect snapshot is the key.
            info = (getattr(self.monitor, "last_infos", None) or {}).get(name) or {}
            cid = self._container_key(info.get("id"))
            if not cid:
                # Without an immutable id a name is not evidence of identity.
                continue
            cards = monitor.mapped_gpus(info)
            started = monitor.parse_started_at(str(info.get("started_at") or ""))
            rows = queue.all_rows(self.project)
            bound = [row for row in rows
                     if self._container_key(row.get("container_id")) == cid]
            row = bound[-1] if bound else None
            newly_bound = False
            if row is None:
                # A submitted row is a reservation for one execution only:
                # its first observed cid binds it; every later cid gets its own.
                ready = [item for item in rows
                         if str(item.get("name") or "") == job
                         and str(item.get("status") or "") == "ready"
                         and not self._container_key(item.get("container_id"))
                         and not item.get("launched")]
                if ready:
                    row = ready[0]
                    row["container_id"] = cid
                    newly_bound = True
            if row is not None:
                prior_status = str(row.get("status") or "")
                changed = newly_bound
                if cards is not None and list(row.get("gpus") or []) != list(cards):
                    row["gpus"] = list(cards)
                    changed = True
                if started is not None:
                    try:
                        old_started = float(row.get("started_at") or 0.0)
                    except (TypeError, ValueError):
                        old_started = 0.0
                    if old_started == 0.0 or abs(old_started - started) > 0.001:
                        row["started_at"] = started
                        changed = True
                # The same immutable id seen again (including after Docker or
                # daemon restart) continues this row.  A different id can
                # never reach this branch, so finished rows are never reopened.
                if newly_bound or prior_status == "ready" or prior_status in TERMINAL:
                    if prior_status == "ready" or prior_status in TERMINAL:
                        row["status"] = "running"
                        row["adopted"] = True
                        row["container"] = name
                        row["started_at"] = started or row.get("started_at") or now
                        if row.get("family") not in (self.config.get("families") or {}):
                            row["family"] = family
                        if not row.get("expect_min"):
                            row["expect_min"] = self._family_expect_min(family)
                        row.setdefault("history", []).append(
                            {"at": queue.iso(now), "status": "running",
                             "reason": "adopted", "container_id": cid})
                    changed = True
                if changed:
                    queue.write_row(row)
                    if prior_status in TERMINAL or prior_status == "ready":
                        queue.append_log(self.project, "adopt",
                                         job=str(row.get("job_id")), container=name,
                                         container_id=cid,
                                         reason="running container")
                continue
            job_id = self._adopted_job_id(job, cid, rows)
            adopted = {
                "job_id": job_id, "project": self.project,
                "name": job, "family": family,
                "expect_min": self._family_expect_min(family),
                "command": [], "gpus": list(cards or []), "env": {}, "status": "running",
                "reason": "adopted running container", "container": name,
                "container_id": cid,
                "shadow": False, "adopted": True, "started_at": started or now,
                "submitted_at": queue.iso(now), "history": [{"at": queue.iso(now),
                                                             "status": "running",
                                                             "reason": "adopted",
                                                             "container_id": cid}],
            }
            try:
                queue.write_row(adopted)
            except queue.QueueError:  # pragma: no cover - defensive
                continue
            queue.append_log(self.project, "adopt", job=adopted["job_id"],
                             container=name, container_id=cid,
                             reason="running container")

    # -- first-tick reconcile ----------------------------------------------

    def _previous_heartbeat(self) -> float | None:
        """The last heartbeat of any earlier monitor or daemon for this project."""
        now = self.clock()
        best: float | None = None
        try:
            directories = sorted(state.jobs_dir().iterdir())
        except OSError:
            directories = []
        for directory in directories:
            if directory.name == self.job_id or not (directory / "meta.json").is_file():
                continue
            meta = state.load_meta(directory) or {}
            if str(meta.get("kind") or "") not in ("monitor", "daemon"):
                continue
            name = str(meta.get("project") or "")
            if name and name != self.project:
                continue
            stamp = meta.get("heartbeat_at") or meta.get("started_at")
            if isinstance(stamp, (int, float)) and stamp <= now:
                best = stamp if best is None else max(best, stamp)
        try:
            paths = sorted(state.daemons_dir().glob("*.json"))
        except OSError:
            paths = []
        for path in paths:
            row = read_json(path, {}) or {}
            if str(row.get("project") or "") != self.project:
                continue
            stamp = row.get("written_at") or row.get("last_tick_at")
            if isinstance(stamp, (int, float)) and stamp <= now:
                best = stamp if best is None else max(best, stamp)
        return best

    def _reconcile(self, now: float) -> list[dict[str, Any]]:
        """Report jobs that ended while no engine of this project was watching.

        The cursor is the project's, not this process's: ``since`` is the last
        tick of the previous daemon, so an exit in the restart gap is still
        inside the window.  Die events come first (they carry the exit code of a
        ``--rm`` container), the status tables second.  Dedupe is by job plus
        container id, or the row's end time when the container is already gone,
        so a second start cannot send the same exit twice.
        """
        self.reconciled = True
        self.since = self.previous_tick if self.previous_tick is not None \
            else self._previous_heartbeat()
        rule = (self.rules_config.get("rules") or {}).get("container_exited") or {}
        if not rule.get("enabled"):
            return []
        pattern = str(self.rules_config.get("name_regex") or "")
        exclude = list(self.rules_config.get("exclude") or [])
        emitted: list[dict[str, Any]] = []
        jobs: set[str] = set()
        self._seed_delivered_from_log()
        pending = self._load_pending()
        all_rows = queue.all_rows(self.project)
        rows_by_cid = {self._container_key(row.get("container_id")): row
                       for row in all_rows if self._container_key(row.get("container_id"))}

        for item in self.die_window:
            name = str(item.get("container") or "")
            cid = self._container_key(item.get("id"))
            if not cid:
                continue
            job = project.job_from_container(self.config, name)
            if not job or not monitor.select_containers([name], pattern, exclude):
                continue
            if any(str(entry.get("job") or "") == job
                   and self._container_key(entry.get("container_id")) == cid
                   for entry in pending):
                continue
            keys = {f"{job}|id:{cid}"}
            if keys & set(self.delivered):
                continue
            status = {"exit_code": item.get("exit"), "state": "exited",
                      "time_utc": monitor.iso_utc(item.get("time") or now)}
            event = self.monitor.emit_status_exit(
                now, name, job, status=status, source="docker events",
                note="ended while no daemon was running; from the docker events log",
                started_at=(rows_by_cid.get(cid) or {}).get("started_at"),
                die_at=item.get("time"), die_code=monitor._as_int(item.get("exit")),
                die_id=cid, row=rows_by_cid.get(cid))
            if event:
                for key in keys:
                    self.delivered[key] = float(now)
                emitted.append(event)
                jobs.add(job)

        status_file = str((self.config.get("migration") or {}).get("status_file") or "")
        rows = monitor.parse_status_rows(self.read_text(status_file) or "") if status_file else []
        rows_by_name: dict[str, dict[str, Any]] = {}
        for item in all_rows:
            name_key = str(item.get("name") or "")
            if name_key:
                rows_by_name[name_key] = item
        for row in rows:
            job = _column(row, "job", "name", "container", "run")
            if not job or _column(row, "state", "status", "result") not in TERMINAL:
                continue
            if job in jobs:
                continue
            # A name-only legacy status row cannot prove which execution ended.
            # Do not use it to wake or close a cid-bound run.
            stamp = monitor.parse_log_ts(_column(row, "time_utc", "time", "ended_utc"))
            if self.since is not None and stamp is not None and stamp <= self.since:
                continue
            try:
                container = project.container_name(self.config, job)
            except project.ProjectError:
                continue
            if not monitor.select_containers([container], pattern, exclude):
                continue
            live_row = rows_by_name.get(job)
            cid = self._container_key((live_row or {}).get("container_id"))
            keys = {f"{job}|id:{cid}"} if cid else {f"{job}|{container}"}
            if stamp is not None:
                keys.add(f"{job}|id:{cid}|tsv:{int(stamp)}" if cid
                         else f"{job}|tsv:{int(stamp)}")
            if keys & set(self.delivered):
                continue
            raw_exit = _column(row, "exit", "exit_code", "code")
            try:
                exit_code: int | None = int(float(raw_exit)) if raw_exit else None
            except ValueError:
                exit_code = None
            status = {"job": job, "exit_code": exit_code,
                      "state": _column(row, "state", "status", "result"),
                      "time_utc": _column(row, "time_utc", "time", "ended_utc"),
                      "duration_s": _column(row, "duration_s", "duration", "wall_s",
                                            "seconds"),
                      "started_at": _column(row, "started_at", "start_utc")}
            event = self.monitor.emit_status_exit(
                now, container, job, status=status,
                started_at=((live_row or {}).get("started_at")
                            or status.get("started_at")),
                die_code=monitor._as_int(self._die_lookup(container, cid).get("exit")),
                die_at=self._die_lookup(container, cid).get("at"),
                die_id=cid,
                row=live_row)
            if event:
                for key in keys:
                    self.delivered[key] = float(now)
                emitted.append(event)
                jobs.add(job)

        self._save_cursor(now)
        if emitted:
            queue.append_log(self.project, "reconcile",
                             detail=f"since={self.since} events={len(emitted)}",
                             daemon=self.job_id)
        return emitted

    # -- shadow ------------------------------------------------------------

    def _family_expect_min(self, family: str) -> float | None:
        entry = (self.config.get("families") or {}).get(family) or {}
        value = entry.get("expect_min")
        try:
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _note_family(self, job: str, family: str, matched: bool) -> None:
        """Log once when a watcher-launched job had to fall back to the default family."""
        if matched:
            return
        key = f"family:{job}"
        if key in self.state.skipped:
            return
        self.state.skipped[key] = f"default family {family}"
        queue.append_log(self.project, "family-default", job=job, family=family,
                         reason="no family_match pattern named the job",
                         daemon=self.job_id)

    def _mirror(self, now: float) -> None:
        """Mirror only the jobs the watcher still has pending in its current plan."""
        migration = self.config.get("migration") or {}
        plan_file = str(migration.get("plan_file") or "")
        text = self.read_text(plan_file) if plan_file else None
        plan: list[str] = []
        seen: set[str] = set()
        for line in (text or "").splitlines():
            for token in line.split():
                if (token.startswith("#") or token in ("QUEUE_EMPTY", "plan", "default")
                        or token in seen):
                    continue
                seen.add(token)
                plan.append(token)
        existing = {str(row.get("name")): row for row in queue.all_rows(self.project)
                    if row.get("shadow")}
        # rows for jobs the watcher no longer has pending leave the table (archived)
        if text is not None:
            for name in sorted(existing):
                row = existing[name]
                if name in seen:
                    continue
                if str(row.get("status") or "") not in ("pending", "ready"):
                    continue
                try:
                    queue.archive_row(self.project, str(row.get("job_id")))
                except OSError:  # pragma: no cover - defensive
                    continue
                queue.append_log(self.project, "shadow-prune",
                                 job=str(row.get("job_id")),
                                 reason="not in the current watcher plan")
                existing.pop(name, None)
        for index, name in enumerate(plan):
            row = existing.get(name)
            if row:
                # the plan can be reordered in place: keep the recorded position current
                if str(row.get("status")) in ("pending", "ready"):
                    try:
                        stale = int(row.get("plan_index")) != index
                    except (TypeError, ValueError):
                        stale = True
                    if stale:
                        row["plan_index"] = index
                        queue.write_row(row)
                continue
            job_id = f"{self.project}-shadow-{name}"
            reason = f"shadow: watcher plan {plan_file}"
            family, matched = project.family_for_name(self.config, name)
            self._note_family(name, family, matched)
            row = {
                "job_id": job_id, "project": self.project, "name": name,
                "family": family,
                "expect_min": self._family_expect_min(family), "command": [],
                "gpus": [], "env": {}, "status": "pending", "reason": reason,
                "shadow": True, "plan_index": index, "submitted_at": queue.iso(now),
                "history": [{"at": queue.iso(now), "status": "pending",
                             "reason": reason}],
            }
            try:
                queue.write_row(row)
            except queue.QueueError:  # pragma: no cover - defensive
                continue
            queue.append_log(self.project, "shadow-add", job=job_id, reason=reason)
            existing[name] = row

    # -- loop --------------------------------------------------------------

    def run(self) -> int:
        engine = monitor.running_engine(self.project, "monitor")
        if engine is not None:
            raise DaemonError(f"project {self.project!r} already has a monitor running as "
                              f"{engine.get('id')}; one rules engine per project "
                              f"(stop the monitor first)")
        other = monitor.running_engine(self.project, "daemon")
        if other is not None and str(other.get("id") or "") != self.job_id:
            raise DaemonError(f"project {self.project!r} already has a daemon running as "
                              f"{other.get('id')} (pid {other.get('pid')}); one daemon per "
                              f"project (stop it first)")
        previous: Any = None
        if threading.current_thread() is threading.main_thread():
            try:
                previous = signal.signal(signal.SIGTERM, _handle_sigterm)
            except (ValueError, OSError):  # pragma: no cover - platform dependent
                previous = None
        try:
            self._start_meta()
            guard.audit("daemon-start", f"id={self.job_id} project={self.project} "
                                        f"shadow={self.shadow} poll={self.poll}")
            self._heartbeat(self.clock())
            while True:
                try:
                    self.tick()
                except DaemonIdle:
                    guard.audit("daemon-idle-stop",
                                f"id={self.job_id} project={self.project} "
                                f"idle_since={self.state.idle_since} "
                                f"limit_s={IDLE_STOP_SECONDS}")
                    self._finish_meta("idle_stopped")
                    return 0
                except DaemonStopped:
                    self._finish_meta("stopped")
                    return 0
                self.sleep(self.poll)
        except KeyboardInterrupt:  # pragma: no cover - interactive
            self._finish_meta("stopped")
            return 0
        except Exception as err:
            self._finish_meta("error")
            raise DaemonError(f"daemon {self.job_id} failed: {err}") from err
        finally:
            if previous is not None:
                try:
                    signal.signal(signal.SIGTERM, previous)
                except (ValueError, OSError):  # pragma: no cover
                    pass


def _handle_sigterm(signum: int, frame: Any) -> None:  # noqa: ARG001
    raise DaemonStopped(f"signal {signum}")


def _read_text(path: str) -> "str | None":
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(256 * 1024)
    except OSError:
        return None


def _column(row: dict[str, str], *names: str) -> str:
    """First non-empty value of *names* in one parsed status row."""
    for name in names:
        value = row.get(name)
        if value:
            return value
    return ""


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------

def load_project(name: str) -> dict[str, Any]:
    path = queue.config_path(name)
    if not path.is_file():
        raise DaemonError(f"no project config for {name!r} at {path}: "
                          "submit a job first, or copy the file there")
    try:
        return project.load(path)
    except project.ProjectError as err:
        raise DaemonError(f"project {name}: {err}") from err


def rules_for(config: dict[str, Any], path: str = "") -> dict[str, Any]:
    """The daemon's rules come from the project file alone.

    There is deliberately no second source: a rules file passed with ``--rules``
    is refused, because a hand-kept copy drifted from the config once already.
    """
    from wakey import rules as rules_mod

    if path:
        raise DaemonError(
            "the daemon does not take --rules: its rules are derived from the project "
            f"config ({project.FILE_NAME}: container, monitor, migration, rules)")
    try:
        return project.monitor_rules(config)
    except rules_mod.RulesError as err:
        raise DaemonError(f"project {config.get('project')}: {err}") from err


def run(project_name: str, *, shadow: bool = True, mode: str = "",
        poll: float | None = None,
        rules_path: str = "", once: bool = False, daemon_id: str = "") -> int:
    config_path = queue.config_path(project_name)
    config = load_project(project_name)
    rules_config = rules_for(config, rules_path)
    if poll is not None:
        rules_config["poll"] = float(poll)
    daemon = Daemon(project_name, config, rules_config, job_id=daemon_id, shadow=shadow,
                    mode=mode, config_path=config_path)
    if once:
        daemon._start_meta()
        try:
            decisions = daemon.tick()
        except DaemonIdle:
            guard.audit("daemon-idle-stop",
                        f"id={daemon.job_id} project={daemon.project} "
                        f"idle_since={daemon.state.idle_since} "
                        f"limit_s={IDLE_STOP_SECONDS}")
            daemon._finish_meta("idle_stopped")
            return 0
        except DaemonStopped:
            daemon._finish_meta("stopped")
            return 0
        print(f"daemon {daemon.job_id} tick mode={daemon.mode} "
              f"project={daemon.project} decisions={len(decisions)}")
        for decision in decisions:
            print(f"  {decision['action']:5} {decision['job']} "
                  f"gpus={decision['gpus']} reason={decision['reason']}")
        return 0
    return daemon.run()


def status(project_name: str = "") -> str:
    """One line per daemon heartbeat; stale ages are called out."""
    if not project_name:
        try:
            project_name = queue.default_project()
        except queue.QueueError:
            project_name = ""
    rows = state.read_daemons()
    if project_name:
        rows = [row for row in rows if row["project"] == project_name]
    if not rows:
        return "daemon: none running"
    lines = []
    for row in rows:
        age = row.get("age_s")
        poll = row.get("poll_s") or 0
        stale = ""
        if isinstance(age, (int, float)) and poll:
            if age > 3 * float(poll):
                stale = "  STALE"
        lines.append(f"daemon {row['project']} mode={row['mode']} shadow={row['shadow']} "
                     f"pid={row['pid']} alive={row['pid_alive']} age={age}s "
                     f"poll={poll}s target={row.get('target') or '-'}{stale}")
    return "\n".join(lines)


def status_json(project_name: str = "") -> str:
    """Machine-readable heartbeat rows for the self-service readiness check."""
    rows = state.read_daemons()
    if project_name:
        rows = [row for row in rows if row["project"] == project_name]
    return json.dumps(rows, sort_keys=True)
