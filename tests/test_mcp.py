"""MCP round-trip over stdio: initialize, tools/list, wait_for_event, job_digest."""
import json
import subprocess
import sys
from pathlib import Path

from helpers import wait_status
from wakey import supervisor


def _start() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "wakey", "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )


def _send(proc: subprocess.Popen, payload: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()


def _recv(proc: subprocess.Popen) -> dict:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line, "server closed stdout"
    return json.loads(line)


def _initialize(proc: subprocess.Popen) -> None:
    _send(proc, {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    })
    result = _recv(proc)["result"]
    assert result["serverInfo"]["name"] == "wakey"
    _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})


def _call(proc: subprocess.Popen, request_id: int, name: str, arguments: dict) -> dict:
    _send(proc, {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    return _recv(proc)


def test_tools_list(wakey_home) -> None:
    proc = _start()
    try:
        _initialize(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {tool["name"] for tool in _recv(proc)["result"]["tools"]}
        assert tools == {"wait_for_event", "list_jobs", "job_digest", "wakey_note", "wakey_register",
                         "wakey_submit", "wakey_status", "wakey_cancel"}
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_wait_for_event_returns_digest_once(wakey_home) -> None:
    info = supervisor.start_job([sys.executable, "-c", "print('hello from job')"])
    wait_status(Path(info["dir"]), ("success",))

    proc = _start()
    try:
        _initialize(proc)
        first = _call(proc, 2, "wait_for_event", {"timeout_s": 10})
        text = first["result"]["content"][0]["text"]
        assert info["job_id"] in text
        assert "status: success" in text
        assert "hello from job" in text

        second = _call(proc, 3, "wait_for_event", {"timeout_s": 0.3})
        text2 = second["result"]["content"][0]["text"]
        assert text2.startswith("no event yet")
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_job_digest_and_list_jobs(wakey_home) -> None:
    info = supervisor.start_job([sys.executable, "-c", "raise SystemExit(3)"])
    wait_status(Path(info["dir"]), ("failed",))

    proc = _start()
    try:
        _initialize(proc)
        digest_reply = _call(proc, 2, "job_digest", {"job_id": info["job_id"]})
        text = digest_reply["result"]["content"][0]["text"]
        assert "exit: 3" in text
        assert "label: unknown_failure" in text

        jobs_reply = _call(proc, 3, "list_jobs", {})
        listed = jobs_reply["result"]["content"][0]["text"]
        assert info["job_id"] in listed
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_consumer_and_job_ids_do_not_steal_events(wakey_home) -> None:
    first = supervisor.start_job([sys.executable, "-c", "print('job one')"])
    wait_status(Path(first["dir"]), ("success",))
    second = supervisor.start_job([sys.executable, "-c", "print('job two'); raise SystemExit(7)"])
    wait_status(Path(second["dir"]), ("failed",))

    proc = _start()
    try:
        _initialize(proc)
        scoped = _call(proc, 2, "wait_for_event",
                       {"timeout_s": 5, "consumer": "alice", "job_ids": [second["job_id"]]})
        text = scoped["result"]["content"][0]["text"]
        assert second["job_id"] in text
        assert first["job_id"] not in text

        unknown = _call(proc, 3, "wait_for_event",
                        {"timeout_s": 0.2, "consumer": "alice", "job_ids": ["j-nope"]})
        assert "unknown job id" in unknown["result"]["content"][0]["text"]

        # the other job's event is still undelivered for alice, so it arrives now
        rest = _call(proc, 4, "wait_for_event", {"timeout_s": 5, "consumer": "alice"})
        assert first["job_id"] in rest["result"]["content"][0]["text"]

        # a second caller keeps its own cursor and still sees events
        bob = _call(proc, 5, "wait_for_event", {"timeout_s": 5, "consumer": "bob"})
        bob_text = bob["result"]["content"][0]["text"]
        assert bob["result"]["isError"] is not True
        assert bob_text.startswith("wakey job ")
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_unknown_tool_is_an_error_not_a_crash(wakey_home) -> None:
    proc = _start()
    try:
        _initialize(proc)
        reply = _call(proc, 2, "nope", {})
        assert reply["result"]["isError"] is True
        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert _recv(proc)["result"] == {}
    finally:
        proc.kill()
        proc.wait(timeout=10)
