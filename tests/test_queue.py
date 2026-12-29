"""The project queue: rows, transitions, cancel, plan gate, chains, seams."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from wakey import project, queue, state

DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "da_"},
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
               "/data/michael/logicol:/data/logicol"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    },
    "gpus": {"allowed": [0, 1], "min_free_mib": 23000, "max_concurrent": 4},
    "families": {"default": {"timeout_min": 60, "output_gb": 5},
                 "smoke": {"timeout_min": 20, "output_gb": 2},
                 "train_e5_base": {"timeout_min": 960, "output_gb": 30}},
    "images": {"allow": ["9fc6ed1139f3"]},
}


def config(**patch):
    raw = dict(DENSE)
    raw.update(patch)
    return project.normalize(raw)


def preflight_ok(**patch):
    base = {"ok": True, "checks": [{"name": "inputs", "ok": True, "detail": "1 file"}],
            "gpus": {"verdict": "cpu-only", "rows": [], "wanted": []},
            "argv": ["run", "--rm", "da_smoke"], "image": "9fc6ed1139f3",
            "timeout_min": 20, "family": "smoke"}
    base.update(patch)
    return base


def spec(job_id="dense-20261211-1200-0001", **patch):
    base = {"job_id": job_id, "name": "smoke", "family": "smoke",
            "command": ["python", "p311_colbert_smoke.py"], "gpus": []}
    base.update(patch)
    return base


def row(job_id="dense-20261211-1200-0001", **patch):
    data = queue.add_job(config(), spec(job_id, **patch), preflight_ok(),
                         wakey_dir_text=str(Path("/data/michael/wakeywakey")))
    return data


def test_a_cpu_smoke_becomes_ready_and_writes_the_row(tmp_path):
    data = row()
    assert data["status"] == "ready"
    assert data["container"] == "da_smoke"
    assert data["plan"] is None and data["preflight"]["ok"] is True
    path = queue.row_path("dense", data["job_id"])
    assert path.is_file()
    if os.name == "posix":
        assert oct(path.stat().st_mode)[-3:] == "600"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "ready" and saved["history"][0]["status"] == "ready"
    log = queue.queue_log_path("dense").read_text(encoding="utf-8").splitlines()
    assert json.loads(log[0])["action"] == "submit"
    config_file = queue.config_path("dense")
    assert config_file.is_file()


def test_a_failed_preflight_blocks_with_the_reason_recorded():
    failed = preflight_ok(ok=False, checks=[
        {"name": "inputs", "ok": False, "detail": "missing data/splits/dev.jsonl"},
        {"name": "sidecars", "ok": True, "detail": "ok"}])
    data = queue.add_job(config(), spec(), failed, wakey_dir_text="/data/michael/wakeywakey")
    assert data["status"] == "blocked"
    assert "missing data/splits/dev.jsonl" in data["reason"]
    assert data["preflight"]["failures"] == ["inputs"]


def test_a_job_behind_an_active_dep_is_pending_and_a_failed_dep_skips_it():
    first = row("dense-20261211-1200-0001")
    second = queue.add_job(config(), spec("dense-20261211-1200-0002",
                                          name="smoke2", deps=[first["job_id"]]),
                           preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert second["status"] == "pending"
    assert first["job_id"] in second["reason"]

    queue.cancel_job("dense", first["job_id"], reason="test")
    third = queue.add_job(config(), spec("dense-20261211-1200-0003",
                                         name="smoke3", deps=[first["job_id"]]),
                          preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert third["status"] == "skipped"
    assert first["job_id"] in third["reason"]


def test_a_launch_failed_dep_is_terminal_failure_for_new_dependents_and_chains():
    first = row("dense-20261211-1200-0013", chain="launch_failed_chain")
    path = queue.row_path("dense", first["job_id"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["status"] = "launch_failed"
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert "launch_failed" in queue.STATUSES and "launch_failed" in queue.TERMINAL
    dependent = queue.add_job(config(), spec("dense-20261211-1200-0014",
                                              name="smoke_after_launch",
                                              deps=[first["job_id"]]),
                              preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert dependent["status"] == "skipped"
    assert first["job_id"] in dependent["reason"]
    assert queue.chain_status("dense", dependent["chain"])["state"] == "failed"


def test_an_unknown_dep_blocks_instead_of_skipping_and_is_not_a_failure():
    """A dep with no exit code is terminal but not failed (2026-12-14)."""
    first = row("dense-20261211-1200-0011")
    path = queue.row_path("dense", first["job_id"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["status"] = "unknown"
    stored["exit_code"] = None
    stored["exit_source"] = "no exit code recorded"
    path.write_text(json.dumps(stored), encoding="utf-8")
    second = queue.add_job(config(), spec("dense-20261211-1200-0012", name="smoke4",
                                          deps=[first["job_id"]]),
                           preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert second["status"] == "blocked"
    assert "without an exit code" in second["reason"]
    assert first["job_id"] in second["reason"]
    assert "unknown" in queue.TERMINAL


def test_cancel_of_a_pending_job_sets_cancelled_and_the_flag():
    first = row("dense-20261211-1200-0001")
    second = queue.add_job(config(), spec("dense-20261211-1200-0002", name="smoke2",
                                          deps=[first["job_id"]]), preflight_ok(),
                           wakey_dir_text="/data/michael/wakeywakey")
    cancelled = queue.cancel_job("dense", second["job_id"], reason="changed my mind")
    assert cancelled["status"] == "cancelled"
    assert "changed my mind" in cancelled["reason"]
    flag = state.job_dir(second["job_id"]) / "CANCEL"
    assert flag.is_file()
    assert json.loads(flag.read_text(encoding="utf-8"))["reason"] == "changed my mind"
    log = [json.loads(line) for line in
           queue.queue_log_path("dense").read_text(encoding="utf-8").splitlines()]
    assert any(item["action"] == "cancel" and item["job"] == second["job_id"]
               for item in log)
    with pytest.raises(queue.QueueError) as caught:
        queue.cancel_job("dense", second["job_id"])
    assert caught.value.code == 1 and "already cancelled" in str(caught.value)


def test_cancel_takes_a_job_name_and_refuses_an_ambiguous_one():
    first = row("dense-20261211-1200-0001")
    for job_id in ("dense-20261211-1200-0002", "dense-20261211-1200-0003"):
        queue.add_job(config(), spec(job_id, name="same"), preflight_ok(),
                      wakey_dir_text="/data/michael/wakeywakey")
    with pytest.raises(queue.QueueError) as caught:
        queue.cancel_job("dense", "same")
    assert "active rows" in str(caught.value)
    assert queue.cancel_job("dense", first["name"])["status"] == "cancelled"


def test_cancel_refuses_a_running_gpu_row_the_queue_did_not_launch():
    data = row("dense-20261211-1200-0001")
    queue.write_row({**data, "status": "running", "gpus": [1], "started_at": 1.0})
    with pytest.raises(queue.QueueError) as caught:
        queue.cancel_job("dense", data["job_id"])
    assert "watcher-owned" in str(caught.value)
    assert not (state.job_dir(data["job_id"]) / "CANCEL").exists()
    queue.write_row({**data, "status": "running", "gpus": [1], "started_at": 1.0,
                     "launched_by": "d-20261214-0000-aaaa"})
    assert queue.cancel_job("dense", data["job_id"])["status"] == "cancel_requested"


def test_a_gpu_submit_without_an_approved_plan_is_refused_and_writes_nothing():
    with pytest.raises(queue.QueueError) as caught:
        queue.add_job(config(), spec(gpus=[0], family="train_e5_base"),
                      preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert caught.value.code == 3 and "no approved plan" in str(caught.value)
    assert queue.list_rows("dense") == []
    audit = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=queue-refuse" in audit


def test_submit_rights_disabled_refuses_admission_before_writing_job_state():
    cfg = config(permissions={"submit": False})
    assert project.submit_allowed(cfg) is False
    with pytest.raises(queue.QueueError) as caught:
        queue.add_job(cfg, spec(name="new_job"), preflight_ok(),
                      wakey_dir_text="/data/michael/wakeywakey")
    assert caught.value.code == 3
    assert "no submit rights" in str(caught.value)
    assert "permissions.submit is false" in str(caught.value)
    assert not queue.queue_root("dense").exists()
    assert queue.list_rows("dense") == []


@pytest.mark.parametrize("value", ["false", 0, None])
def test_only_boolean_false_grants_no_rights_and_invalid_types_fail_closed(value):
    cfg = config()
    cfg["permissions"] = {"submit": value}
    assert project.submit_allowed(cfg) is False
    with pytest.raises(queue.QueueError) as caught:
        queue.normalize_spec(cfg, spec())
    assert caught.value.code == 3


def test_old_operator_config_without_permissions_keeps_submit_rights():
    cfg = config()
    cfg.pop("permissions", None)
    assert project.submit_allowed(cfg) is True
    assert queue.normalize_spec(cfg, spec())["name"] == "smoke"


def test_a_gpu_submit_matching_the_approved_plan_is_ready():
    base = config()
    command = ["python", "scripts/run_grid.py", "--name", "grid"]
    approved = project.approve_plan(base, "train_e5_base", command, [0, 1],
                                    card_hours=23.1, seeds=[0], approved_by="user",
                                    approved_at="2026-12-11T03:00:00Z",
                                    approval_text="go", session="terminal")
    data = queue.add_job(approved, spec(name="grid", family="train_e5_base", gpus=[0, 1],
                                        command=command), preflight_ok(),
                         wakey_dir_text="/data/michael/wakeywakey")
    assert data["status"] == "ready"
    assert data["plan"]["family"] == "train_e5_base"
    saved = json.loads(queue.row_path("dense", data["job_id"]).read_text(encoding="utf-8"))
    assert saved["plan"]["config_sha256"] == data["plan"]["config_sha256"]
    assert len(saved["plan"]["config_sha256"]) == 64


def test_chain_after_bookkeeping_orders_the_members():
    first = row("dense-20261211-1200-0001", chain="grid_1e4")
    second = queue.add_job(config(), spec("dense-20261211-1200-0002", name="smoke2",
                                          deps=[first["job_id"]]),
                           preflight_ok(), wakey_dir_text="/data/michael/wakeywakey")
    assert second["chain"] == "grid_1e4"
    data = queue.chain_status("dense", "grid_1e4")
    assert [member["job_id"] for member in data["members"]] == [first["job_id"],
                                                                second["job_id"]]
    assert data["state"] == "pending"
    queue.cancel_job("dense", first["job_id"], reason="done")
    assert queue.chain_status("dense", "grid_1e4")["members"][0]["status"] == "cancelled"


def test_pause_and_resume_are_recorded_without_deleting_the_flag():
    queue.pause("dense", reason="cutover")
    assert queue.is_paused("dense") is True
    queue.resume("dense", reason="cutover done")
    assert queue.is_paused("dense") is False
    data = json.loads(queue.paused_path("dense").read_text(encoding="utf-8"))
    assert data["paused"] is False and data["reason"] == "cutover done"


def test_summary_and_render_list_the_rows():
    row("dense-20261211-1200-0001")
    data = queue.summary("dense")
    assert data["counts"]["ready"] == 1
    text = queue.render_status(data)
    assert "dense-20261211-1200-0001" in text and "ready" in text


def test_remote_submit_refuses_before_upload_or_server_call_when_rights_are_off():
    calls: list[str] = []
    cfg = config(permissions={"submit": False})
    with pytest.raises(queue.QueueError) as caught:
        queue.submit(lambda script: calls.append("shell"), lambda argv: calls.append("run"),
                     cfg, spec())
    assert caught.value.code == 3 and "no submit rights" in str(caught.value)
    assert calls == []


def test_submit_uploads_the_envelope_then_adds_it_on_the_server():
    seen = {}

    def shell(script):
        seen["script"] = script
        return (0, "", "")

    def run(argv):
        seen["argv"] = argv
        row_json = {"job_id": "dense-20261211-1200-0001", "status": "ready",
                    "family": "smoke", "gpus": [], "container": "da_smoke",
                    "reason": "preflight passed"}
        return (0, json.dumps(row_json), "")

    data = queue.submit(shell, run, config(), spec())
    assert data["status"] == "ready" and data["job_id"] == "dense-20261211-1200-0001"
    assert "mkdir -p" in seen["script"] and "base64 -d" in seen["script"]
    assert "dense-20261211-1200-0001.json" in seen["script"]
    assert seen["argv"][:3] == ["queue", "add", "--file"]
    assert seen["argv"][3].endswith("incoming\\dense-20261211-1200-0001.json") \
        or seen["argv"][3].endswith("incoming/dense-20261211-1200-0001.json")
    assert seen["argv"][-1] == "--json"


def test_submit_accepts_pretty_printed_json_from_queue_add():
    row_json = {"job_id": "dense-20261211-1200-0002", "status": "ready", "family": "smoke",
                "gpus": [], "container": "da_smoke", "reason": "preflight passed"}
    text = json.dumps(row_json, indent=2, sort_keys=True)
    data = queue.submit(lambda script: (0, "", ""), lambda argv: (0, text, ""),
                        config(), spec())
    assert data["job_id"] == "dense-20261211-1200-0002"


def test_submit_reports_an_upload_failure():
    def shell(script):
        return (255, "", "ssh: connect to host lab port 22: refused")

    with pytest.raises(queue.QueueError) as caught:
        queue.submit(shell, lambda argv: (0, "{}", ""), config(), spec())
    assert caught.value.code == 1 and "connect to host lab" in str(caught.value)
