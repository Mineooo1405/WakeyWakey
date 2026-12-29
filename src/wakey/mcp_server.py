"""Minimal MCP stdio server (JSON-RPC 2.0, no SDK) exposing wakey tools."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from wakey import __version__, digest as digest_mod, events, reap, remote as remote_mod, state
from wakey.util import read_json, write_json

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
# "started" is not a wake: an agent only cares about finished / stall / timeout,
# and "lost" (supervisor vanished) is a real failure the agent must see.
WAKE_TYPES = {"finished", "stall", "timeout", "lost"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "wait_for_event",
        "description": (
            "Block until a wakey-supervised job finishes, stalls, or times out, then return a "
            "short digest. Returns 'no event yet' before the deadline; call again then. "
            "Pass consumer to keep your own delivery cursor (default 'mcp'), and job_ids to wait "
            "only for those jobs; events of other jobs stay undelivered for this consumer. "
            "With --remote, wait_for_event returns project-monitor events for this consumer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_s": {
                    "type": "number",
                    "description": "seconds to block (default: WAKEY_MAX_WAIT, else 50)",
                },
                "consumer": {
                    "type": "string",
                    "description": "delivery cursor name; use one per caller (default: 'mcp')",
                },
                "job_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "only return (and mark delivered) events from these jobs",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_jobs",
        "description": "List recent wakey jobs with status, duration, label and command.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "job_digest",
        "description": "Return the digest for one job id without waiting.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "e.g. j20261209-1120-ab12"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wakey_submit",
        "description": (
            "Submit a job to the project queue. Returns the job id. Blocks nothing; use "
            "wait_for_event for the wake. Nothing launches until the dispatcher exists, so a "
            "row stays pending/ready/blocked. Needs the server: run `wakey mcp --remote HOST`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd_file": {"type": "string",
                             "description": "file with the server argv (JSON list or one per line)"},
                "name": {"type": "string"},
                "family": {"type": "string"},
                "chain": {"type": "string"},
                "after": {"type": "array", "items": {"type": "string"}},
                "gpus": {"type": "array", "items": {"type": "integer"}},
                "env": {"type": "object"},
                "mode": {"type": "string", "enum": ["agent", "chain"]},
                "project_file": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["cmd_file"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wakey_status",
        "description": (
            "Queue and job status for one project: ready/blocked/running rows, the paused flag, "
            "chain progress. Pass job_id for one row."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "chain": {"type": "string"},
                "project": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wakey_cancel",
        "description": (
            "Cancel a job: sets a CANCEL flag and moves a queued row to cancelled. The daemon "
            "stops its container; nothing is killed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}, "reason": {"type": "string"},
                           "project": {"type": "string"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wakey_note",
        "description": (
            "Record one journal entry for a job you were woken about: what the result was, "
            "what you decided, what happens next. Call it once per job after handling a wake. "
            "A note replaces the automatic entry for the same wake instead of duplicating it. "
            "A remote container job (visible only in the event log) is accepted, and a "
            "job-less event such as queue_empty writes a project-level entry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {"type": "string",
                        "description": ("job id from the wake line, e.g. e_both_s0; for a "
                                        "job-less event the rule name (queue_empty, held) "
                                        "is accepted too")},
                "text": {"type": "string",
                         "description": "result, decision and next step, in a few lines"},
                "seq": {"type": "integer",
                        "description": "wake seq from the wake line; defaults to this wake batch"},
            },
            "required": ["job", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wakey_register",
        "description": (
            "Register this live DSH session for a project. The plugin's fresh "
            "live-session snapshot must show the required session argument "
            "(pass $env:DSH_SESSION_ID) in the "
            "project's recorded workspace. Writes <workspace>/.wakey/session.json "
            "and makes this session the only recipient of project wakes; a replaced "
            "session is notified that it is retired."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "project name"},
                "session": {
                    "type": "string",
                    "description": ("live DSH session id; pass $env:DSH_SESSION_ID "
                                    "from your own shell"),
                },
            },
            "required": ["project", "session"],
            "additionalProperties": False,
        },
    },
]


def _send(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(request_id: Any, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def _feed_text(proc: Any) -> str:
    out = getattr(proc, "stdout", "") or ""
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    return out


def _proc_tuple(proc: Any) -> tuple[int, str, str]:
    out = getattr(proc, "stdout", "") or ""
    err = getattr(proc, "stderr", "") or ""
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")
    return int(getattr(proc, "returncode", 1)), str(out), str(err)


def _remote_known(job: str) -> list[str]:
    """Vouch for a job whose only trace is a row on the remote's queue.

    The laptop keeps no job dir for a watcher-launched container, so a note for
    such a job (``pn_k4_s1``) would be rejected although it is a real job of this
    project.  One read-only ``queue list --json`` settles it.
    """
    feed = _REMOTE_FEED
    if feed is None or not job:
        return []
    try:
            rows = remote_mod.queue_rows(getattr(feed, "remote_name", "") or "")
    except (remote_mod.RemoteError, OSError):
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("name", "job_id", "container"):
            value = str(row.get(key) or "").strip()
            if value and (value == job or value.endswith("_" + job)):
                return [job]
    return []


class RemoteFeed:
    """``wait_for_event`` over ssh against a remote's stream, per-consumer cursor.

    No dsh plugin is involved: the MCP server runs on the laptop, wraps the ssh
    stream, and keeps its own cursor under ``<WAKEY_HOME>/mcp-cursors.json``.
    Only events whose ``target`` equals this consumer are returned; other
    consumers' events advance the cursor and stay undelivered for us.
    """

    def __init__(self, remote_name: str, consumer: str, home: Path | None = None,
                 ssh_exec: Any = None, clock: Any = None, sleep: Any = None,
                 ssh_shell: Any = None):
        self.remote_name = remote_name
        self.consumer = consumer
        self.home = Path(home) if home is not None else state.home()
        self._ssh = ssh_exec
        self._shell = ssh_shell
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep

    def _cursor_path(self) -> Path:
        return self.home / "mcp-cursors.json"

    def load_cursor(self) -> int:
        raw = read_json(self._cursor_path(), {}) or {}
        entry = raw.get(self.remote_name) or {}
        try:
            return int(entry.get(self.consumer) or 0)
        except (TypeError, ValueError):
            return 0

    def save_cursor(self, seq: int) -> None:
        raw = read_json(self._cursor_path(), {}) or {}
        raw.setdefault(self.remote_name, {})[self.consumer] = int(seq)
        self.home.mkdir(parents=True, exist_ok=True)
        write_json(self._cursor_path(), raw)

    def _exec(self, args: list[str], timeout: float) -> Any:
        if self._ssh is not None:
            return self._ssh(args, timeout=timeout)
        return remote_mod.ssh_exec(remote_mod.get(self.remote_name), args, timeout=timeout)

    def record(self) -> dict[str, Any]:
        return remote_mod.get(self.remote_name)

    def shell(self, script: str, timeout: float = 60.0) -> tuple[int, str, str]:
        """Run one shell line on the server (uploads); tuple-shaped for the queue."""
        if self._shell is not None:
            proc = self._shell(script, timeout=timeout)
        else:
            proc = remote_mod.ssh_shell(self.record(), script, timeout=timeout)
        return _proc_tuple(proc)

    def run(self, args: list[str], timeout: float = 600.0) -> tuple[int, str, str]:
        return _proc_tuple(self._exec(args, timeout))

    def wait(self, timeout: float) -> dict[str, Any] | None:
        cursor = self.load_cursor()
        deadline = self._clock() + float(timeout)
        while True:
            proc = self._exec(["stream", "--once", "--after", str(cursor),
                               "--client-host", remote_mod.CLIENT_HOST], 40.0)
            for line in _feed_text(proc).splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "cursor-reset":
                    try:
                        cursor = max(cursor, int(event.get("seq") or 0))
                    except (TypeError, ValueError):
                        pass
                    self.save_cursor(cursor)
                    continue
                seq = event.get("seq")
                if not isinstance(seq, int) or seq <= cursor:
                    continue
                cursor = seq
                self.save_cursor(cursor)
                if (event.get("target") == self.consumer
                        and event.get("type") in WAKE_TYPES | {"monitor"}):
                    return event
            self.save_cursor(cursor)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            self._sleep(min(1.0, remaining))

    def list_jobs(self) -> str:
        return _feed_text(self._exec(["jobs"], 40.0))

    def job_digest(self, job_id: str) -> str:
        return _feed_text(self._exec(["digest", job_id], 40.0))


_REMOTE_FEED: RemoteFeed | None = None


def set_remote_feed(feed: RemoteFeed | None) -> None:
    global _REMOTE_FEED
    _REMOTE_FEED = feed


def _stdin_payload() -> dict[str, Any]:
    """Read the agent-hook event JSON from stdin (empty when a human runs it)."""
    if sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def hook_stop(remote_name: str, consumer: str, wait_s: float,
              fmt: str = "copilot") -> int:
    """Stop-hook body: hold the turn for an event, or exit 0 immediately.

    The Copilot agentStop contract blocks and continues the agent by returning
    ``{"decision": "block", "reason": ...}`` on stdout, so that is the default
    (``--format copilot``).  ``--format exit2`` instead exits 2 with the digest
    on stderr, the format the Claude-style Stop hooks use.  ``stop_hook_active``
    in the payload means the agent is already continuing, so never hold twice in
    a row.
    """
    payload = _stdin_payload()
    if payload.get("stop_hook_active"):
        return 0
    feed = RemoteFeed(remote_name, consumer)
    timeout = max(1.0, min(float(wait_s), 600.0))
    event = feed.wait(timeout)
    if event is None:
        return 0
    digest = digest_mod.render_monitor_event(event)
    if fmt == "exit2":
        sys.stderr.write(digest + "\n")
        sys.stderr.flush()
        return 2
    sys.stdout.write(json.dumps({"decision": "block", "reason": digest}) + "\n")
    sys.stdout.flush()
    return 0


def _local_queue_project(arguments: dict[str, Any]) -> str:
    """One project name: the argument, or the only queue that exists on this host."""
    from wakey import queue as queue_mod

    root = state.home() / queue_mod.QUEUE_DIR
    names = sorted(path.name for path in root.iterdir() if path.is_dir()) \
        if root.is_dir() else []
    wanted = str(arguments.get("project") or "").strip()
    if wanted:
        if wanted not in names:
            raise queue_mod.QueueError(
                f"no queue for project {wanted!r} (have: {', '.join(names) or 'none'})")
        return wanted
    if len(names) == 1:
        return names[0]
    raise queue_mod.QueueError(f"pass project (queues here: {', '.join(names) or 'none'})")


def _tool_submit(feed: RemoteFeed | None, arguments: dict[str, Any]) -> str:
    from wakey import preflight as preflight_mod, project, queue as queue_mod

    if feed is None:
        return ("error: wakey_submit needs the server: run "
                "`wakey mcp --remote HOST --consumer NAME`")
    cmd_file = str(arguments.get("cmd_file") or "").strip()
    if not cmd_file:
        return "error: cmd_file is required (a JSON list or one argv per line)"
    path = Path(str(arguments.get("project_file") or "") or (project.find() or ""))
    if not path.is_file():
        return f"error: no wakey.project.json at {path} (pass project_file)"
    try:
        config = project.load(path)
        if not project.submit_allowed(config):
            return (f"error: project {config.get('project')!r} has no submit rights "
                    "(permissions.submit is false); the operator must widen it")
        command = remote_mod.read_cmd_file(cmd_file)
        gpus = arguments.get("gpus")
        if gpus is not None and not isinstance(gpus, list):
            return "error: gpus must be a list of integers"
        spec = {
            "job_id": queue_mod.new_job_id(config["project"]),
            "name": str(arguments.get("name") or Path(cmd_file).stem),
            "family": str(arguments.get("family") or ""),
            "command": command,
            "gpus": [int(card) for card in (gpus or [])],
            "env": arguments.get("env") or {},
            "chain": str(arguments.get("chain") or ""),
            "deps": [str(item) for item in (arguments.get("after") or [])],
            "mode": str(arguments.get("mode") or ""),
            "submitted_by": f"{remote_mod.CLIENT_HOST}:mcp:{feed.consumer}",
            "submitted_at": queue_mod.iso(),
        }
        if arguments.get("dry_run", True):
            result = preflight_mod.run(feed.shell, config, command, spec["name"],
                                       gpus=spec["gpus"],
                                       wakey_dir=str(feed.record().get("dir") or ""),
                                       family=spec["family"], env=spec["env"])
            kind = "passed" if result["ok"] else "FAILED"
            failures = [f"{check['name']}: {check['detail']}"
                        for check in result["checks"] if not check["ok"]]
            argv = " ".join(result["argv"])
            return (f"dry run: preflight {kind}  family {result['family']}  "
                    f"timeout {result['timeout_min']} min\n"
                    + ("".join(f"  FAIL {item}\n" for item in failures))
                    + (f"docker {argv}\n" if argv else "")
                    + "nothing queued (pass dry_run=false to submit)")
        row = queue_mod.submit(feed.shell, feed.run, config, spec)
    except (queue_mod.QueueError, project.ProjectError, OSError,
            remote_mod.RemoteError) as err:
        return f"error: {err}"
    return (f"job: {row['job_id']}\nstatus: {row['status']}\nfamily: {row['family']}\n"
            f"container: {row['container']}\nreason: {row['reason']}\n"
            "note: no dispatcher yet — the row waits, nothing is launched")


def _tool_status(feed: RemoteFeed | None, arguments: dict[str, Any]) -> str:
    from wakey import queue as queue_mod

    job_id = str(arguments.get("job_id") or "").strip()
    chain = str(arguments.get("chain") or "").strip()
    if feed is not None:
        forwarded = ["status", "--json"]
        if chain:
            forwarded += ["--chain", chain]
        project = str(arguments.get("project") or "").strip()
        if project:
            forwarded += ["--project", project]
        if job_id:
            forwarded.append(job_id)
        rc, out, err = feed.run(forwarded)
        return out if int(rc) == 0 else (err or out or f"status failed (exit {rc})")
    try:
        project_name = _local_queue_project(arguments)
        if chain:
            return json.dumps(queue_mod.chain_status(project_name, chain), indent=2,
                              sort_keys=True)
        if job_id:
            return json.dumps(queue_mod.find_job(project_name, job_id), indent=2,
                              sort_keys=True)
        return json.dumps(queue_mod.summary(project_name), indent=2, sort_keys=True)
    except queue_mod.QueueError as err:
        return f"error: {err}"


def _tool_cancel(feed: RemoteFeed | None, arguments: dict[str, Any]) -> str:
    from wakey import queue as queue_mod

    job_id = str(arguments.get("job_id") or "").strip()
    if not job_id:
        return "error: job_id is required"
    reason = str(arguments.get("reason") or "")
    if feed is not None:
        forwarded = ["cancel", job_id, "--json"]
        project = str(arguments.get("project") or "").strip()
        if project:
            forwarded += ["--project", project]
        if reason:
            forwarded += ["--reason", reason]
        rc, out, err = feed.run(forwarded)
        return out if int(rc) == 0 else (err or out or f"cancel failed (exit {rc})")
    try:
        row = queue_mod.cancel_job(_local_queue_project(arguments), job_id, reason=reason)
    except queue_mod.QueueError as err:
        return f"error: {err}"
    return json.dumps({"job_id": row["job_id"], "status": row["status"],
                       "reason": row["reason"]}, indent=2, sort_keys=True)


def _tool_note(arguments: dict[str, Any]) -> str:
    """Write one journal entry from the woken turn."""
    from wakey import journal

    job = str(arguments.get("job") or "").strip()
    text = str(arguments.get("text") or "").strip()
    if not job:
        return "error: job is required (the job id from the wake line)"
    if not text:
        return "error: text is required: result, decision, next step"
    raw_seq = arguments.get("seq")
    try:
        seq = int(raw_seq) if raw_seq is not None else None
    except (TypeError, ValueError):
        return "error: seq must be an integer"
    session = os.environ.get(state.ENV_SESSION, "")
    try:
        row = journal.note(job, text, session=session, seq=seq)
    except journal.JournalError as err:
        known = _remote_known(job)
        if not known:
            return f"error: {err}"
        try:
            row = journal.note(job, text, session=session, seq=seq, extra_known=known)
        except journal.JournalError as again:
            return f"error: {again}"
    pending = journal.pending_jobs(session)
    extra = ""
    if session and job not in pending:
        extra = "\nnote: this job was not in the last wake batch for this session"
    return (f"journal: {row['path']}\njob: {job} seq={row['seq']} kind={row['kind']}"
            f"{' (replaced the auto entry)' if row['replaced'] else ''}{extra}")


def _tool_register(arguments: dict[str, Any]) -> str:
    from wakey import pinning

    project = str(arguments.get("project") or "").strip()
    if not project:
        return "error: missing required 'project' parameter for wakey_register"
    session = str(arguments.get("session") or "").strip()
    if not session:
        return ("error: missing required 'session' MCP parameter for wakey_register; "
                "pass $env:DSH_SESSION_ID as the session argument")
    try:
        info = pinning.register(project, session)
    except pinning.RegistrationError as err:
        return f"error: registration refused for {project}: {err}"
    text = (f"registered: project={info['project']} session={info['session']}\n"
            f"workspace: {info['workspace']}\nfile: {info['file']}")
    if info["replaced"] and info["replaced"] != info["session"]:
        text += (f"\nreplaced: {info['replaced']} (notice seq {info['notice_seq']})")
    return text


def call_tool(name: str, arguments: dict[str, Any]) -> str:
    feed = _REMOTE_FEED
    if name == "wakey_note":
        # The journal is local by design: it records the laptop turn, not server state.
        return _tool_note(arguments)
    if name == "wakey_register":
        # Registration is a laptop-local operation, available with or without remote.
        return _tool_register(arguments)
    if feed is not None:
        if name == "wakey_submit":
            return _tool_submit(feed, arguments)
        if name == "wakey_status":
            return _tool_status(feed, arguments)
        if name == "wakey_cancel":
            return _tool_cancel(feed, arguments)
        if name == "wait_for_event":
            raw = arguments.get("timeout_s")
            try:
                timeout = float(raw) if raw is not None else state.max_wait_default()
            except (TypeError, ValueError):
                return "error: timeout_s must be a number of seconds"
            found = feed.wait(timeout)
            if found is None:
                return (f"no monitor event yet for consumer '{feed.consumer}' on "
                        f"{feed.remote_name}; call wait_for_event again "
                        f"(blocked up to {timeout:.0f}s)")
            return digest_mod.render_monitor_event(found)
        if name == "list_jobs":
            return feed.list_jobs()
        if name == "job_digest":
            job_id = str(arguments.get("job_id") or "").strip()
            if not job_id:
                return "error: job_id is required"
            return feed.job_digest(job_id)
    if name == "wakey_submit":
        return _tool_submit(None, arguments)
    if name == "wakey_status":
        return _tool_status(None, arguments)
    if name == "wakey_cancel":
        return _tool_cancel(None, arguments)
    if name == "wait_for_event":
        raw = arguments.get("timeout_s")
        try:
            timeout = float(raw) if raw is not None else state.max_wait_default()
        except (TypeError, ValueError):
            return "error: timeout_s must be a number of seconds"
        consumer = str(arguments.get("consumer") or "mcp").strip() or "mcp"
        raw_ids = arguments.get("job_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            return "error: job_ids must be a list of job id strings"
        job_ids = [str(item).strip() for item in (raw_ids or []) if str(item).strip()]
        jobs = None
        if job_ids:
            unknown = [job_id for job_id in job_ids if not state.job_dir(job_id).is_dir()]
            if unknown:
                return f"error: unknown job id(s): {', '.join(unknown)}"
            jobs = [state.job_dir(job_id) for job_id in job_ids]
        found = events.wait_for_event(consumer=consumer, timeout=timeout, jobs=jobs,
                                      types=WAKE_TYPES)
        if found is None:
            running = len(events.running_jobs())
            return (f"no event yet, {running} job(s) running, call wait_for_event again "
                    f"(blocked up to {timeout:.0f}s)")
        directory, _event = found
        return digest_mod.render_digest(digest_mod.build_digest(directory))
    if name == "list_jobs":
        return digest_mod.render_jobs()
    if name == "job_digest":
        job_id = str(arguments.get("job_id") or "").strip()
        if not job_id:
            return "error: job_id is required"
        directory = state.job_dir(job_id)
        if not directory.is_dir():
            return f"error: unknown job {job_id} (no such directory under {state.jobs_dir()})"
        return digest_mod.render_digest(digest_mod.build_digest(directory))
    raise ValueError(f"unknown tool: {name}")


def handle(message: dict[str, Any]) -> None:
    method = message.get("method")
    request_id = message.get("id")
    if not isinstance(method, str):
        return
    if request_id is None:
        return  # notification (notifications/initialized, cancelled, ...)
    if method == "initialize":
        params = message.get("params") or {}
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else PROTOCOL_VERSION
        _result(request_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "wakey", "version": __version__},
        })
        return
    if method == "ping":
        _result(request_id, {})
        return
    if method == "tools/list":
        _result(request_id, {"tools": TOOLS})
        return
    if method == "tools/call":
        params = message.get("params") or {}
        tool = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            text = call_tool(tool, arguments if isinstance(arguments, dict) else {})
        except Exception as exc:  # noqa: BLE001 - surface any failure to the model
            _result(request_id, {
                "content": [{"type": "text", "text": f"wakey error: {exc}"}],
                "isError": True,
            })
            return
        _result(request_id, {"content": [{"type": "text", "text": text}], "isError": False})
        return
    if method in ("resources/list", "resource_templates/list"):
        _result(request_id, {"resources": []})
        return
    if method == "prompts/list":
        _result(request_id, {"prompts": []})
        return
    _error(request_id, -32601, f"method not found: {method}")


REAP_INTERVAL = 60.0


def reap_loop(stop: threading.Event, interval: float = REAP_INTERVAL) -> None:
    """Reap stale jobs until ``stop`` is set; a failure never kills the loop."""
    while not stop.is_set():
        try:
            reap.reap_all()
        except Exception as exc:  # noqa: BLE001 - the server must keep serving
            print(f"wakey: periodic reap failed: {exc}", file=sys.stderr, flush=True)
        stop.wait(interval)


def serve(remote: str | None = None, consumer: str | None = None) -> int:
    if remote:
        set_remote_feed(RemoteFeed(remote, (consumer or "mcp").strip() or "mcp"))
    # The Host starts this server eagerly when it boots (mcp-manager mounts
    # configured servers at startup), which makes it the reliable place to reap
    # jobs whose supervisor died while the app was closed. Reap once now, then
    # keep reaping: a crash mid-session must not wait for the next Host start.
    try:
        reap.reap_all()
    except Exception as exc:  # noqa: BLE001 - reaping must never block the server
        print(f"wakey: reap on start failed: {exc}", file=sys.stderr, flush=True)
    stop = threading.Event()
    reaper = threading.Thread(target=reap_loop, args=(stop,), name="wakey-reaper", daemon=True)
    reaper.start()
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                try:
                    handle(message)
                except Exception as exc:  # noqa: BLE001 - never die on one bad request
                    request_id = message.get("id")
                    if request_id is not None:
                        _error(request_id, -32603, f"internal error: {exc}")
    finally:
        stop.set()
    return 0
