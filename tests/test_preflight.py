"""Read-only preflight and the free-card decision, against a fake server shell."""
from __future__ import annotations

import json

import pytest

from wakey import preflight, project


DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "remote": "lab",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "dense_"},
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
               "/data/michael/logicol:/data/logicol"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    },
    "gpus": {"allowed": [0, 1], "min_free_mib": 23000, "free_polls": 2,
             "max_concurrent": 4},
    "families": {"default": {"timeout_min": 60, "output_gb": 5},
                 "smoke": {"timeout_min": 60, "output_gb": 2}},
    "images": {"allow": ["9fc6ed1139f3"]},
    "inputs": ["/data/logicol/data/quest_text_w_id.jsonl"],
    "outputs": ["/data/DenseAnalysis/outputs/tmp/{job}"],
}
WAKEY_DIR = "/data/michael/wakeywakey"


class FakeShell:
    """Answers scripts by substring; records every script it was asked to run."""

    def __init__(self, rules=None):
        self.rules = list(rules or [])
        self.scripts: list[str] = []

    def __call__(self, script):
        self.scripts.append(script)
        for needle, answer in self.rules:
            if needle in script:
                return answer
        return (0, "", "")


def healthy(rules=None):
    """Answers every probe the way a healthy server would; *rules* override."""
    return FakeShell(list(rules or []) + [
        ("test -e", (0, "yes", "")),
        ("ls -d", (0, "3\n", "")),
        ("if [ -e", (0, "writable", "")),
        ("df -Pk", (0, "400000000\n", "")),
        ("docker image inspect", (0, "sha256:0123456789abcdef\n", "")),
        ("compile(open", (0, "", "")),
        ("nvidia-smi --query-gpu=index,uuid", (0,
         "0, GPU-aaaa, 500, 24576\n1, GPU-bbbb, 400, 24576\n", "")),
        ("query-compute-apps", (0, "", "")),
    ])


def config(**patch):
    raw = dict(DENSE)
    raw.update(patch)
    return project.normalize(raw)


# ---------------------------------------------------------------------------
# path mapping
# ---------------------------------------------------------------------------

def test_container_paths_are_read_on_the_host_side():
    shell = healthy()
    config_ = config()
    findings = preflight.check_inputs(shell, config_, ["/data/logicol/data/quest_text_w_id.jsonl"])
    assert findings[0]["ok"] is True
    assert "/data/michael/logicol/data/quest_text_w_id.jsonl" in shell.scripts[0]
    assert "host" in findings[0]["detail"]


def test_a_path_no_mount_covers_fails_before_any_command():
    shell = healthy()
    findings = preflight.check_inputs(shell, config(), ["/data/elsewhere/x.jsonl"])
    assert findings[0]["ok"] is False
    assert "not visible through any mount" in findings[0]["detail"]
    assert shell.scripts == []


def test_relative_paths_resolve_into_the_workdir():
    shell = healthy()
    findings = preflight.check_inputs(shell, config(), ["data/x.jsonl"])
    assert "/data/michael/DenseAnalysis/data/x.jsonl" in shell.scripts[0]
    assert findings[0]["ok"] is True


# ---------------------------------------------------------------------------
# individual checks
# ---------------------------------------------------------------------------

def test_inputs_glob_and_literal():
    shell = healthy([("ls -d", (0, "0\n", "")),
                     ("test -e /data/michael/DenseAnalysis/data", (0, "no", ""))])
    glob_finding = preflight.check_inputs(shell, config(), ["data/*.jsonl"])[0]
    assert glob_finding["ok"] is False and "no file matches" in glob_finding["detail"]
    literal = preflight.check_inputs(shell, config(), ["data/missing.txt"])[0]
    assert literal["ok"] is False and "missing" in literal["detail"]


def test_sidecar_is_required_for_a_literal_npy():
    shell = healthy([("test -e /data/michael/logicol/data/m.json", (0, "no", ""))])
    findings = preflight.check_sidecars(shell, config(), ["/data/logicol/data/m.npy"])
    assert findings[0]["ok"] is False
    assert "missing sidecar" in findings[0]["detail"]
    shell = healthy([("test -e /data/michael/logicol/data/m.json", (0, "yes", ""))])
    assert preflight.check_sidecars(shell, config(), ["/data/logicol/data/m.npy"])[0]["ok"] is True


def test_an_output_that_exists_is_refused():
    shell = healthy([("if [ -e", (0, "exists", ""))])
    finding = preflight.check_outputs(shell, config(), "p311",
                                      ["/data/DenseAnalysis/outputs/tmp/{job}"])[0]
    assert finding["ok"] is False and "already exists" in finding["detail"]
    shell = healthy([("if [ -e", (0, "readonly", ""))])
    finding = preflight.check_outputs(shell, config(), "p311",
                                      ["/data/DenseAnalysis/outputs/tmp/{job}"])[0]
    assert finding["ok"] is False and "not writable" in finding["detail"]


def test_disk_uses_the_host_path_of_the_workdir():
    shell = healthy()
    findings = preflight.check_disk(shell, config())
    assert "/data/michael/DenseAnalysis" in shell.scripts[0]
    assert findings[0]["ok"] is True
    assert "381.5 GB free" in findings[0]["detail"]


def test_missing_image_and_an_image_outside_the_allow_list():
    shell = healthy([("docker image inspect", (1, "", "Error: No such image"))])
    finding = preflight.check_image(shell, config(), "9fc6ed1139f3")[0]
    assert finding["ok"] is False and "not on the server" in finding["detail"]
    finding = preflight.check_image(shell, config(), "colbert-quest:v6")[0]
    assert finding["ok"] is False and "images.allow" in finding["detail"]


def test_command_syntax_is_checked_without_running_it():
    shell = healthy()
    findings = preflight.check_command(shell, config(), ["python", "scripts/p311.py", "--device", "cpu"])
    assert findings[0]["ok"] is True
    assert "/data/michael/DenseAnalysis/scripts/p311.py" in shell.scripts[0]
    assert "compile(open" in shell.scripts[0]
    assert not any("python3 scripts" in script for script in shell.scripts)
    shell = healthy([("compile(open", (1, "", "SyntaxError: invalid syntax"))])
    assert preflight.check_command(shell, config(), ["python", "scripts/p311.py"])[0]["ok"] is False
    shell = healthy([("bash -n", (1, "", "syntax error near unexpected token"))])
    assert preflight.check_command(shell, config(), ["bash", "scripts/x.sh"])[0]["ok"] is False


def test_a_command_without_a_script_is_marked_unchecked():
    shell = healthy()
    findings = preflight.check_command(shell, config(), ["python", "-c", "print(1)"])
    assert findings[0]["ok"] is True
    assert "unchecked_command" in findings[0]["detail"]


def test_a_command_script_outside_the_mounts_fails():
    shell = healthy()
    findings = preflight.check_command(shell, config(), ["python", "/data/elsewhere/x.py"])
    assert findings[0]["ok"] is False
    assert "not visible" in findings[0]["detail"]


def test_env_keys_must_be_allow_listed():
    config_ = config(env={"HF_HOME": "/data/hf"}, env_whitelist=["HF_HOME"])
    assert preflight.check_env(config_, {"HF_HOME": "/data/hf"})[0]["ok"] is True
    assert preflight.check_env(config_, {"HF_HOME": "/data/hf", "AWS_KEY": "x"})[0]["ok"] is False


# ---------------------------------------------------------------------------
# GPUs
# ---------------------------------------------------------------------------

def test_gpu_state_reads_cards_and_processes():
    shell = healthy([("query-compute-apps", (0,
        "GPU-aaaa, 111, python3, 20000\nGPU-cccc, 222, other, 100\n", ""))])
    cards = preflight.gpu_state(shell)
    assert [card["index"] for card in cards] == [0, 1]
    assert cards[0]["procs"] == [{"pid": "111", "name": "python3", "used_mib": 20000}]
    assert cards[1]["procs"] == []


def test_gpu_decision_free_busy_low_memory_and_cpu_only():
    config_ = config(gpus={"allowed": [0, 1, 2], "min_free_mib": 20000})
    cards = [
        {"index": 0, "uuid": "GPU-aaaa", "used_mib": 1000, "total_mib": 24576, "procs": []},
        {"index": 1, "uuid": "GPU-bbbb", "used_mib": 1000, "total_mib": 24576,
         "procs": [{"pid": "9", "name": "python", "used_mib": 23000}]},
        {"index": 2, "uuid": "GPU-cccc", "used_mib": 20000, "total_mib": 24576, "procs": []},
    ]
    decision = preflight.gpu_decision(config_, cards)
    assert decision["free"] == [0]
    assert decision["verdict"].startswith("wait: [0, 1, 2] not free")
    assert "busy: [1]" in decision["verdict"]
    assert "memory below min_free_mib: [2]" in decision["verdict"]
    cpu = preflight.gpu_decision(config_, cards, [])
    assert cpu["verdict"] == "cpu-only: no GPU requested"
    assert cpu["wanted"] == []
    no_cards = preflight.gpu_decision(config(gpus={"allowed": []}), cards)
    assert no_cards["wanted"] == [] and no_cards["eligible"] == []
    assert no_cards["verdict"] == "cpu-only: gpus.allowed is none"
    refused = preflight.gpu_decision(config(gpus={"allowed": []}), cards, [0])
    assert refused["verdict"].startswith("refused: gpus [0]")
    assert "allowed" in refused["verdict"]
    outside = preflight.gpu_decision(config_, cards, [7])
    assert outside["verdict"].startswith("refused: gpus [7]")


# ---------------------------------------------------------------------------
# the whole preflight
# ---------------------------------------------------------------------------

def test_run_builds_the_argv_and_reads_nothing_else():
    shell = healthy()
    result = preflight.run(shell, config(), ["python", "scripts/p311_colbert_smoke.py"], "p311",
                           gpus=[0, 1], wakey_dir=WAKEY_DIR, family="smoke")
    assert result["ok"] is True
    assert result["unchecked_command"] is False
    assert result["family"] == "smoke" and result["timeout_min"] == 60
    argv = result["argv"]
    assert argv[:3] == ["run", "-d", "--name"]
    assert "dense_p311" in argv
    assert '"device=0,1"' in argv
    assert "-v" in argv and "/data/michael/logicol:/data/logicol:ro" in argv
    assert argv[-3:] == ["9fc6ed1139f3", "python", "scripts/p311_colbert_smoke.py"]
    # family "smoke" always carries the approved test caps and cwd (AGENTS 6.4)
    assert argv[argv.index("--cpus") + 1] == "1"
    assert argv[argv.index("--memory") + 1] == "512m"
    assert argv[argv.index("-w") + 1] == "/tmp"
    forbidden = ("docker run", "mkdir", " rm ", "rm -", "docker rm", "docker stop", "nvidia-smi -r")
    for script in shell.scripts:
        assert not any(token in script for token in forbidden), script


def test_run_fails_when_a_check_fails_and_never_builds_argv():
    shell = healthy([("test -e /data/michael/logicol/data/quest_text_w_id.jsonl", (0, "no", ""))])
    result = preflight.run(shell, config(), ["python", "scripts/x.py"], "p311",
                           gpus=[], wakey_dir=WAKEY_DIR)
    assert result["ok"] is False
    assert any(not check["ok"] for check in result["checks"])
    assert result["gpus"]["verdict"] == "cpu-only: no GPU requested"


def test_run_refuses_mounts_that_expose_the_wakey_dir():
    config_ = config()
    result = preflight.run(healthy(), config_, ["python", "x.py"], "p311", gpus=[],
                           wakey_dir="/data/michael/DenseAnalysis/wakey")
    assert result["ok"] is False
    assert result["argv"] == []
    assert any("data_root as a whole" in check["detail"] or "wakey dir" in check["detail"]
               for check in result["checks"])


# ---------------------------------------------------------------------------
# the CLI
# ---------------------------------------------------------------------------

def _fake_remote(monkeypatch, shell):
    from wakey import cli, remote as remote_mod

    monkeypatch.setattr(remote_mod, "get", lambda name: {
        "name": name, "dir": WAKEY_DIR, "owner": "michael", "python": "python3",
        "pyz": WAKEY_DIR + "/wakey.pyz"})
    monkeypatch.setattr(cli, "_project_shell", lambda record: shell)


def test_submit_dry_run_prints_the_argv_and_never_writes_state(tmp_path, monkeypatch, capsys):
    from wakey import cli, state

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    shell = healthy()
    _fake_remote(monkeypatch, shell)
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "scripts/p311_colbert_smoke.py", "--help"]), encoding="utf-8")
    code = cli.main(["submit", "--dry-run", "--project-file", str(path), "--cmd-file", str(cmd),
                     "--cpu-only", "--name", "smoke1", "--family", "smoke"])
    out = capsys.readouterr().out
    assert code == 0
    assert "mode: dry run" in out
    assert "docker argv (not run):" in out
    assert "dense_smoke1" in out
    assert "family: smoke" in out
    assert "plan:" in out
    assert "--gpus" not in out
    assert "submit: preflight passed" in out
    assert not state.jobs_dir().exists() or not list(state.jobs_dir().iterdir())


def test_the_smoke_argv_shown_by_the_dry_run_carries_the_approved_caps(
        tmp_path, monkeypatch, capsys):
    """AGENTS 6.4 and the phase-3b design: smoke runs with the fixed test caps.

    The daemon enforces ``--cpus 1 --memory 512m -w /tmp`` in ``_launch``; the dry
    run has to show the same argv, or the command a user approves is not the
    command docker receives.  A real family keeps the project defaults: no cap is
    invented for it.
    """
    from wakey import cli, project

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    _fake_remote(monkeypatch, healthy())
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "x.py"]), encoding="utf-8")
    code = cli.main(["submit", "--dry-run", "--project-file", str(path),
                     "--cmd-file", str(cmd), "--cpu-only", "--name", "smoke1",
                     "--family", "smoke"])
    out = capsys.readouterr().out
    assert code == 0
    assert "--cpus 1" in out
    assert "--memory 512m" in out
    assert "-w /tmp" in out
    code = cli.main(["submit", "--dry-run", "--project-file", str(path),
                     "--cmd-file", str(cmd), "--cpu-only", "--name", "job1",
                     "--family", "default"])
    out = capsys.readouterr().out
    assert code == 0
    assert "--cpus" not in out
    assert "-w /tmp" not in out


def test_submit_live_gpu_refused_without_a_plan(tmp_path, monkeypatch, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "x.py"]), encoding="utf-8")
    code = cli.main(["submit", "--project-file", str(path), "--cmd-file", str(cmd)])
    assert code == 3
    assert "has no approved plan" in capsys.readouterr().err


def test_submit_exits_one_on_a_failed_check(tmp_path, monkeypatch, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    _fake_remote(monkeypatch, healthy([("docker image inspect", (1, "", "no such image"))]))
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(["python", "x.py"]), encoding="utf-8")
    code = cli.main(["submit", "--dry-run", "--project-file", str(path), "--cmd-file", str(cmd),
                     "--cpu-only"])
    out = capsys.readouterr().out
    assert code == 1
    assert "submit: preflight FAILED" in out
