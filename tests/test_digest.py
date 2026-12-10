"""Digest: tail length, env whitelist, redaction, rendering."""
import json
import time

from wakey import state
from wakey.digest import build_digest, render_digest


def _seed(directory, log_lines, argv=None, env=None, status="failed", exit_code=1):
    state.save_spec(directory, {
        "argv": argv or ["python", "train.py"],
        "name": "train",
        "cwd": "/data",
        "env": env or {},
    })
    state.save_meta(directory, {
        "id": directory.name,
        "name": "train",
        "status": status,
        "exit_code": exit_code,
        "started_at": time.time() - 12.5,
        "ended_at": time.time(),
        "label": "oom",
        "error_line": "torch.cuda.OutOfMemoryError: CUDA out of memory.",
        "hint": "reduce batch size",
    })
    state.log_path(directory).write_text("\n".join(log_lines) + "\n", encoding="utf-8")


def test_tail_is_last_20_lines(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, [f"line {i}" for i in range(50)])
    digest = build_digest(directory, with_gpu=False)
    assert len(digest["tail"]) == 20
    assert digest["tail"][-1] == "line 49"
    assert digest["tail"][0] == "line 30"


def test_env_whitelist_drops_everything_else(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["x"], env={
        "HF_HOME": "/hf",
        "HF_TOKEN": "hf_" + "b" * 30,
        "PATH": "/usr/bin",
        "CUDA_VISIBLE_DEVICES": "0,1",
        "TRANSFORMERS_CACHE": "/hf/transformers",
    })
    digest = build_digest(directory, with_gpu=False)
    assert set(digest["env"]) == {"HF_HOME", "HF_TOKEN", "CUDA_VISIBLE_DEVICES", "TRANSFORMERS_CACHE"}
    assert "b" * 30 not in json.dumps(digest)
    text = render_digest(digest)
    assert "HF_HOME=/hf" in text


def test_render_contains_the_useful_fields(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["ValueError: boom"])
    text = render_digest(build_digest(directory, with_gpu=False))
    assert text.startswith("wakey job " + directory.name)
    assert "status: failed" in text
    assert "label: oom" in text
    assert "error: torch.cuda.OutOfMemoryError" in text
    assert "hint: reduce batch size" in text
    assert "tail (last 1 lines):" in text


def test_command_is_redacted(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["x"], argv=["python", "train.py", "--token=abcd1234"])
    digest = build_digest(directory, with_gpu=False)
    assert "abcd1234" not in json.dumps(digest)


def test_running_job_has_duration(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["x"], status="running")
    state.save_meta(directory, {"status": "running", "started_at": time.time() - 3, "label": ""})
    digest = build_digest(directory, with_gpu=False)
    assert digest["status"] == "running"
    assert digest["duration_s"] >= 2.5


def test_gpu_line_only_for_gpu_signals(wakey_home, monkeypatch) -> None:
    monkeypatch.setattr("wakey.digest.gpu_snapshot", lambda: ["gpu0 fake 1/2 MiB util=3%"])
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    directory = state.make_job_dir()
    _seed(directory, ["x"])  # label oom
    assert build_digest(directory)["gpu"] == ["gpu0 fake 1/2 MiB util=3%"]
    meta = state.load_meta(directory)
    meta["label"] = "unknown_failure"
    state.save_meta(directory, meta)
    assert build_digest(directory)["gpu"] == []
    spec = state.load_spec(directory)
    spec["env"] = {"CUDA_VISIBLE_DEVICES": "0"}
    state.save_spec(directory, spec)
    assert build_digest(directory)["gpu"] == ["gpu0 fake 1/2 MiB util=3%"]
