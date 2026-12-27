"""Digest: tail length, env whitelist, redaction, rendering."""
import json
import time

from wakey import state
from wakey.digest import (build_digest, classify_failure, clip_lines, render_digest,
                          render_monitor_event)


def _seed(directory, log_lines, argv=None, env=None, status="failed", exit_code=1,
          cwd="/data", expect=None):
    state.save_spec(directory, {
        "argv": argv or ["python", "train.py"],
        "name": "train",
        "cwd": cwd,
        "expect": expect or [],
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

def _monitor_event(**overrides):
    event = {"rule": "queue_empty", "label": "queue_empty", "monitor_id": "m1",
             "project": "dense", "target": "workspace:D:\\workspace\\CD-QueryPredict",
             "name_regex": "^da_", "containers": [], "gpus": {}, "util": {},
             "idle_min": 11.0, "drained": True, "evidence": {"empty_min": 10.0}}
    event.update(overrides)
    return event


def test_monitor_digest_queue_empty_headline_first() -> None:
    text = render_monitor_event(_monitor_event())
    first = text.splitlines()[0]
    assert first == ("[wakey] queue_empty: no da_* container for 11 min (watcher drained)"), text
    assert "monitor: m1" in text.splitlines()[1]
    assert "target: workspace:D:\\workspace\\CD-QueryPredict" in text.splitlines()[1]


def test_monitor_digest_early_error_shows_matched_line() -> None:
    event = _monitor_event(
        rule="early_error", label="early_error", containers=["da_colbert_smoke"],
        evidence={"container": "da_colbert_smoke", "pattern": "Traceback",
                  "matches": ["Traceback (most recent call last):"]},
        log_tail=["Traceback (most recent call last):"])
    first = render_monitor_event(event).splitlines()[0]
    assert first == "[wakey] early_error in da_colbert_smoke: Traceback (most recent call last):"


def test_monitor_digest_container_exited_shows_exit_and_last_error() -> None:
    event = _monitor_event(
        rule="container_exited", label="container_exited", containers=["da_x"],
        evidence={"container": "da_x", "exit_code": 1, "status": "exited"},
        log_tail=["step 1", "RuntimeError: boom"])
    first = render_monitor_event(event).splitlines()[0]
    assert first == "[wakey] container_exited da_x exit=1: RuntimeError: boom"


def test_monitor_digest_container_exited_clean_has_no_error_line() -> None:
    event = _monitor_event(
        rule="container_exited", label="container_exited", containers=["da_z"],
        evidence={"container": "da_z", "exit_code": 0, "status": "exited",
                  "early_error_matches": 2},
        log_tail=["step 1", "warnings.warn("])
    first = render_monitor_event(event).splitlines()[0]
    assert first == ("[wakey] container_exited da_z exit=0 (completed)"
                     "; early_error matched 2 times")


def test_container_exited_key_lines_find_first_error_context_and_final() -> None:
    """Case from dogfood night 1: a 768-vs-1024 mismatch whose cause (the config
    line) printed before the traceback, far above the 20-line tail."""
    scan = ["step %d loss 2.1" % index for index in range(20)]
    scan += ["config: dim=768 hidden=1024",
             "Traceback (most recent call last):",
             '  File "train.py", line 88, in run',
             "AssertionError: size mismatch: expected 1024, got 768",
             "  during handling of the above exception, another occurred",
             "RuntimeError: shape [768] vs [1024]"]
    scan += ["heartbeat step %d" % index for index in range(40)]
    event = _monitor_event(rule="container_exited", label="container_exited",
                           containers=["da_dim"],
                           evidence={"container": "da_dim", "exit_code": 1,
                                     "status": "exited"},
                           log_scan=scan, log_tail=scan[-20:])
    text = render_monitor_event(event)
    assert text.splitlines()[0] == (
        "[wakey] container_exited da_dim exit=1: RuntimeError: shape [768] vs [1024]")
    assert "key lines (last 66 lines):" in text
    assert "first error 42 lines from the end:" in text
    assert "    config: dim=768 hidden=1024" in text
    assert "    >> AssertionError: size mismatch: expected 1024, got 768" in text
    assert "  final exception: RuntimeError: shape [768] vs [1024]" in text


def test_container_exited_device_side_assert_far_above_the_tail() -> None:
    """Case from dogfood night 1: the CUDA assert was hundreds of lines up."""
    scan = ["step %d t=%ds" % (index, index) for index in range(300)]
    scan += ["CUDA error: device-side assert triggered", "Traceback (most recent call last):"]
    scan += ["step %d t=%ds" % (index, index) for index in range(197)]
    scan += ["RuntimeError: CUDA error: device-side assert triggered"]
    event = _monitor_event(rule="container_exited", label="container_exited",
                           containers=["da_cuda"],
                           evidence={"container": "da_cuda", "exit_code": 1,
                                     "status": "exited"},
                           log_scan=scan, log_tail=scan[-20:])
    text = render_monitor_event(event)
    assert text.splitlines()[0].endswith(
        "RuntimeError: CUDA error: device-side assert triggered")
    assert "key lines (last 500 lines):" in text
    assert ">> CUDA error: device-side assert triggered" in text
    assert "first error 199 lines from the end:" in text


def test_container_exited_clean_exit_adds_no_key_lines() -> None:
    event = _monitor_event(rule="container_exited", label="container_exited",
                           containers=["da_ok"],
                           evidence={"container": "da_ok", "exit_code": 0,
                                     "status": "exited"},
                           log_scan=["warnings.warn(", "done"])
    text = render_monitor_event(event)
    assert "key lines" not in text


def test_monitor_digest_names_the_source_and_job() -> None:
    event = _monitor_event(rule="container_exited", label="container_exited",
                           containers=["da_grid_1e4_005"],
                           evidence={"container": "da_grid_1e4_005",
                                     "exit_code": 137, "status": "failed"},
                           job_name="grid_1e4_005",
                           log="/data/michael/runlogs/jobs/grid_1e4_005.log",
                           source="status_file /data/michael/runlogs/queue_status.tsv"
                                  " + job log /data/michael/runlogs/jobs/grid_1e4_005.log",
                           log_scan=["RuntimeError: boom"], log_tail=["RuntimeError: boom"])
    text = render_monitor_event(event)
    assert "job: grid_1e4_005" in text
    assert "log: /data/michael/runlogs/jobs/grid_1e4_005.log" in text
    assert "source: status_file /data/michael/runlogs/queue_status.tsv" in text


def test_classify_failure_labels_the_key_lines() -> None:
    cases = {
        "import_error": ["ModuleNotFoundError: No module named 'colbert'"],
        "missing_file": ["FileNotFoundError: /data/corpus.tsv"],
        "hf_offline_cache_miss": ["LocalEntryNotFoundError: offline mode is enabled"],
        "oom": ["torch.cuda.OutOfMemoryError: CUDA out of memory"],
        "killed": ["Killed"],
        "cuda_error": ["CUDA error: device-side assert triggered"],
        "shape_mismatch": ["AssertionError: size mismatch: expected 1024, got 768"],
        "nan_loss": ["step 400 loss nan, aborting"],
        "exception": ["ValueError: bad split"],
        "unknown_failure": ["step 999 done, exiting"],
    }
    for label, lines in cases.items():
        assert classify_failure(lines) == label, (label, lines)
    assert classify_failure([]) == "unknown_failure"
    # the label a digest prints is the label a playbook is keyed by
    assert classify_failure(["RuntimeError: shape [768] vs [1024]"]) == "shape_mismatch"


def test_container_exited_headline_carries_the_classifier_label() -> None:
    scan = ["config: dim=768 hidden=1024", "Traceback (most recent call last):",
            "RuntimeError: shape [768] vs [1024]"]
    event = _monitor_event(rule="container_exited", label="shape_mismatch",
                           job_name="grid_1e4_005",
                           log="/data/michael/runlogs/jobs/grid_1e4_005.log",
                           containers=["da_grid_1e4_005"],
                           evidence={"container": "da_grid_1e4_005", "exit_code": 1,
                                     "status": "exited"},
                           log_scan=scan, log_tail=scan)
    lines = render_monitor_event(event).splitlines()
    assert lines[0] == ("[wakey] container_exited da_grid_1e4_005 exit=1 [shape_mismatch]: "
                        "RuntimeError: shape [768] vs [1024]")
    assert "rule: container_exited  failure: shape_mismatch" in lines[1]
    assert "job: grid_1e4_005" in render_monitor_event(event)


def test_failure_label_without_an_exit_code_is_unknown_not_a_failure() -> None:
    """es750c_s0/s2 (2026-12-14): nothing said these failed, so say unknown."""
    from wakey import digest as digest_mod

    assert digest_mod.failure_label(None, []) == "unknown"
    assert digest_mod.failure_label(None, ["step 999 done, exiting"]) == "unknown"
    assert digest_mod.failure_label(None, ["Traceback (most recent call last):"]) == "exception"
    assert digest_mod.failure_label(1, []) == "unknown_failure"
    assert digest_mod.failure_label(0, ["Traceback (most recent call last):"]) == "completed"
    # SIGKILL is identifiable from the exit code; Docker's OOMKilled flag is
    # the only source allowed to promote it to oom_killed.
    assert digest_mod.failure_label(137, []) == "killed"
    assert digest_mod.failure_label(137, ["Killed"]) == "killed"
    assert digest_mod.failure_label(137, ["Traceback (most recent call last):"]) == "exception"
    assert digest_mod.failure_label(137, [], oom_killed=True) == "oom_killed"
    assert digest_mod.failure_label(137, ["Traceback (most recent call last):"],
                                    oom_killed=True) == "oom_killed"
    assert digest_mod.failure_label(0, [], oom_killed=True) == "completed"


def test_clip_lines_keeps_the_newest_lines_within_the_byte_cap() -> None:
    lines = ["line %04d " % index + "x" * 400 for index in range(600)]
    clipped = clip_lines(lines, max_bytes=8192)
    assert 0 < len(clipped) <= 20
    assert clipped[-1] == lines[-1]


def test_no_expectation_means_no_artefact_block(wakey_home) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["done"], status="success", exit_code=0)
    digest = build_digest(directory, with_gpu=False)
    assert digest["artefacts"] is None
    assert "artefacts" not in render_digest(digest)


def test_a_complete_success_reports_the_artefacts_and_drops_the_hint(wakey_home,
                                                                    tmp_path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.json").write_text("{}", encoding="utf-8")
    directory = state.make_job_dir()
    _seed(directory, ["done"], status="success", exit_code=0, cwd=str(tmp_path),
          expect=["out/*.json"])
    digest = build_digest(directory, with_gpu=False)
    assert digest["artefacts"]["present"] == 1
    assert digest["artefacts"]["missing"] == []
    text = render_digest(digest)
    assert "artefacts: 1/1 present" in text
    assert "out/*.json: 1 file (out" in text
    assert " 2 B)" in text
    assert "MISSING" not in text
    assert "hint:" not in text


def test_a_success_with_a_missing_artefact_says_so(wakey_home, tmp_path) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["done"], status="success", exit_code=0, cwd=str(tmp_path),
          expect=["out/*.json", "ckpt/*.ckpt"])
    digest = build_digest(directory, with_gpu=False)
    assert digest["artefacts"]["missing"] == ["out/*.json", "ckpt/*.ckpt"]
    text = render_digest(digest)
    assert "artefacts: 0/2 present" in text
    assert "MISSING out/*.json, ckpt/*.ckpt" in text
    assert "  ckpt/*.ckpt: MISSING (0 matches)" in text
    assert "note: exit 0 but none of the expected output exists" in text
    assert "hint:" not in text
    # the evidence is the third line of a success wake, before the command
    assert text.splitlines()[2].startswith("artefacts:")


def test_a_failed_job_keeps_its_error_before_the_artefacts(wakey_home, tmp_path) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["boom"], status="failed", exit_code=1, cwd=str(tmp_path),
          expect=["out/*.json"])
    lines = render_digest(build_digest(directory, with_gpu=False)).splitlines()
    assert lines[1].startswith("status: failed")
    assert lines[2].startswith("hint: reduce batch size")
    assert lines[3].startswith("error: ")
    artefact_line = next(index for index, line in enumerate(lines)
                         if line.startswith("artefacts:"))
    assert artefact_line > 3
    assert "note: exit 0" not in "\n".join(lines)


def test_a_running_job_says_artefacts_so_far(wakey_home, tmp_path) -> None:
    directory = state.make_job_dir()
    _seed(directory, ["working"], status="running", exit_code=None, cwd=str(tmp_path),
          expect=["out/*.json"])
    state.save_meta(directory, {"status": "running", "started_at": time.time() - 3,
                                "label": ""})
    text = render_digest(build_digest(directory, with_gpu=False))
    assert "artefacts so far: 0/1 present" in text
    assert "note: exit 0" not in text


def test_monitor_digest_container_removed_has_no_exit_code() -> None:
    event = _monitor_event(
        rule="container_exited", label="container_exited", containers=["da_y"],
        evidence={"container": "da_y", "exit_code": None, "status": "removed",
                  "note": "exit code unknown (container removed)"})
    first = render_monitor_event(event).splitlines()[0]
    assert first == "[wakey] container_exited da_y (container removed)"


def test_a_completed_run_far_under_its_family_expectation_says_so() -> None:
    """es750_s0–s2 ran the query-only arm in 138 s and reported exit 0 as if done."""
    event = _monitor_event(
        rule="container_exited", label="completed", containers=["da_es750_s1"],
        evidence={"container": "da_es750_s1", "exit_code": 0, "status": "exited",
                  "duration_s": "138", "expect_min": 660.0})
    text = render_monitor_event(event)
    assert ("[wakey] finished in 2 min, expected ~660 min: "
            "check the job ran what was intended") in text


def test_a_run_near_its_expectation_or_a_failure_gets_no_pace_note() -> None:
    long_run = _monitor_event(
        rule="container_exited", label="completed", containers=["da_x"],
        evidence={"container": "da_x", "exit_code": 0, "status": "exited",
                  "duration_s": "40000", "expect_min": 660.0})
    assert "finished in" not in render_monitor_event(long_run)
    failed = _monitor_event(
        rule="container_exited", label="exception", containers=["da_x"],
        evidence={"container": "da_x", "exit_code": 1, "status": "exited",
                  "duration_s": "138", "expect_min": 660.0})
    assert "finished in" not in render_monitor_event(failed)
    removed = _monitor_event(
        rule="container_exited", label="completed", containers=["da_x"],
        evidence={"container": "da_x", "exit_code": 0, "status": "removed",
                  "duration_s": "138", "expect_min": 660.0})
    assert "finished in" not in render_monitor_event(removed)


def _checkpoint_event(source: str, expect_min: float) -> dict:
    return {
        "rule": "checkpoint", "label": "checkpoint", "job_name": "es750c_s0",
        "target": "workspace:D:\\workspace\\CD-QueryPredict",
        "evidence": {"job": "es750c_s0", "percent": 10.0, "step": 75,
                     "total_steps": 750, "loss": 2.31, "loss_trend": "falling",
                     "eta_s": 8600.0, "percent_source": source,
                     "expect_min": expect_min},
    }


def test_a_checkpoint_from_steps_says_train_eta_and_the_job_estimate():
    line = render_monitor_event(_checkpoint_event("steps", 720.0)).splitlines()[0]
    assert line.startswith("[wakey] progress_check es750c_s0: 10% (75/750 steps)")
    assert "train ETA 143.3 min" in line
    assert "job estimate ~720 min" in line
    assert ", ETA " not in line


def test_a_clock_checkpoint_keeps_the_plain_eta():
    line = render_monitor_event(_checkpoint_event("clock", 1633.0)).splitlines()[0]
    assert "ETA 143.3 min" in line
    assert "train ETA" not in line
    assert "job estimate ~1633 min" in line
    assert "[from expect_min]" in line


def _watcher_dead_event(**evidence):
    base = {
        "watcher": "runlogs_wa", "pid_file": "/runlogs_wa/watcher.pid", "pid": 777,
        "alive": False, "heartbeat_age_min": 30.0,
        "heartbeat_at": "2026-12-14T08:14:08Z", "dead_before_started": False,
        "plan_jobs": ["wa_a", "wa_b"], "last_job": None,
    }
    base.update(evidence)
    return _monitor_event(rule="watcher_dead", label="watcher_dead", evidence=base)


def test_watcher_dead_digest_lists_first_ten_pending_and_the_count():
    pending = [f"wa_{index:02d}" for index in range(1, 16)]
    event = _watcher_dead_event(plan_jobs=["wa_finished"] + pending,
                                pending_jobs=pending[:10], pending_count=15)
    first = render_monitor_event(event).splitlines()[0]
    assert first.endswith("; 10 of 15 pending: " + " ".join(pending[:10])
                          + " (+5 more)"), first
    assert "wa_finished" not in first
    for hidden in pending[10:]:
        assert hidden not in first, first


def test_watcher_dead_digest_counts_small_and_empty_pending_lists():
    event = _watcher_dead_event(plan_jobs=["wa_done", "wa_queued", "wa_running"],
                                pending_jobs=["wa_queued", "wa_running"],
                                pending_count=2)
    first = render_monitor_event(event).splitlines()[0]
    assert first.endswith("; 2 pending: wa_queued wa_running"), first
    assert "wa_done" not in first, first
    event = _watcher_dead_event(plan_jobs=["wa_done_a", "wa_done_b"],
                                pending_jobs=[], pending_count=0)
    first = render_monitor_event(event).splitlines()[0]
    assert first.endswith("; no pending jobs (2 in plan)"), first


def test_watcher_dead_digest_renders_old_persisted_event_without_pending_fields():
    """Events stored before the pending snapshot keep their old plan listing."""
    first = render_monitor_event(_watcher_dead_event()).splitlines()[0]
    assert first.endswith("; plan still lists wa_a wa_b"), first
