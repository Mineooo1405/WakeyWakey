"""remote monitor: argv construction, dry-run without network, status."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from wakey import remote


def write_remotes(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"remotes": {"lab": {
        "name": "lab", "ssh": "lab", "port": None,
        "dir": "/data/michael/wakeywakey",
        "python": "python3",
        "pyz": "/data/michael/wakeywakey/wakey.pyz",
        "home": "/data/michael/wakeywakey/state",
    }}}), encoding="utf-8")


@pytest.fixture()
def home(tmp_path: Path, monkeypatch) -> Path:
    write_remotes(tmp_path / "remotes.json")
    monkeypatch.setenv(remote.ENV_REMOTES_FILE, str(tmp_path / "remotes.json"))
    return tmp_path


def test_monitor_args_round_trip(home: Path) -> None:
    args = remote.monitor_args("m20261210-120000-abcd", name_regex="^da_",
                               exclude=["ejpark_cl", "other"], empty_min=10,
                               stall_min=30, poll=60, target="da_orchestrator")
    assert args[0] == "monitor"
    assert args[args.index("--id") + 1] == "m20261210-120000-abcd"
    assert args[args.index("--name-regex") + 1] == "^da_"
    assert args[args.index("--empty-min") + 1] == "10.0"
    assert args[args.index("--stall-min") + 1] == "30.0"
    assert args[args.index("--poll") + 1] == "60.0"
    assert args[args.index("--target") + 1] == "da_orchestrator"
    assert args.count("--exclude") == 2


def test_dry_run_builds_script_without_network(home: Path, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("dry-run must not touch the network")

    monkeypatch.setattr(remote, "ssh_shell", boom)
    plan = remote.monitor_dry_run("lab", name_regex="^da_", exclude=["ejpark_cl"],
                                  empty_min=10, stall_min=30, poll=60,
                                  target="da_orchestrator", project="dense")
    assert re.fullmatch(r"m\d{8}-\d{6}-[0-9a-f]{4}", plan["job_id"])
    script = plan["script"]
    assert script.startswith(remote.UMASK)
    assert "mkdir -p " in script
    assert "umask 077;" in script
    assert "setsid" in script and "WAKEY_SERVER=1" in script
    assert plan["log"].endswith(f"monitor-{plan['job_id']}.log")
    assert "--target" in script and "da_orchestrator" in script
    assert f"job: {plan['job_id']}" in script


def test_start_monitor_parses_job_line(home: Path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_shell(remote_spec, script, **kwargs):
        calls.append(script)
        job = re.search(r"job: ([^'\s]+)", script).group(1)
        return subprocess.CompletedProcess([], 0, f"job: {job}\n", "")

    monkeypatch.setattr(remote, "ssh_shell", fake_shell)
    info = remote.start_monitor("lab", name_regex="^da_", target="da_orchestrator")
    assert info["job_id"] in info["script"]
    assert calls and "monitor" in calls[0]


def test_start_monitor_reports_failure(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(remote, "ssh_shell", lambda *_a, **_k: subprocess.CompletedProcess(
        [], 1, "", "docker: not found\n"))
    with pytest.raises(remote.RemoteError, match="failed to start"):
        remote.start_monitor("lab", name_regex="^da_", target="da_orchestrator")


def test_monitor_status_remote(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(remote, "ssh_exec", lambda _r, args, **kw: subprocess.CompletedProcess(
        args, 0, "monitor m1 status=running target=da_agent\n", ""))
    assert "status=running" in remote.monitor_status_remote("lab")


def test_status_needs_no_name_or_target(monkeypatch) -> None:
    from wakey import cli

    monkeypatch.setattr(remote, "monitor_status_remote",
                        lambda name: "monitor m1 status=running target=da\n")
    assert cli.cmd_remote(["monitor", "lab", "--status"]) == 0


def test_start_requires_name_regex_and_target() -> None:
    from wakey import cli

    with pytest.raises(SystemExit):
        cli.cmd_remote(["monitor", "lab"])


def write_rules(path: Path, project: str = "dense") -> Path:
    path.write_text(json.dumps({"project": project, "target": "da",
                                "name_regex": "^da_", "poll": 30,
                                "rules": {"stall": {"enabled": True, "stall_min": 20}}}),
                    encoding="utf-8")
    return path


def test_monitor_args_carry_the_rules_path(home: Path) -> None:
    args = remote.monitor_args("m1", name_regex="^da_", target="da",
                               rules_path="/data/michael/wakeywakey/state/rules/dense.json")
    assert args[args.index("--rules") + 1] == \
        "/data/michael/wakeywakey/state/rules/dense.json"


def test_dry_run_uploads_rules_file(tmp_path: Path, home: Path, monkeypatch) -> None:
    monkeypatch.setattr(remote, "ssh_shell", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("dry-run must not touch the network")))
    rules_file = write_rules(tmp_path / "dense.json")
    plan = remote.monitor_dry_run("lab", name_regex="^da_", target="da",
                                  rules_path=str(rules_file))
    assert plan["rules_path"] == "/data/michael/wakeywakey/state/rules/dense.json"
    assert "base64 -d" in plan["rules_upload"]
    assert "--rules" in plan["args"]
    assert plan["job_id"] in plan["script"]


def test_dry_run_rejects_rules_file_without_project(tmp_path: Path, home: Path) -> None:
    rules_file = tmp_path / "nameless.json"
    rules_file.write_text(json.dumps({"rules": {}}), encoding="utf-8")
    with pytest.raises(remote.RemoteError, match="project"):
        remote.monitor_dry_run("lab", name_regex="^da_", target="da",
                               rules_path=str(rules_file))


def test_start_monitor_uploads_rules_then_launches(tmp_path: Path, home: Path,
                                                   monkeypatch) -> None:
    calls: list[str] = []

    def fake_shell(remote_spec, script, **kwargs):
        calls.append(script)
        if "setsid" not in script:  # the rules-file upload: plain success
            return subprocess.CompletedProcess([], 0, "", "")
        job = re.search(r"job: ([^'\s]+)", script).group(1)
        return subprocess.CompletedProcess([], 0, f"job: {job}\n", "")

    monkeypatch.setattr(remote, "ssh_shell", fake_shell)
    rules_file = write_rules(tmp_path / "dense.json")
    info = remote.start_monitor("lab", name_regex="^da_", target="da",
                                rules_path=str(rules_file))
    assert len(calls) == 2, "upload first, then launch"
    assert "base64 -d" in calls[0] and "state/rules/dense.json" in calls[0]
    assert "monitor" in calls[1] and f"job: {info['job_id']}" in calls[1]
