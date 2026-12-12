"""End-to-end: real short processes through the detached supervisor."""
import json
import subprocess
import sys
import time
from pathlib import Path

from helpers import wait_event_type, wait_status
from wakey import digest, events, state, supervisor

PY = sys.executable


def _job(script: str, **kwargs) -> Path:
    info = supervisor.start_job([PY, "-c", script], **kwargs)
    return Path(info["dir"])


def test_failure_is_classified(wakey_home) -> None:
    directory = _job("print('loading dataset')\nraise FileNotFoundError('dataset_info.json')")
    meta = wait_status(directory, ("failed",))
    assert meta["label"] == "missing_file"
    assert meta["exit_code"] == 1
    dig = digest.build_digest(directory, with_gpu=False)
    assert "dataset_info.json" in dig["error_line"]
    assert any("dataset_info.json" in line for line in dig["tail"])
    assert dig["duration_s"] > 0


def test_success(wakey_home) -> None:
    directory = _job("print('done')")
    meta = wait_status(directory, ("success",))
    assert meta["label"] == "success"
    assert meta["exit_code"] == 0


def test_timeout_kills_and_events(wakey_home) -> None:
    started = time.time()
    directory = _job("import time\nprint('start', flush=True)\ntime.sleep(60)", timeout_s=1.5)
    meta = wait_status(directory, ("timeout",), timeout=40)
    assert meta["label"] == "timeout"
    assert time.time() - started < 25
    types = [event["type"] for event in events.read_all(directory)]
    assert "timeout" in types and "finished" in types
    pid = meta.get("pid")
    assert pid
    from wakey.util import pid_state

    assert pid_state(pid)[0] is False


def test_stall_is_detected_then_job_finishes(wakey_home) -> None:
    directory = _job("import time\nprint('start', flush=True)\ntime.sleep(3)", stall_min=0.02)
    stall = wait_event_type(directory, "stall", timeout=25)
    assert stall["label"] == "stall"
    assert stall["idle_s"] >= 1.0
    meta = wait_status(directory, ("success",), timeout=30)
    types = [event["type"] for event in events.read_all(directory)]
    assert types.index("stall") < types.index("finished")
    assert meta["exit_code"] == 0


def test_progress_rearms_the_stall_timer(wakey_home) -> None:
    script = (
        "import time\n"
        "for i in range(8):\n"
        "    print('tick', i, flush=True)\n"
        "    time.sleep(0.4)\n"
    )
    directory = _job(script, stall_min=0.05)  # 3 s of silence would trigger, ticks prevent it
    wait_status(directory, ("success",), timeout=30)
    types = [event["type"] for event in events.read_all(directory)]
    assert "stall" not in types


def test_watch_existing_pid(wakey_home, tmp_path) -> None:
    log = tmp_path / "external.log"
    handle = open(log, "wb")
    proc = subprocess.Popen(
        [PY, "-c", "import time\nprint('ext start', flush=True)\ntime.sleep(1.0)\nprint('ext done', flush=True)"],
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    handle.close()
    directory = supervisor.start_watch(proc.pid, str(log), stall_min=10)
    supervisor.supervise(directory)
    proc.wait(timeout=10)
    meta = state.load_meta(directory)
    assert meta["status"] == "success"
    assert meta["exit_code"] == 0
    assert meta["pid"] == proc.pid
    dig = digest.build_digest(directory, with_gpu=False)
    assert "ext done" in dig["tail"][-1]


def test_watch_dead_pid_still_reports(wakey_home, tmp_path) -> None:
    log = tmp_path / "empty.log"
    log.write_text("stale log\n", encoding="utf-8")
    directory = supervisor.start_watch(999_999, str(log), stall_min=10)
    supervisor.supervise(directory)
    meta = state.load_meta(directory)
    assert meta["status"] == "failed"


def test_expected_artefacts_are_checked_end_to_end(wakey_home, tmp_path) -> None:
    out = tmp_path / "out"
    script = (
        "from pathlib import Path\n"
        f"out = Path({str(out)!r})\n"
        "out.mkdir()\n"
        "(out / 'result.json').write_text('{}')\n"
        "print('done')\n"
    )
    directory = _job(script, cwd=str(tmp_path), expect=["out/result.json"])
    wait_status(directory, ("success",))
    dig = digest.build_digest(directory, with_gpu=False)
    assert dig["artefacts"]["present"] == 1
    assert "artefacts: 1/1 present" in digest.render_digest(dig)


def test_a_missing_expected_artefact_is_reported_end_to_end(wakey_home, tmp_path) -> None:
    directory = _job("print('done')", cwd=str(tmp_path), expect=["out/result.json"])
    wait_status(directory, ("success",))
    dig = digest.build_digest(directory, with_gpu=False)
    assert dig["artefacts"]["missing"] == ["out/result.json"]
    assert "MISSING out/result.json" in digest.render_digest(dig)



def test_secrets_never_reach_the_digest(wakey_home) -> None:
    script = (
        "print('HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz123456')\n"
        "print('connecting postgres://user:pw123@db/x')\n"
        "raise RuntimeError('boom')\n"
    )
    directory = _job(script)
    wait_status(directory, ("failed",))
    blob = json.dumps(digest.build_digest(directory, with_gpu=False))
    assert "abcdefghijklmnop" not in blob
    assert "pw123" not in blob
