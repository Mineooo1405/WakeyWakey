"""Minimal MCP stdio server (JSON-RPC 2.0, no SDK) exposing wakey tools."""
from __future__ import annotations

import json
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


class RemoteFeed:
    """``wait_for_event`` over ssh against a remote's stream, per-consumer cursor.

    No dsh plugin is involved: the MCP server runs on the laptop, wraps the ssh
    stream, and keeps its own cursor under ``<WAKEY_HOME>/mcp-cursors.json``.
    Only events whose ``target`` equals this consumer are returned; other
    consumers' events advance the cursor and stay undelivered for us.
    """

    def __init__(self, remote_name: str, consumer: str, home: Path | None = None,
                 ssh_exec: Any = None, clock: Any = None, sleep: Any = None):
        self.remote_name = remote_name
        self.consumer = consumer
        self.home = Path(home) if home is not None else state.home()
        self._ssh = ssh_exec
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


def _text(proc: Any) -> str:
    return _feed_text(proc)


def call_tool(name: str, arguments: dict[str, Any]) -> str:
    feed = _REMOTE_FEED
    if feed is not None:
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
