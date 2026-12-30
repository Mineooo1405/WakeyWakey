"""Project-agent self service: safe config publication, family add and coverage."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
from subprocess import CompletedProcess

import pytest

from wakey import (archives, checkpoint, cli, configchange, daemon, health, pinning, project,
                   queue, selfservice, remote, state, util)

from test_pin import _seed_plugin
from test_daemon import FakeDocker, free_cards, inspect_line


def _raw(workspace: Path) -> dict:
    return {
        "version": 2, "project": "p", "owner": "michael", "repo": str(workspace),
        "remote": "lab", "target": f"workspace:{workspace}",
        "data_root": "/data/michael", "workdir": "/data/p",
        "container": {"prefix": "da_"},
        "mounts": {"ro": ["/data/michael/p:/data/p"]},
        "gpus": {"allowed": [0]},
        "images": {"allow": ["9fc6ed1139f3"]},
        "families": {"neutral": {
            "timeout_min": 1440, "output_gb": 5, "max_concurrent": 4,
            "progress_check_at": 0.25,
        }},
        "migration": {"external_watcher": True},
    }


def _observe_raw(workspace: Path, prefix: str = "fresh_") -> dict:
    raw = copy.deepcopy(_raw(workspace))
    raw["container"] = {"prefix": prefix}
    raw["mounts"] = {"ro": [], "rw": [], "rw_by_family": {}}
    raw["gpus"] = {"allowed": []}
    raw["images"] = {"allow": []}
    raw["permissions"] = {"submit": False}
    raw["rules"] = {
        "queue_empty": {"enabled": False},
        "stall": {"enabled": True, "stall_min": 30.0},
        "log_silent": {"enabled": True, "silent_min": 40.0},
        "early_error": {"enabled": True},
        "disk_low": {"enabled": True, "path": "/data/michael", "min_free_gb": 50.0},
        "eta_exceeded": {"enabled": False},
    }
    return raw


def _workspace(tmp_path, wakey_home, monkeypatch, session="s-live"):
    workspace = tmp_path / "project"
    workspace.mkdir()
    raw = _raw(workspace)
    project.save(workspace / project.FILE_NAME, project.normalize(raw))
    _seed_plugin(state.home(), [{"id": session, "cwd": str(workspace)}],
                 {"p": str(workspace)})
    monkeypatch.setenv(state.ENV_SESSION, session)
    monkeypatch.chdir(workspace)
    return workspace, raw


class RemoteStub:
    def __init__(self, raw: bytes | None = None):
        self.raw = raw
        self.audits: list[tuple[str, str, str]] = []
        self.uploads: list[bytes] = []
        self.created: list[bytes] = []
        self.project_configs: dict[str, bytes] = {}
        self.containers: list[str] = []
        self.started: list[dict] = []
        self.online = False
        self.mode = "observe"
        self.daemon_id = "d-old"
        self.build = "111111111111"

    def fetch_project_config(self, remote, project_name):
        assert remote == "lab" and project_name == "p"
        return self.raw

    def upload_project_config(self, remote, project_name, raw):
        assert remote == "lab" and project_name == "p"
        self.uploads.append(bytes(raw))
        self.raw = bytes(raw)
        return hashlib.sha256(self.raw).hexdigest()

    def create_project_config(self, remote, project_name, raw):
        assert remote == "lab" and project_name == "p"
        if self.raw is not None:
            raise remote_mod_error("target already exists")
        self.created.append(bytes(raw))
        self.raw = bytes(raw)
        return hashlib.sha256(self.raw).hexdigest()

    def list_project_configs(self, remote):
        assert remote == "lab"
        return dict(self.project_configs)

    def list_container_names(self, remote):
        assert remote == "lab"
        return list(self.containers)

    def audit_agent_call(self, remote, action, project_name, session=""):
        self.audits.append((action, project_name, session))
        return "audited"

    def daemon_status_rows(self, remote, project_name=""):
        assert remote == "lab"
        if not self.online:
            return []
        return [{
            "id": self.daemon_id, "project": "p", "pid_alive": True,
            "mode": self.mode, "shadow": self.mode in ("observe", "shadow"),
            "build": self.build,
            "config_sha256": hashlib.sha256(self.raw or b"").hexdigest(),
            "config_generation": 2, "reload_error": "",
        }]

    def start_daemon(self, remote, **kwargs):
        self.started.append(kwargs)
        self.online = True
        self.daemon_id = "d-new"
        return {"job_id": "d-new"}


def remote_mod_error(message):
    """Local stand-in for remote.RemoteError without importing it at module top."""
    return RuntimeError(message)


def _good_health():
    return health.HealthReport(
        True, (),
        ("pin=p:live", "daemon=p:alive,pid=1", "stream=lab:stable,age=0s",
         "plugin age=0s"))


def test_rules_report_lists_enabled_rules_and_warns_without_hang_coverage(tmp_path):
    cfg = project.normalize(_raw(tmp_path))
    warning = ("warning: neither stall nor log_silent is enabled; "
               "a hung container will not wake anyone")
    assert selfservice._rules_report(cfg) == ["rules: container_exited", warning]

    for rule in ("stall", "log_silent"):
        enabled = copy.deepcopy(cfg)
        enabled["rules"] = {rule: {"enabled": True}}
        assert selfservice._rules_report(enabled) == [
            f"rules: {rule}, container_exited"]

    observe = project.normalize(_observe_raw(tmp_path))
    assert selfservice._rules_report(observe) == [
        "rules: stall, log_silent, early_error, disk_low, container_exited"]


def test_up_publishes_config_starts_only_observer_registers_and_confirms(
        wakey_home, tmp_path, monkeypatch, capsys):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    policy_path = state.home() / "projects" / "p.json"
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(json.dumps(
        {"wake_policy": {"successes": "hold", "max_hold_min": 45}}), encoding="utf-8")
    old_bytes = (workspace / project.FILE_NAME).read_bytes()
    updated, _, _ = selfservice.add_family_config(project.load(workspace / project.FILE_NAME), "train_", steps=10)
    project.save(workspace / project.FILE_NAME, updated)
    stub = RemoteStub(old_bytes)
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: _good_health())
    monkeypatch.setattr(archives, "current_build_id", lambda: stub.build)
    assert cli.main(["up", "--project", "p"]) == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "coverage ready", "running build: 111111111111",
        "current build: 111111111111", "build: current",
        "rules: container_exited",
        "warning: neither stall nor log_silent is enabled; "
        "a hung container will not wake anyone",
        "policy: successes=hold max_hold_min=45.0",
    ]
    assert stub.raw == (workspace / project.FILE_NAME).read_bytes()
    assert len(stub.uploads) == 1
    assert stub.started == [{"project": "p", "shadow": False, "mode": "observe"}]
    assert stub.audits == [("up", "p", "s-live")]
    registration = json.loads((workspace / ".wakey" / "session.json").read_text(encoding="utf-8"))
    assert registration["project"] == "p" and registration["session"] == "s-live"
    assert json.loads((state.home() / "session-pins.json").read_text(encoding="utf-8")) == {
        "p": "s-live"}
    local_audit = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=up" in local_audit and "target=project:p" in local_audit


def test_up_refuses_nonlive_session_before_any_remote_action(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch, "s-other")
    _seed_plugin(state.home(), [{"id": "s-live", "cwd": str(workspace)}],
                 {"p": str(workspace)})
    monkeypatch.setenv(state.ENV_SESSION, "s-other")
    stub = RemoteStub((workspace / project.FILE_NAME).read_bytes())
    stub.audit_agent_call = lambda *args, **kwargs: pytest.fail("remote audit must wait")
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    with pytest.raises(selfservice.SelfServiceError, match="not live"):
        selfservice.up("p")
    assert not (workspace / ".wakey" / "session.json").exists()
    assert "action=up" in (state.home() / "audit.log").read_text(encoding="utf-8")
    refused = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=up-refused" in refused and "not live" in refused


def test_up_refuses_unsafe_bootstrap_before_any_inventory_or_start(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = RemoteStub()
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "create_project_config", stub.create_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "list_project_configs", stub.list_project_configs)
    monkeypatch.setattr(selfservice.remote_mod, "list_container_names", stub.list_container_names)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    with pytest.raises(selfservice.SelfServiceError, match="refuses GPU launch"):
        selfservice.up("p", wait_s=0.01)
    assert stub.raw is None and not stub.created and not stub.uploads and not stub.started
    assert not (workspace / ".wakey" / "session.json").exists()
    refused = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=up-refused" in refused and "refuses GPU launch" in refused


def test_up_refuses_operator_only_config_change_without_upload_or_daemon(
        wakey_home, tmp_path, monkeypatch):
    workspace, raw = _workspace(tmp_path, wakey_home, monkeypatch)
    remote = copy.deepcopy(raw)
    remote["gpus"]["allowed"] = [0, 1]
    stub = RemoteStub(json.dumps(project.normalize(remote)).encode("utf-8"))
    original = stub.raw
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    with pytest.raises(selfservice.SelfServiceError, match="gpus.allowed"):
        selfservice.up("p", wait_s=0.01)
    assert not stub.uploads and not stub.started
    assert stub.raw == original
    assert stub.audits == [("up", "p", "s-live")]


def test_up_bootstraps_observe_only_config_from_a_folder_with_only_project_file(
        wakey_home, tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "brand-new"
    workspace.mkdir()
    project.save(workspace / project.FILE_NAME, _observe_raw(workspace))
    # The fresh agent has live telemetry, but no prior registration, pin, or
    # .wakey/session.json; the project folder contains only the config file.
    _seed_plugin(state.home(), [{"id": "s-live", "cwd": str(workspace)}], {})
    monkeypatch.setenv(state.ENV_SESSION, "s-live")
    monkeypatch.chdir(workspace)
    assert [path.name for path in workspace.iterdir()] == [project.FILE_NAME]

    stub = RemoteStub()
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "create_project_config", stub.create_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "list_project_configs", stub.list_project_configs)
    monkeypatch.setattr(selfservice.remote_mod, "list_container_names", stub.list_container_names)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: _good_health())
    monkeypatch.setattr(archives, "current_build_id", lambda: stub.build)

    assert cli.main(["up", "--project", "p"]) == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "coverage ready", "running build: 111111111111",
        "current build: 111111111111", "build: current",
        "rules: stall, log_silent, early_error, disk_low, container_exited",
        "policy: successes=wake max_hold_min=30.0",
    ]
    assert len(stub.created) == 1 and not stub.uploads
    created = json.loads(stub.raw.decode("utf-8"))
    assert created["permissions"] == {"submit": False}
    assert created["gpus"]["allowed"] == [] and created["plans"] == {}
    assert created["mounts"] == {"ro": [], "rw": [], "rw_by_family": {}}
    assert stub.started == [{"project": "p", "shadow": False, "mode": "observe"}]
    assert stub.audits == [("up", "p", "s-live")]
    assert (workspace / ".wakey" / "session.json").is_file()
    assert json.loads((state.home() / "registrations.json").read_text(encoding="utf-8"))[
        "p"]["session"] == "s-live"


def test_up_reuses_outdated_observer_warns_but_never_restarts_it(
        wakey_home, tmp_path, monkeypatch, capsys):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = RemoteStub((workspace / project.FILE_NAME).read_bytes())
    stub.online = True
    stub.daemon_id = "d-old-build"
    stub.build = "111111111111"
    monkeypatch.setattr(archives, "current_build_id", lambda: "222222222222")
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: _good_health())

    assert cli.main(["up", "--project", "p"]) == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "coverage ready",
        "running build: 111111111111",
        "current build: 222222222222",
        "build: outdated",
        "rules: container_exited",
        "warning: neither stall nor log_silent is enabled; "
        "a hung container will not wake anyone",
        "policy: successes=wake max_hold_min=30.0",
    ]
    # The old observer is reused as-is: no stop, no second start, no new
    # daemon id.  It still serves the normal registration/coverage path.
    assert stub.started == []
    assert stub.daemon_id == "d-old-build"
    assert stub.audits == [("up", "p", "s-live")]
    assert json.loads((workspace / ".wakey" / "session.json").read_text(
        encoding="utf-8"))["session"] == "s-live"


def test_up_bootstraps_refuse_lab_prefix_overlap_before_create(
        wakey_home, tmp_path, monkeypatch):
    workspace = tmp_path / "brand-new"
    workspace.mkdir()
    project.save(workspace / project.FILE_NAME, _observe_raw(workspace))
    _seed_plugin(state.home(), [{"id": "s-live", "cwd": str(workspace)}], {})
    monkeypatch.setenv(state.ENV_SESSION, "s-live")
    monkeypatch.chdir(workspace)
    other = project.normalize(_observe_raw(workspace, "fresh_old_"))
    stub = RemoteStub()
    stub.project_configs = {"other": json.dumps(other).encode("utf-8")}
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "create_project_config", stub.create_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "list_project_configs", stub.list_project_configs)
    monkeypatch.setattr(selfservice.remote_mod, "list_container_names", stub.list_container_names)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    with pytest.raises(selfservice.SelfServiceError, match="overlaps project 'other'"):
        selfservice.up("p", wait_s=0.01)
    assert stub.raw is None and not stub.created and not stub.started


def test_up_bootstraps_refuse_existing_container_with_prefix_before_create(
        wakey_home, tmp_path, monkeypatch):
    workspace = tmp_path / "brand-new"
    workspace.mkdir()
    project.save(workspace / project.FILE_NAME, _observe_raw(workspace))
    _seed_plugin(state.home(), [{"id": "s-live", "cwd": str(workspace)}], {})
    monkeypatch.setenv(state.ENV_SESSION, "s-live")
    monkeypatch.chdir(workspace)
    stub = RemoteStub()
    stub.containers = ["fresh_job"]
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "create_project_config", stub.create_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "list_project_configs", stub.list_project_configs)
    monkeypatch.setattr(selfservice.remote_mod, "list_container_names", stub.list_container_names)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    with pytest.raises(selfservice.SelfServiceError, match="already exists on the lab"):
        selfservice.up("p", wait_s=0.01)
    assert stub.raw is None and not stub.created and not stub.started


def test_up_without_project_file_prints_next_step_without_remote_or_registration(
        wakey_home, tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "empty-project"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv(state.ENV_SESSION, "s-live")
    assert cli.main(["up", "--project", "p"]) == 1
    err = capsys.readouterr().err
    assert "next:" in err and "wakey.project.json" in err
    assert "docs/self-service.md" in err
    assert list(workspace.iterdir()) == []


def test_bootstrap_refusal_gives_the_exact_local_rights_or_prefix_reason(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    good = project.normalize(_observe_raw(workspace))
    assert selfservice.bootstrap_refusal(good) == ""
    cases = []
    short = copy.deepcopy(good)
    short["container"]["prefix"] = "a_"
    cases.append((short, "too short", "at least 3 characters"))
    dashed = copy.deepcopy(good)
    dashed["container"]["prefix"] = "fresh-"
    cases.append((dashed, "end with '_'", "fresh-"))
    submit = copy.deepcopy(good)
    submit["permissions"] = {"submit": True}
    cases.append((submit, "refuses submit rights", "permissions.submit"))
    gpu = copy.deepcopy(good)
    gpu["gpus"]["allowed"] = [0]
    cases.append((gpu, "refuses GPU launch", "gpus.allowed"))
    plans = copy.deepcopy(good)
    plans["plans"] = {"approved": {"family": "train"}}
    cases.append((plans, "refuses GPU launch", "plans"))
    mount = copy.deepcopy(good)
    mount["mounts"]["ro"] = ["/data/michael/p:/data/p"]
    cases.append((mount, "refuses mounts", "no mounts"))
    for config, reason, detail in cases:
        problem = selfservice.bootstrap_refusal(config)
        assert reason in problem and detail in problem


@pytest.mark.parametrize("prefix,other", [
    ("fresh_", "fresh_lab_"), ("fresh_lab_", "fresh_"), ("fresh_", "fresh_"),
])
def test_bootstrap_prefix_overlap_is_refused_in_both_directions(prefix, other):
    problem = selfservice.bootstrap_conflict_refusal(
        {"container": {"prefix": prefix}}, {"existing": other}, [])
    assert "overlaps project 'existing'" in problem
    assert other in problem and prefix in problem
    assert selfservice.bootstrap_conflict_refusal(
        {"container": {"prefix": "fresh_"}}, {"existing": "other_"}, ["unrelated_1"]) == ""
    assert "container 'fresh_job'" in selfservice.bootstrap_conflict_refusal(
        {"container": {"prefix": "fresh_"}}, {"existing": "other_"}, ["fresh_job"])


def test_agent_config_diff_cannot_grant_submit_rights_after_bootstrap(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    old = project.normalize(_observe_raw(workspace))
    wide = copy.deepcopy(old)
    wide["permissions"] = {"submit": True}
    refused = configchange.refusal(old, wide)
    assert "operator approval required" in refused and "permissions.submit" in refused


def test_up_refuses_existing_smoke_daemon_and_never_starts_a_second(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    old_bytes = (workspace / project.FILE_NAME).read_bytes()
    updated, _, _ = selfservice.add_family_config(
        project.load(workspace / project.FILE_NAME), "train_", steps=10)
    project.save(workspace / project.FILE_NAME, updated)
    stub = RemoteStub(old_bytes)
    stub.online = True
    stub.mode = "smoke-only"
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "create_project_config", stub.create_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    with pytest.raises(selfservice.SelfServiceError, match="smoke-only"):
        selfservice.up("p", wait_s=0.01)
    assert stub.raw == old_bytes and not stub.uploads and not stub.created and not stub.started
    assert not (workspace / ".wakey" / "session.json").exists()


def test_up_reports_missing_stream_metric_and_does_not_say_ready(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = RemoteStub((workspace / project.FILE_NAME).read_bytes())
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    partial = health.HealthReport(False, ("stream lab: disconnected",),
                                  ("pin=p:live", "daemon=p:alive,pid=1"))
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: partial)
    with pytest.raises(selfservice.SelfServiceError, match="stream"):
        selfservice.up("p", wait_s=0.01, interval=0.01)
    assert len(stub.started) == 1


def test_up_retry_after_coverage_refusal_reuses_started_observer(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = RemoteStub((workspace / project.FILE_NAME).read_bytes())
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    partial = health.HealthReport(False, ("stream lab: disconnected",),
                                  ("pin=p:live", "daemon=p:alive,pid=1"))
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: partial)
    with pytest.raises(selfservice.SelfServiceError, match="stream"):
        selfservice.up("p", wait_s=0.01, interval=0.01)
    assert len(stub.started) == 1 and len(stub.uploads) == 0

    # The observer and registration from the refused call are reused; the
    # config bytes still match, so a retry does not upload or start anything.
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: _good_health())
    monkeypatch.setattr(archives, "current_build_id", lambda: stub.build)
    assert selfservice.up("p").splitlines()[0] == "coverage ready"
    assert len(stub.started) == 1 and len(stub.uploads) == 0
    assert stub.daemon_id == "d-new"
    assert [audit[0] for audit in stub.audits].count("up") == 2


def test_coverage_problem_ignores_unrelated_project_but_requires_owner_and_remote_stream():
    home = Path(".")
    ctx = selfservice.Context("p", home, home, home / "x", {}, str(home), "lab", "s")
    report = health.HealthReport(False, ("pin other: session is not live",),
                                 ("pin=p:live", "pin=other:dead", "daemon=p:alive,pid=1",
                                  "daemon=other:dead", "stream=lab:stable,age=1s"))
    assert selfservice._coverage_problem(report, ctx) == ""
    for metrics, expected in [
        (("pin=p:live", "daemon=p:alive,pid=1"), "stream lab"),
        (("pin=p:dead", "daemon=p:alive,pid=1", "stream=lab:stable,age=1s"), "pin"),
        (("pin=p:live", "daemon=p:dead", "stream=lab:stable,age=1s"), "daemon p"),
        (("pin=p:live", "daemon=p:alive,pid=1", "stream=lab:stale,age=9m"), "stale"),
    ]:
        bad = health.HealthReport(False, (), metrics)
        assert expected in selfservice._coverage_problem(bad, ctx)


def test_add_family_is_first_match_literal_and_does_not_inherit_generic_progress():
    workspace = Path("D:/example")
    base = project.normalize(_raw(workspace))
    cfg, family, pattern = selfservice.add_family_config(
        base, "train.v1_", steps=120, expect_min=12.5, progress_at=0.1)
    assert family == "train_v1" and pattern == r"^train\.v1_"
    assert cfg["family_match"][0] == {"pattern": r"^train\.v1_", "family": family}
    added = cfg["families"][family]
    assert added["timeout_min"] == 60 and added["total_steps"] == 120
    assert added["expect_min"] == 12.5 and added["progress_check_at"] == 0.1
    assert added["progress_regex"] == checkpoint.STANDARD_PROGRESS_RE.pattern
    assert project.family_for_name(cfg, "train.v1_eval")[0] == family
    assert project.family_for_name(cfg, "trainXv1_eval")[0] != family
    # The generic family previously enabled progress at 25%; a fresh family
    # with no --progress-at stays disabled rather than inheriting it.
    no_progress, name, _ = selfservice.add_family_config(base, "plain_")
    assert no_progress["families"][name]["progress_check_at"] == 0.0
    assert "progress_regex" not in no_progress["families"][name]
    assert project.family_for_name(no_progress, "neutral_job")[0] == project.family_for_name(base, "neutral_job")[0]


@pytest.mark.parametrize("kwargs", [
    {"progress_regex": "(?P<step>[0-9]+)"},
    {"progress_at": 0.5, "progress_regex": "(?P<broken"},
    {"expect_min": 0}, {"steps": 0},
])
def test_add_family_rejects_bad_settings(kwargs):
    with pytest.raises(selfservice.FamilyError):
        selfservice.add_family_config(project.normalize(_raw(Path("D:/example"))), "x_", **kwargs)


def _stub_for_family(monkeypatch, workspace, *, online=True, mode="observe", remote_raw=None):
    stub = RemoteStub(remote_raw)
    stub.online = online
    stub.mode = mode
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    return stub


def test_family_add_saves_pushes_and_waits_for_running_observer_without_registering(
        wakey_home, tmp_path, monkeypatch):
    workspace, raw = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = _stub_for_family(monkeypatch, workspace, remote_raw=(workspace / project.FILE_NAME).read_bytes())
    line = selfservice.family_add("p", "train_", steps=100, expect_min=50, progress_at=0.1,
                                  wait_s=0.01)
    assert "family train: saved" in line and "daemon d-old reloaded config generation 2" in line
    local = project.load(workspace / project.FILE_NAME)
    assert local["family_match"][0]["pattern"] == "^train_"
    assert local["families"]["train"]["total_steps"] == 100
    assert local["families"]["train"]["progress_check_at"] == 0.1
    assert stub.raw == (workspace / project.FILE_NAME).read_bytes()
    assert len(stub.uploads) == 1 and not stub.started
    assert stub.audits == [("family-add", "p", "s-live")]
    assert not (workspace / ".wakey" / "session.json").exists()
    # Repeating exact arguments is idempotent; no second upload or config drift.
    second = selfservice.family_add("p", "train_", steps=100, expect_min=50, progress_at=0.1,
                                    wait_s=0.01)
    assert "daemon d-old" in second
    assert len(stub.uploads) == 1


def test_family_add_without_observer_saves_and_does_not_start_one(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    before = (workspace / project.FILE_NAME).read_bytes()
    stub = _stub_for_family(monkeypatch, workspace, online=False, remote_raw=before)
    line = selfservice.family_add("p", "tiny_", steps=3, wait_s=0.01)
    assert "saved" in line and "observer not running" in line and "wakey up" in line
    assert len(stub.uploads) == 1 and not stub.started
    assert "tiny" in project.load(workspace / project.FILE_NAME)["families"]


def test_family_add_never_uses_a_smoke_only_daemon_or_stops_it(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    before = (workspace / project.FILE_NAME).read_bytes()
    stub = _stub_for_family(monkeypatch, workspace, online=True, mode="smoke-only", remote_raw=before)
    with pytest.raises(selfservice.SelfServiceError, match="smoke-only.*not stopped"):
        selfservice.family_add("p", "tiny_", steps=3, wait_s=0.01)
    assert not stub.started
    # No operator-only field changed: only families/family_match were written.
    local = project.load(workspace / project.FILE_NAME)
    assert local["gpus"]["allowed"] == [0]
    assert local["migration"]["mode"] == "shadow"


def test_family_add_refuses_drift_in_protected_remote_config(
        wakey_home, tmp_path, monkeypatch):
    workspace, raw = _workspace(tmp_path, wakey_home, monkeypatch)
    remote = copy.deepcopy(raw)
    remote["gpus"]["allowed"] = [0, 1]
    remote_bytes = json.dumps(project.normalize(remote)).encode("utf-8")
    stub = _stub_for_family(monkeypatch, workspace, remote_raw=remote_bytes)
    with pytest.raises(selfservice.SelfServiceError, match="gpus.allowed"):
        selfservice.family_add("p", "tiny_", steps=3, wait_s=0.01)
    assert stub.raw == remote_bytes and not stub.uploads and not stub.started
    refused = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=family-add-refused" in refused and "gpus.allowed" in refused


def test_cli_family_add_passes_all_fields_to_selfservice(monkeypatch, capsys):
    calls = []
    def fake_add(project_name, match, **kwargs):
        calls.append((project_name, match, kwargs))
        return "family train: saved"
    monkeypatch.setattr(selfservice, "family_add", fake_add)
    assert cli.main(["family", "add", "--project", "p", "--match", "train_", "--steps", "100",
                     "--expect-min", "50", "--progress-at", "0.1", "--progress-regex", r"step=(?P<step>\d+)"]) == 0
    assert calls == [("p", "train_", {
        "steps": 100, "expect_min": 50.0, "progress_at": 0.1,
        "progress_regex": r"step=(?P<step>\d+)",
    })]
    assert capsys.readouterr().out.strip() == "family train: saved"


def test_cli_family_add_invalid_fraction_has_no_side_effect(monkeypatch, capsys):
    monkeypatch.setattr(selfservice, "family_add", lambda *a, **k: pytest.fail("must validate first"))
    assert cli.main(["family", "add", "--project", "p", "--match", "x_", "--progress-at", "1.2"]) == 1
    assert "--progress-at" in capsys.readouterr().err


def _hot_daemon(path, cfg, docker, emitted, *, now=1_800_000_000.0, poll=None,
                mode="observe"):
    rules = daemon.rules_for(cfg)
    if poll is not None:
        rules["poll"] = float(poll)
    return daemon.Daemon(
        "p", cfg, rules, job_id="d-hot", mode=mode,
        runner=docker, shell=free_cards(), read_text=lambda path: None,
        log_tail=lambda name: "", emit=emitted.append, clock=lambda: now,
        sleep=lambda seconds: None, config_path=path)


def test_observe_daemon_hot_reloads_family_at_tick_without_recreating_monitor_or_repeating_exit(
        wakey_home, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    cfg = project.normalize(_raw(workspace))
    project.save(path, cfg)
    docker = FakeDocker()
    docker.names = ["da_a"]
    docker.inspect = {"da_a": inspect_line(running=True)}
    emitted: list[dict] = []
    inst = _hot_daemon(path, project.load(path), docker, emitted)
    assert inst.config_generation == 1 and inst.mode == "observe" and inst.shadow is True
    monitor_object = inst.monitor
    episodes_object = inst.monitor.episodes
    state_object = inst.monitor.state
    inst._start_meta()
    inst._heartbeat(inst.clock())
    inst.tick()  # the first, running observation
    old_family = project.family_for_name(inst.config, "trainer_eval")[0]
    assert old_family != "train"
    updated, family, _ = selfservice.add_family_config(
        inst.config, "trainer_", steps=1000, expect_min=100, progress_at=0.1)
    assert family == "trainer"
    project.save(path, updated)
    assert inst._reload_config() is True
    assert inst.monitor is monitor_object
    assert inst.monitor.episodes is episodes_object
    assert inst.monitor.state is state_object
    assert inst.config_generation == 2 and inst.reload_error == ""
    assert inst._config_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert project.family_for_name(inst.config, "trainer_eval") == ("trainer", True)
    inst._heartbeat(inst.clock())
    rows = state.read_daemons()
    observed = next(row for row in rows if row.get("id") == "d-hot")
    assert observed["mode"] == "observe" and observed["pid_alive"] is True
    assert observed["config_generation"] == 2
    assert observed["config_sha256"] == inst._config_sha256
    inst.tick()  # still running after reload: no new exit episode
    assert [e["rule"] for e in emitted].count("container_exited") == 0
    docker.names = []
    docker.inspect["da_a"] = inspect_line(running=False, status="exited", exit_code=0)
    inst.tick()
    inst.tick()
    exits = [e for e in emitted if e["rule"] == "container_exited"]
    assert len(exits) == 1 and exits[0]["evidence"]["container"] == "da_a"


@pytest.mark.parametrize("mode", ["observe", "smoke-only"])
def test_hot_reloaded_family_wakes_an_adopted_trace_job_once_then_completes(
        wakey_home, tmp_path, mode):
    """The live trace family has expect_min=12, below the old 30-minute cutoff.

    A family added while a monitoring daemon is running must reach the checker
    for a container it adopts in BOTH observe and smoke-only modes: only
    launching requires the extra smoke-only rights. Seven steps of a 70-step
    run is 10%, so the standard WAKEY line fires exactly one progress_check;
    the exit fires one completed wake. Before the fix the expectation cutoff
    silently dropped the progress wake (and marked nothing).
    """
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    project.save(path, project.normalize(_raw(workspace)))
    now = 1_798_595_300.0
    docker = FakeDocker()
    emitted: list[dict] = []
    inst = _hot_daemon(path, project.load(path), docker, emitted, now=now, mode=mode)
    inst._start_meta()
    inst.tick()  # the original config has no trace family and no container

    updated, family, _ = selfservice.add_family_config(
        inst.config, "trace_", steps=70, expect_min=12, progress_at=0.1)
    assert family == "trace"
    project.save(path, updated)
    docker.names = ["da_trace_progress"]
    docker.inspect = {
        "da_trace_progress": inspect_line(
            running=True, started="2026-12-30T01:45:55.924822Z"),
    }
    docker.logs = {
        "da_trace_progress":
            "WAKEY step=7 total=70 loss=1.00 step_s=10.0000 elapsed=60.01\n",
    }
    inst.tick()  # reload, inspect/adopt, then checkpoint -- all in this tick
    assert inst.config_generation == 2
    assert inst.mode == mode and inst.shadow is (mode == "observe")

    rows = queue.all_rows("p")
    assert len(rows) == 1
    adopted = rows[0]
    assert adopted["adopted"] is True and adopted["shadow"] is False
    assert adopted["name"] == "trace_progress"
    assert adopted["family"] == "trace" and adopted["expect_min"] == 12.0
    checks = [e for e in emitted if e.get("rule") == "progress_check"]
    assert len(checks) == 1
    check = checks[0]
    assert check["label"] == "progress_check"
    assert check["job"] == "trace_progress" and check["job_name"] == "trace_progress"
    assert check["evidence"]["step"] == 7.0
    assert check["evidence"]["total_steps"] == 70.0
    assert check["evidence"]["percent"] == pytest.approx(10.0)
    assert inst.state.checkpointed == {
        "p-adopted-trace_progress-cid-da_trace": "pace"}

    inst.tick()  # still running: the durable checkpoint marker suppresses a repeat
    assert [e for e in emitted if e.get("rule") == "progress_check"] == checks
    assert inst.state.checkpointed == {
        "p-adopted-trace_progress-cid-da_trace": "pace"}

    docker.names = []
    docker.inspect["da_trace_progress"] = inspect_line(
        running=False, status="exited", exit_code=0,
        started="2026-12-30T01:45:55.924822Z",
        finished="2026-12-30T01:57:35.924822Z")
    inst.tick()
    inst.tick()
    exit_after_check = [e for e in emitted
                        if e.get("rule") in ("progress_check", "container_exited")]
    assert [e["rule"] for e in exit_after_check] == [
        "progress_check", "container_exited"]
    completed = exit_after_check[1]
    assert completed["label"] == "completed" and completed["job"] == "trace_progress"
    rows = queue.all_rows("p")
    assert len(rows) == 1 and rows[0]["status"] == "done"
    assert rows[0]["exit_code"] == 0 and rows[0]["adopted"] is True


def test_hot_reload_refuses_protected_or_bad_config_and_recovers_with_last_good(
        wakey_home, tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    cfg = project.normalize(_raw(workspace))
    project.save(path, cfg)
    emitted: list[dict] = []
    audits: list[tuple[str, str]] = []
    monkeypatch.setattr(daemon.guard, "audit", lambda action, target="": audits.append((action, target)))
    inst = _hot_daemon(path, project.load(path), FakeDocker(), emitted)
    old = copy.deepcopy(inst.config)
    # Operator-only field: refuse, retain the complete last good config.
    changed = copy.deepcopy(inst.config)
    changed["gpus"]["allowed"] = [0, 1]
    project.save(path, changed)
    assert inst._reload_config() is False
    assert "gpus.allowed" in inst.reload_error and "operator action required" in inst.reload_error
    assert inst.config == old and inst.config_generation == 1
    assert inst.monitor is not None
    refused_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert inst._reload_config() is False  # same refused bytes: no log spam
    assert [a for a, _ in audits].count("daemon-config-refused") == 1
    project.save(path, old)  # operator restores the last good bytes: error clears
    assert inst._reload_config() is False and inst.reload_error == ""
    assert audits[-1][0] == "daemon-config-reload" and "reverted" in audits[-1][1]
    assert refused_digest in dict(audits)["daemon-config-refused"] or any(
        refused_digest in target for action, target in audits if action == "daemon-config-refused")
    # Truncated JSON: the reload error is visible in heartbeat, still last good.
    path.write_text("{broken", encoding="utf-8")
    assert inst._reload_config() is False
    assert inst.reload_error and inst.config == old and inst.config_generation == 1
    # A valid family-only edit recovers and is applied at tick boundary.
    recovered, _, _ = selfservice.add_family_config(old, "fresh_", steps=9)
    project.save(path, recovered)
    assert inst._reload_config() is True
    assert inst.reload_error == "" and inst.config_generation == 2
    assert project.family_for_name(inst.config, "fresh_run")[0] == "fresh"
    assert any(action == "daemon-config-reload" and "generation=2" in target
               for action, target in audits)


def test_terminal_family_cannot_be_changed_by_hot_reload(wakey_home, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    cfg = project.normalize(_raw(workspace))
    project.save(path, cfg)
    inst = _hot_daemon(path, project.load(path), FakeDocker(), [])
    changed = copy.deepcopy(inst.config)
    changed["families"]["neutral"]["timeout_min"] = 10
    project.save(path, changed)
    assert inst._reload_config() is False
    assert "families.neutral.timeout_min" in inst.reload_error
    assert project.family_for_name(inst.config, "da_test")[0] == "default"


def test_observe_daemon_stops_only_after_persisted_seven_idle_days(wakey_home):
    now = 1_800_000_000.0
    inst = _hot_daemon(Path("unused.json"), project.normalize(_raw(Path("D:/example"))),
                       FakeDocker(), [], now=now)
    # Construct with no file path so no reload is attempted; idle logic remains.
    inst.config_path = None
    inst.state.idle_since = now
    inst.tick()
    assert inst.state.idle_since == now  # still inside the window
    inst.clock = lambda: now + daemon.IDLE_STOP_SECONDS - 1
    inst.tick()
    inst.clock = lambda: now + daemon.IDLE_STOP_SECONDS
    with pytest.raises(daemon.DaemonIdle, match="604800s|fresh observer"):
        inst.tick()
    loaded = inst.state.__class__()
    loaded.load(inst.state.as_dict())
    assert loaded.idle_since is not None and loaded.idle_since <= now


def test_read_daemons_rejects_stale_pid_start_even_when_pid_is_alive(wakey_home, monkeypatch):
    state.write_daemon_heartbeat(
        "p", pid=os.getpid(), pid_start=424242,
        started_at=100.0, last_tick_at=100.0, tick_s=10.0, poll_s=10.0,
        mode="observe", shadow=True, status="running", target="workspace:.",
        id="d-stale", ticks=1, config_sha256="sha", config_generation=1,
        reload_error="", idle_since=None)
    seen = []
    def fake_pid_alive(pid, start=None):
        seen.append((pid, start))
        return False
    monkeypatch.setattr(util, "pid_alive", fake_pid_alive)
    rows = [row for row in state.read_daemons() if row["id"] == "d-stale"]
    assert len(rows) == 1 and rows[0]["pid_alive"] is False
    assert seen == [(os.getpid(), 424242)]
    assert rows[0]["config_generation"] == 1 and rows[0]["config_sha256"] == "sha"


def test_register_and_supersession_and_refusal_are_audited(wakey_home, tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    project.save(workspace / project.FILE_NAME, project.normalize(_raw(workspace)))
    _seed_plugin(state.home(), [
        {"id": "s-a", "cwd": str(workspace)}, {"id": "s-b", "cwd": str(workspace)},
    ], {"p": str(workspace)})
    pinning.register("p", "s-a", cwd=str(workspace))
    pinning.register("p", "s-b", cwd=str(workspace))
    with pytest.raises(pinning.RegistrationError, match="not live"):
        pinning.register("p", "s-intruder", cwd=str(workspace))
    log = (state.home() / "audit.log").read_text(encoding="utf-8")
    lines = log.splitlines()
    assert any("action=register " in line and "session=s-a" in line for line in lines)
    assert any("action=session-superseded " in line and "old=s-a" in line
               and "new=s-b" in line and "session=s-b" in line for line in lines)
    refused = [line for line in lines if "action=register-refused " in line]
    assert len(refused) == 1 and "session=s-intruder" in refused[0] and "not live" in refused[0]


def test_successful_register_is_audited_by_self_service_up(
        wakey_home, tmp_path, monkeypatch):
    workspace, _ = _workspace(tmp_path, wakey_home, monkeypatch)
    stub = RemoteStub((workspace / project.FILE_NAME).read_bytes())
    monkeypatch.setattr(selfservice.remote_mod, "fetch_project_config", stub.fetch_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "upload_project_config", stub.upload_project_config)
    monkeypatch.setattr(selfservice.remote_mod, "audit_agent_call", stub.audit_agent_call)
    monkeypatch.setattr(selfservice.remote_mod, "daemon_status_rows", stub.daemon_status_rows)
    monkeypatch.setattr(selfservice.remote_mod, "start_daemon", stub.start_daemon)
    monkeypatch.setattr(selfservice.health, "assess_home", lambda home: _good_health())
    selfservice.up("p")
    log = (state.home() / "audit.log").read_text(encoding="utf-8")
    assert "action=register " in log and "session=s-live" in log and "project=p" in log


def test_idle_stop_writes_explicit_lifecycle_audit_and_status(
        wakey_home, monkeypatch):
    now = 1_800_000_000.0
    inst = _hot_daemon(Path("unused.json"), project.normalize(_raw(Path("D:/example"))),
                       FakeDocker(), [], now=now)
    inst.config_path = None
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(daemon.guard, "audit", lambda action, target="": calls.append((action, target)))
    def expired():
        raise daemon.DaemonIdle("seven days without project containers")
    inst.tick = expired
    assert inst.run() == 0
    assert any(action == "daemon-idle-stop" and "project=p" in target for action, target in calls)
    assert any(action == "daemon-stop" and "idle_stopped" in target for action, target in calls)
    row = next(item for item in state.read_daemons() if item.get("id") == "d-hot")
    assert row["status"] == "idle_stopped" and row["config_generation"] == 0


def test_new_family_with_widened_limits_or_existing_family_limit_change_is_blocked():
    before = project.normalize(_raw(Path("D:/example")))
    unsafe = copy.deepcopy(before)
    unsafe["families"]["x"] = {
        "timeout_min": 10080, "output_gb": 5.0, "max_concurrent": 2,
        "progress_check_at": 0.0, "checkpoint_at": 0.0,
    }
    assert "families.x" in configchange.blocked_changes(before, unsafe)
    bad_image = copy.deepcopy(before)
    bad_image["families"]["x"] = {
        "timeout_min": 60, "output_gb": 5.0, "max_concurrent": 1,
        "progress_check_at": 0.0, "checkpoint_at": 0.0, "image": "something-new",
    }
    assert "families.x" in configchange.blocked_changes(before, bad_image)
    # An existing family's progress metadata is tunable; its limits are not.
    progress = copy.deepcopy(before)
    progress["families"]["neutral"]["progress_check_at"] = 0.1
    progress["families"]["neutral"]["checkpoint_at"] = 0.1
    assert configchange.blocked_changes(before, progress) == []
    limited = copy.deepcopy(before)
    limited["families"]["neutral"]["output_gb"] = 50.0
    assert configchange.blocked_changes(before, limited) == ["families.neutral.output_gb"]


def test_new_match_may_only_target_a_family_added_by_the_same_change():
    before = project.normalize(_raw(Path("D:/example")))
    # Mapping a new prefix to an operator-owned large allocation is forbidden,
    # even though the family_match entry itself looks like a harmless addition.
    hijack = copy.deepcopy(before)
    hijack["family_match"].insert(0, {"pattern": "^job_", "family": "neutral"})
    assert configchange.blocked_changes(before, project.normalize(hijack)) == ["family_match"]
    change_default = copy.deepcopy(before)
    change_default["default_family"] = "neutral"
    assert "default_family" in configchange.blocked_changes(before, project.normalize(change_default))
    # A new self-service family and its first rule are the supported change.
    allowed = copy.deepcopy(before)
    allowed["families"]["newjob"] = {
        "timeout_min": 60, "output_gb": 5.0, "max_concurrent": 1,
        "progress_check_at": 0.0, "checkpoint_at": 0.0,
    }
    allowed["family_match"].insert(0, {"pattern": "^newjob_", "family": "newjob"})
    assert configchange.blocked_changes(before, project.normalize(allowed)) == []
    # The CLI helper likewise never silently reuses a colliding operator family.
    with pytest.raises(selfservice.FamilyError, match="already exists"):
        selfservice.add_family_config(before, "neutral_", steps=10)


def test_reload_preserves_explicit_operator_poll_override(wakey_home, tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    cfg = project.normalize(_raw(workspace))
    project.save(path, cfg)
    docker = FakeDocker()
    emitted: list[dict] = []
    inst = _hot_daemon(path, project.load(path), docker, emitted, poll=37)
    monkeypatch.setattr(daemon.guard, "audit", lambda action, target="": None)
    assert inst.poll == 37 and inst.monitor.config["poll"] == 37
    updated, _, _ = selfservice.add_family_config(inst.config, "trainer_", steps=100)
    project.save(path, updated)
    assert inst._reload_config() is True
    assert inst.poll == 37 and inst.monitor.config["poll"] == 37
    assert inst.config_generation == 2 and inst.reload_error == ""


def test_remote_observe_argv_and_config_fetch_preserves_exact_bytes(monkeypatch):
    args = remote.daemon_args("d1", project="p", shadow=False, mode="observe")
    assert args == ["daemon", "run", "--project", "p", "--id", "d1", "--mode", "observe"]
    assert "--shadow" not in args
    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/data/michael/wakeywakey"})
    seen = []
    raw = b'{"project":"p", "family_match":[]}\r\n'
    def present(spec, script, *, data=None, timeout=120.0):
        seen.append((script, data))
        return CompletedProcess(["ssh"], 0, stdout=raw, stderr=b"")
    monkeypatch.setattr(remote, "ssh_shell", present)
    assert remote.fetch_project_config("lab", "p") == raw
    assert seen and seen[0][1] == b""  # binary transport, no newline translation
    monkeypatch.setattr(remote, "ssh_shell", lambda *a, **k: CompletedProcess(["ssh"], 44, b"", b""))
    assert remote.fetch_project_config("lab", "p") is None


def test_remote_agent_audit_sanitizes_fields_and_requires_success(monkeypatch):
    monkeypatch.setattr(remote, "get", lambda name: {
        "name": name, "dir": "/data/michael/wakeywakey"})
    scripts = []
    def fake(spec, script, *, timeout=120.0):
        scripts.append(script)
        return CompletedProcess(["ssh"], 0, stdout="", stderr="")
    monkeypatch.setattr(remote, "ssh_shell", fake)
    remote.audit_agent_call("lab", "up", "p; touch bad", "s x\nforged")
    assert scripts and "action=up target=project:p__touch_bad" in scripts[0]
    assert "session=s_x_forged" in scripts[0] and "/data/michael/wakeywakey/audit.log" in scripts[0]
    monkeypatch.setattr(remote, "ssh_shell", lambda *a, **k: CompletedProcess(["ssh"], 1, "", "denied"))
    with pytest.raises(remote.RemoteError, match="audit append failed"):
        remote.audit_agent_call("lab", "up", "p", "s")


def test_self_service_docs_use_observe_init_and_have_operator_command():
    docs = (Path(__file__).resolve().parents[1] / "docs" / "self-service.md").read_text(
        encoding="utf-8")
    # The generated config is exercised through the real CLI in
    # tests/test_project.py.  The docs must point self-service at that command
    # instead of keeping a hand-written launcher-shaped JSON template.
    assert "wakey project init --observe --project myproj --container-prefix myproj_" in docs
    assert "wakey project validate .\\wakey.project.json" in docs
    assert "do not hand-write it" in docs
    assert "**Only the operator widens rights.**" in docs
    assert "wakey.exe' project widen 'D:\\workspace\\PROJECT\\wakey.project.json'" in docs
    assert "Paste-ready global rule text for `~/.dsh/rules/wakey.md`" in docs


def test_project_widen_cli_is_operator_command_and_requires_submit_in_local_file(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)  # an ordinary operator shell
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    project.save(path, project.normalize(_raw(workspace)))  # default submit=true
    calls: list[tuple[str, str, bytes, float]] = []

    def fake_widen(remote_name, name, data, *, wait_s):
        calls.append((remote_name, name, data, wait_s))
        return {"stopped": ["observer-old"], "upload": {
            "path": "/lab/state/projects/p.json",
            "sha256": hashlib.sha256(data).hexdigest()}}

    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/data/michael/wakeywakey"})
    monkeypatch.setattr(remote, "project_config_command", lambda *a: "DISPLAY-ONLY")
    monkeypatch.setattr(remote, "widen_project_config", fake_widen)
    code = cli.cmd_project(["widen", str(path)])
    out = capsys.readouterr().out
    assert code == 0
    assert calls and calls[0][1:] == ("p", path.read_bytes(), 30.0)
    assert "old observer(s) stopped: observer-old" in out
    assert "next `wakey up` starts a fresh observer" in out

    calls.clear()
    observe = _observe_raw(workspace)
    project.save(path, project.normalize(observe))
    assert cli.cmd_project(["widen", str(path)]) == 2
    assert "widen needs permissions.submit=true" in capsys.readouterr().err
    assert calls == []


def test_project_widen_cli_refuses_inside_agent_session_before_any_remote_access(
        tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / project.FILE_NAME
    project.save(path, project.normalize(_raw(workspace)))
    monkeypatch.setenv("DSH_SESSION_ID", "session-56742df2-6a00-4c67-bb84-722ee852af95")

    def must_not_connect(*args, **kwargs):
        raise AssertionError("agent-session widen reached the remote layer")

    monkeypatch.setattr(remote, "get", must_not_connect)
    monkeypatch.setattr(remote, "widen_project_config", must_not_connect)
    code = cli.cmd_project(["widen", str(path)])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "DSH_SESSION_ID is set" in captured.err
    assert "ordinary PowerShell" in captured.err
    assert "nothing changed" in captured.err
