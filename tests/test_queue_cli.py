"""CLI and MCP surfaces of the queue: list/pause/status/cancel/add/submit."""
from __future__ import annotations

import json
import types

import pytest

from wakey import cli, project, queue, state

DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "da_"},
    "mounts": {"ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
               "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"]},
    "gpus": {"allowed": [0, 1]},
    "families": {"default": {"timeout_min": 60, "output_gb": 5},
                 "smoke": {"timeout_min": 20, "output_gb": 2}},
    "images": {"allow": ["9fc6ed1139f3"]},
}


def config():
    return project.normalize(dict(DENSE))


def preflight_ok():
    return {"ok": True, "checks": [], "gpus": {"verdict": "cpu-only", "rows": []},
            "argv": ["run", "--rm", "da_smoke"], "image": "9fc6ed1139f3",
            "timeout_min": 20, "family": "smoke"}


def spec(job_id="dense-20261211-1200-0001", **patch):
    base = {"job_id": job_id, "name": "smoke", "family": "smoke",
            "command": ["python", "smoke.py"], "gpus": []}
    base.update(patch)
    return base


def row(job_id="dense-20261211-1200-0001", **patch):
    return queue.add_job(config(), spec(job_id, **patch), preflight_ok(),
                         wakey_dir_text="/data/michael/wakeywakey")


def test_cli_status_and_queue_list(tmp_path, capsys):
    row()
    assert cli.main(["status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["ready"] == 1 and data["project"] == "dense"
    assert cli.main(["queue", "list"]) == 0
    out = capsys.readouterr().out
    assert "project: dense" in out and "dense-20261211-1200-0001" in out


def test_cli_queue_pause_and_resume(tmp_path, capsys):
    row()
    assert cli.main(["queue", "pause", "--reason", "cutover"]) == 0
    assert queue.is_paused("dense") is True
    assert cli.main(["queue", "resume"]) == 0
    assert queue.is_paused("dense") is False
    assert "paused=True" in capsys.readouterr().out


def test_cli_cancel_reports_the_new_status_and_refuses_unknown_jobs(tmp_path, capsys):
    row()
    assert cli.main(["cancel", "dense-20261211-1200-0001", "--reason", "no longer needed"]) == 0
    out = capsys.readouterr().out
    assert "is now cancelled" in out and "no longer needed" in out
    assert cli.main(["cancel", "dense-1999-0000-0000"]) == 2
    assert "no job" in capsys.readouterr().err


def test_cli_status_for_one_job_and_a_missing_project(tmp_path, capsys):
    row()
    assert cli.main(["status", "dense-20261211-1200-0001", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    assert cli.main(["status", "--project", "ghost"]) == 2
    assert "no queue for project" in capsys.readouterr().err


def test_cli_queue_add_records_the_uploaded_envelope(tmp_path, capsys, monkeypatch):
    from wakey import preflight

    monkeypatch.setattr(preflight, "run", lambda *a, **k: preflight_ok())
    path = tmp_path / "envelope.json"
    path.write_text(json.dumps({"config": config(), "spec": spec()}), encoding="utf-8")
    assert cli.main(["queue", "add", "--file", str(path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ready" and data["job_id"] == "dense-20261211-1200-0001"


def test_cli_queue_add_reports_a_bad_envelope(tmp_path, capsys):
    path = tmp_path / "envelope.json"
    path.write_text(json.dumps({"spec": spec()}), encoding="utf-8")
    assert cli.main(["queue", "add", "--file", str(path)]) == 2
    assert "not a submit envelope" in capsys.readouterr().err


def test_cli_submit_non_dry_run_uploads_and_prints_the_row(tmp_path, capsys, monkeypatch):
    from wakey import remote as remote_mod

    path = tmp_path / project.FILE_NAME
    project.save(path, config())
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "smoke.py"]), encoding="utf-8")
    calls = {}

    def fake_shell(record, script, timeout=60.0):
        calls["script"] = script
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_exec(record, argv, timeout=600.0):
        calls["argv"] = argv
        body = {"job_id": "dense-20261211-1200-0001", "status": "ready",
                "family": "smoke", "gpus": [], "container": "da_smoke",
                "reason": "preflight passed"}
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr(remote_mod, "get",
                        lambda name: {"name": name, "dir": "/data/michael/wakeywakey",
                                      "home": "/data/michael/wakeywakey/state"})
    monkeypatch.setattr(remote_mod, "ssh_shell", fake_shell)
    monkeypatch.setattr(remote_mod, "ssh_exec", fake_exec)
    code = cli.main(["submit", "--project-file", str(path), "--cmd-file", str(cmd),
                     "--family", "smoke", "--cpu-only", "--name", "smoke",
                     "--remote", "lab"])
    assert code == 0
    out = capsys.readouterr().out
    assert "job: dense-20261211-1200-0001" in out and "status: ready" in out
    assert calls["script"].startswith("mkdir -p") or "base64 -d" in calls["script"]
    assert calls["argv"][:3] == ["queue", "add", "--file"]


def test_cli_submit_refuses_a_gpu_job_without_a_plan(tmp_path, capsys):
    path = tmp_path / project.FILE_NAME
    project.save(path, config())
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "smoke.py"]), encoding="utf-8")
    code = cli.main(["submit", "--project-file", str(path), "--cmd-file", str(cmd),
                     "--family", "smoke", "--gpus", "0"])
    assert code == 3
    assert "no approved plan" in capsys.readouterr().err
    assert queue.list_rows("dense") == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_submit_refuses_disabled_submit_before_reading_remote_or_preflighting(
        tmp_path, capsys, monkeypatch, dry_run):
    from wakey import remote as remote_mod

    cfg = config()
    cfg["permissions"] = {"submit": False}
    path = tmp_path / project.FILE_NAME
    project.save(path, cfg)
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "should-never-run.py"]), encoding="utf-8")
    monkeypatch.setattr(remote_mod, "get", lambda name: pytest.fail("remote must not be read"))
    argv = ["submit", "--project-file", str(path), "--cmd-file", str(cmd),
            "--family", "smoke", "--cpu-only", "--name", "refused"]
    if dry_run:
        argv.append("--dry-run")
    assert cli.main(argv) == 3
    err = capsys.readouterr().err
    assert "refused: project 'dense' has no submit rights" in err
    assert "permissions.submit is false" in err
    assert queue.list_rows("dense") == []


def test_mcp_submit_refuses_disabled_submit_before_dry_run_or_upload(tmp_path):
    from wakey import mcp_server

    cfg = config()
    cfg["permissions"] = {"submit": False}
    path = tmp_path / project.FILE_NAME
    project.save(path, cfg)
    answer = mcp_server._tool_submit(object(), {
        "project_file": str(path), "cmd_file": str(tmp_path / "never-read.json"),
        "family": "smoke", "gpus": [], "dry_run": False,
    })
    assert answer.startswith("error: project 'dense' has no submit rights")
    assert "permissions.submit is false" in answer
    assert queue.list_rows("dense") == []


def test_mcp_lists_the_queue_tools_and_serves_status_and_cancel(tmp_path):
    from wakey import mcp_server

    names = {tool["name"] for tool in mcp_server.TOOLS}
    assert {"wakey_submit", "wakey_status", "wakey_cancel"} <= names
    row()
    text = mcp_server.call_tool("wakey_status", {})
    assert json.loads(text)["counts"]["ready"] == 1
    text = mcp_server.call_tool("wakey_cancel", {"job_id": "dense-20261211-1200-0001",
                                                 "reason": "tool"})
    assert json.loads(text)["status"] == "cancelled"
    assert queue.read_row("dense", "dense-20261211-1200-0001")["status"] == "cancelled"


def test_mcp_submit_without_a_remote_explains_what_to_run(tmp_path):
    from wakey import mcp_server

    text = mcp_server.call_tool("wakey_submit", {"cmd_file": "cmd.json"})
    assert text.startswith("error:") and "--remote" in text
