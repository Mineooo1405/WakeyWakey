"""S3 remote transport and install, against a fake ssh that runs locally.

The fake replaces :func:`wakey.remote.ssh_shell` / ``ssh_exec``: shell scripts
are recognised by markers (the remote dir is a real local directory, so the
upload and trash moves touch the filesystem), while ``wakey <args>`` runs the
real CLI against the fake remote's state directory.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from wakey import guard, remote, remote_install

_REAL_SSH_SHELL = remote.ssh_shell


def cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class FakeSsh:
    def __init__(self, root: Path, *, reachable: bool = True, python: str = "3.12",
                 writable: bool = True):
        self.dir = root / "remote"
        self.home = self.dir / "state"
        self.reachable = reachable
        self.python = python
        self.writable = writable
        self.shell_calls: list[str] = []
        self.exec_calls: list[list[str]] = []
        self.smoke_calls: list[str] = []

    # -- shell scripts ------------------------------------------------------
    def ssh_shell(self, spec, script, *, data=None, timeout=120.0):
        self.shell_calls.append(script)
        if not self.reachable:
            return cp(255, "", "ssh: connect to host: Connection refused")
        text = script.strip()
        if text.startswith(remote.UMASK):
            text = text[len(remote.UMASK):].strip()
        if text.startswith("if [ -e") and "clear-stop" in text:
            self._clear_stop()
            marker = "fi; "
            index = text.find(marker)
            if index >= 0:
                text = text[index + len(marker):].strip()
        if text == "true":
            return cp(0)
        if text == "id -un":
            return cp(0, "michael\n")
        if text.startswith("stat -c "):
            return cp(0, "700 michael dir\n600 michael audit.log\n"
                          "700 michael state\n600 michael wakey.pyz\n")
        if text.startswith("sha256sum "):
            import hashlib
            raw = text.split(None, 1)[1].strip().strip("'\"")
            target = Path(raw)
            if not target.exists():
                return cp(1, "", "sha256sum: no such file")
            return cp(0, hashlib.sha256(target.read_bytes()).hexdigest() + "  " + raw + "\n")
        if "for f in" in text and "touch" in text:
            self.dir.mkdir(parents=True, exist_ok=True)
            trash = self.dir / ".trash" / "1"
            trash.mkdir(parents=True, exist_ok=True)
            (self.dir / "STOP").touch()
            for name in ("wakey.pyz", "state"):
                src = self.dir / name
                if src.exists():
                    src.replace(trash / name)
            return cp(0)
        if "import sys" in text:
            return cp(0, self.python + "\n")
        if text.startswith("if [ -w"):
            chosen = str(self.dir) if self.writable else str(self.dir.parent / "home-wakeywakey")
            return cp(0, chosen + "\n")
        if "cat >" in text:
            self.dir.mkdir(parents=True, exist_ok=True)
            found = re.search(r"cat > '([^']+)'", text) or re.search(r"cat > (\S+)", text)
            raw = found.group(1) if found else str(self.dir / "wakey.pyz")
            tmp = Path(raw)
            target = Path(raw[:-4]) if raw.endswith(".tmp") else Path(raw)
            tmp.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                (self.dir / ".trash").mkdir(exist_ok=True)
                n = 1
                while (self.dir / ".trash" / f"{target.name}.{n}").exists():
                    n += 1
                target.replace(self.dir / ".trash" / f"{target.name}.{n}")
            tmp.write_bytes(data or b"")
            tmp.replace(target)
            return cp(0)
        if "mkdir -p" in text:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / ".trash").mkdir(exist_ok=True)
            (self.dir / "state").mkdir(exist_ok=True)
            return cp(0)
        if text.startswith("if [ -f"):
            pyz = self.dir / "wakey.pyz"
            if pyz.exists():
                (self.dir / ".trash").mkdir(exist_ok=True)
                pyz.replace(self.dir / ".trash" / "wakey.pyz.moved")
            return cp(0)
        if text.startswith("test -f"):
            exists = (self.dir / "wakey.pyz").exists()
            return cp(0 if exists else 1)
        return cp(0)

    def _clear_stop(self) -> None:
        stop = self.dir / "STOP"
        if stop.exists():
            trash = self.dir / ".trash"
            trash.mkdir(parents=True, exist_ok=True)
            stop.replace(trash / "STOP.moved")

    # -- wakey commands -----------------------------------------------------
    def ssh_exec(self, spec, args, *, timeout=120.0):
        self.exec_calls.append(list(args))
        env = dict(os.environ)
        env["WAKEY_HOME"] = str(self.home)
        env["PYTHONPATH"] = str(remote.REPO_ROOT / "src")
        proc = subprocess.run([sys.executable, "-m", "wakey", *args],
                              capture_output=True, text=True, env=env, timeout=timeout)
        return proc


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    f = FakeSsh(tmp_path)
    monkeypatch.setattr(remote, "ssh_shell", f.ssh_shell)
    monkeypatch.setattr(remote, "ssh_exec", f.ssh_exec)
    monkeypatch.setenv(remote.ENV_REMOTES_FILE, str(tmp_path / "remotes.json"))

    def smoke_stub(spec, *, session="", timeout=90.0, log=print):
        f.smoke_calls.append(session)
        return {"job_id": "j-smoke", "event": {"type": "finished", "job": "j-smoke"}}
    monkeypatch.setattr(remote, "smoke", smoke_stub)
    return f


@pytest.fixture()
def fake_pyz(tmp_path, monkeypatch):
    path = tmp_path / "wakey.pyz"
    path.write_bytes(b"PK-fake-zipapp")
    monkeypatch.setattr(remote, "build_pyz", lambda: path)
    return path


def test_parse_host_variants():
    assert remote.parse_host("lab") == {"ssh": "lab", "port": None}
    assert remote.parse_host("michael@lab") == {"ssh": "michael@lab", "port": None}
    assert remote.parse_host("michael@lab:2222") == {"ssh": "michael@lab", "port": 2222}
    assert remote.parse_host("lab:22") == {"ssh": "lab", "port": 22}
    with pytest.raises(remote.RemoteError):
        remote.parse_host("lab:notaport")
    with pytest.raises(remote.RemoteError):
        remote.parse_host("")


def test_remotes_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv(remote.ENV_REMOTES_FILE, str(tmp_path / "remotes.json"))
    assert remote.load_remotes() == {}
    record = {"name": "lab", "ssh": "lab", "port": None, "dir": "/d",
              "pyz": "/d/wakey.pyz", "home": "/d/state", "python": "python3"}
    remote.add_remote(None, record)
    assert remote.load_remotes()["lab"]["dir"] == "/d"
    remote.remove_remote(None, "lab")
    assert remote.load_remotes() == {}
    with pytest.raises(remote.RemoteError):
        remote.get("missing")


def test_install_dry_run_changes_nothing(fake, fake_pyz, capsys):
    code = remote_install.install("lab", dry_run=True)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "remote dir:" in out
    assert "upload:" in out
    assert "smoke command:" in out
    assert "dry-run: nothing was changed" in out
    assert not (Path(remote.remotes_file())).exists()
    assert not fake.dir.exists()
    assert fake_pyz.exists()
    assert fake.exec_calls == []  # no job, no stream on the server


def test_install_happy_path(fake, fake_pyz, capsys):
    code = remote_install.install("lab", dry_run=False)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "install complete" in out
    assert (fake.dir / "wakey.pyz").read_bytes() == b"PK-fake-zipapp"
    saved = json.loads(Path(remote.remotes_file()).read_text(encoding="utf-8"))["remotes"]
    rec = saved["lab"]
    assert rec["ssh"] == "lab" and rec["dir"] == str(fake.dir)
    assert rec["home"] == fake.dir.as_posix() + "/state"
    assert rec["pyz"] == fake.dir.as_posix() + "/wakey.pyz"
    assert len(fake.smoke_calls) == 1


def test_install_upload_only_skips_smoke_and_config(fake, fake_pyz, capsys):
    remote.add_remote(None, {"name": "lab", "ssh": "lab", "port": None,
                             "dir": str(fake.dir), "pyz": str(fake.dir / "wakey.pyz"),
                             "home": str(fake.dir / "state"), "python": "python3",
                             "added_at": "2026-01-01T00:00:00"})
    before = Path(remote.remotes_file()).read_text(encoding="utf-8")
    code = remote_install.install("lab", dry_run=False, upload_only=True)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "--upload-only leaves the local remote config untouched" in out
    assert "--upload-only runs no smoke job" in out
    assert "upload complete" in out
    assert (fake.dir / "wakey.pyz").read_bytes() == b"PK-fake-zipapp"
    assert fake.smoke_calls == []
    assert Path(remote.remotes_file()).read_text(encoding="utf-8") == before


def test_install_stops_when_ssh_unreachable(fake, fake_pyz, tmp_path):
    fake.reachable = False
    code = remote_install.install("lab", dry_run=False)
    assert code == 1
    assert not (tmp_path / "remotes.json").exists()


def test_install_stops_on_old_python(fake, fake_pyz):
    fake.python = "3.9"
    code = remote_install.install("lab", dry_run=False)
    assert code == 1
    assert fake.dir.exists() is False


def test_install_replaces_pyz_through_trash(fake, fake_pyz):
    fake.dir.mkdir(parents=True)
    (fake.dir / "wakey.pyz").write_bytes(b"old-zipapp")
    code = remote_install.install("lab", dry_run=False)
    assert code == 0
    trash = list((fake.dir / ".trash").iterdir())
    assert any(p.name.startswith("wakey.pyz.") for p in trash)
    assert (fake.dir / "wakey.pyz").read_bytes() == b"PK-fake-zipapp"


def test_uninstall_moves_pyz_and_removes_record(fake, fake_pyz):
    assert remote_install.install("lab", dry_run=False) == 0
    code = remote_install.uninstall("lab", dry_run=False)
    assert code == 0
    assert remote.load_remotes() == {}
    assert not (fake.dir / "wakey.pyz").exists()
    assert (fake.dir / "STOP").exists()
    moved = list((fake.dir / ".trash").rglob("wakey.pyz"))
    assert moved, "pyz should be in .trash/<ts>/"


def test_uninstall_dry_run_leaves_everything(fake, fake_pyz):
    assert remote_install.install("lab", dry_run=False) == 0
    code = remote_install.uninstall("lab", dry_run=True)
    assert code == 0
    assert "lab" in remote.load_remotes()
    assert (fake.dir / "wakey.pyz").exists()


def _add_lab(fake):
    remote.add_remote(None, {"name": "lab", "ssh": "lab", "port": None,
                             "dir": str(fake.dir), "pyz": str(fake.dir / "wakey.pyz"),
                             "home": str(fake.home), "python": "python3"})


def test_remote_run_passes_session_and_command(fake, monkeypatch):
    _add_lab(fake)
    monkeypatch.setenv("DSH_SESSION_ID", "sess-42")
    calls = []

    def exec_stub(spec, args, *, timeout=120.0):
        calls.append(list(args))
        return cp(0, "job: j-remote-1\n")
    monkeypatch.setattr(remote, "ssh_exec", exec_stub)
    info = remote.run_command("lab", ["python3", "-c", "print(1)"], job_name="probe")
    assert info["job_id"] == "j-remote-1"
    assert info["remote"] == "lab"
    assert calls[0][-4:] == ["--", "python3", "-c", "print(1)"]
    assert "sess-42" in calls[0]


def test_run_command_argv(fake, monkeypatch):
    _add_lab(fake)
    calls = []
    monkeypatch.setattr(remote, "ssh_exec",
                        lambda spec, args, *, timeout=120.0: (calls.append(list(args)) or cp(0, "job: j2\n")))
    monkeypatch.setenv("DSH_SESSION_ID", "sess-7")
    remote.run_command("lab", ["python", "x.py"], job_name="probe", cwd="/tmp")
    assert calls[0][:4] == ["run", "--name", "probe", "--session"]
    assert "sess-7" in calls[0]
    assert calls[0][-3:] == ["--", "python", "x.py"]
    assert "--cwd" in calls[0]


def test_run_command_forwards_test_flag(fake, monkeypatch):
    _add_lab(fake)
    calls: list[list[str]] = []
    monkeypatch.setattr(remote, "ssh_exec",
                        lambda spec, args, *, timeout=120.0: (calls.append(list(args)) or cp(0, "job: j3\n")))
    remote.run_command("lab", ["true"], test=True)
    assert "--test" in calls[0]
    assert calls[0].index("--test") < calls[0].index("--")


def test_watch_command_argv(fake, monkeypatch):
    _add_lab(fake)
    calls = []
    monkeypatch.setattr(remote, "ssh_exec",
                        lambda spec, args, *, timeout=120.0: (calls.append(list(args)) or cp(0, "job: j3\n")))
    monkeypatch.setenv("DSH_SESSION_ID", "sess-9")
    server_args = remote.watch_server_args("trainer", "w")
    remote.watch_command("lab", server_args)
    assert calls[0][:3] == ["watch", "--container", "trainer"]
    assert "--name" in calls[0]
    assert "sess-9" in calls[0]


def test_run_args_and_stream_once_args_are_the_pyz_argv():
    assert remote.run_args(["sleep", "1"], job_name="j", cwd="/tmp", test=True,
                           session="s") == ["run", "--name", "j", "--test",
                                            "--session", "s", "--cwd", "/tmp", "--",
                                            "sleep", "1"]
    assert remote.stream_once_args(4) == ["stream", "--once", "--after", "4",
                                          "--client-host", remote.CLIENT_HOST]


def test_run_args_carries_expect_before_the_separator():
    assert remote.run_args(["true"], expect=["out/*.json", "ckpt/*"]) == [
        "run", "--expect", "out/*.json", "--expect", "ckpt/*", "--", "true"]


def test_run_command_forwards_expect(fake, monkeypatch):
    _add_lab(fake)
    calls: list[list[str]] = []
    monkeypatch.setattr(remote, "ssh_exec",
                        lambda spec, args, *, timeout=120.0: (
                            calls.append(list(args)) or cp(0, "job: j4\n")))
    remote.run_command("lab", ["true"], expect=["out/*.json"])
    assert "--expect" in calls[0]
    assert calls[0].index("--expect") < calls[0].index("--")


def test_read_cmd_file_json_and_lines(tmp_path):
    as_json = tmp_path / "cmd.json"
    as_json.write_text('["python3", "-c", "print(1)"]', encoding="utf-8")
    assert remote.read_cmd_file(as_json) == ["python3", "-c", "print(1)"]
    as_lines = tmp_path / "cmd.txt"
    as_lines.write_text("# comment\n\npython3\n-c\nprint(2)\n", encoding="utf-8")
    assert remote.read_cmd_file(as_lines) == ["python3", "-c", "print(2)"]
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(remote.RemoteError):
        remote.read_cmd_file(empty)


def test_stream_argv_options():
    spec = {"ssh": "lab", "port": 2222, "dir": "/d", "home": "/d/state",
            "pyz": "/d/wakey.pyz", "python": "python3"}
    argv = remote.stream_argv(spec, 7, keepalive=15.0)
    assert argv[0] == "ssh"
    assert "-p" in argv and "2222" in argv
    assert "BatchMode=yes" in argv
    joined = " ".join(argv)
    assert "stream --after 7 --keepalive 15" in joined
    assert "WAKEY_HOME=/d/state" in joined


def test_smoke_args_are_cpu_only():
    spec = {"ssh": "lab", "python": "python3", "dir": "/d", "home": "/d/state",
            "pyz": "/d/wakey.pyz"}
    args = remote.smoke_args(spec, "sess", "smoke-123")
    assert args[:2] == ["run", "--name"]
    assert "--session" in args and "sess" in args
    assert args[-2] == "-c" and "process_time" in args[-1]
    assert "docker" not in " ".join(args)


def test_uninstall_script_uses_one_timestamp():
    script = remote._uninstall_script("/data/michael/wakeywakey")
    assert script.count("$(date +%s)") == 1, "mkdir and mv must use the same trash dir"
    assert "touch /data/michael/wakeywakey/STOP" in script
    assert "rm " not in script


def _add_lab(fake):
    remote.add_remote(None, {"name": "lab", "ssh": "lab", "port": None,
                             "dir": str(fake.dir), "home": str(fake.home),
                             "pyz": str(fake.dir / "wakey.pyz"), "python": "python3",
                             "owner": "michael"})


def test_project_config_upload_moves_the_old_file_and_verifies(fake):
    _add_lab(fake)
    projects = fake.dir / "state" / "projects"
    projects.mkdir(parents=True)
    (projects / "dense.json").write_text('{"old": true}', encoding="utf-8")
    data = b'{"version": 2, "project": "dense"}\n'

    result = remote.upload_project_config("lab", "dense", data)

    assert result["path"].endswith("state/projects/dense.json")
    assert (projects / "dense.json").read_bytes() == data
    assert result["sha256"] == remote.sha256_bytes(data)
    trashed = list((fake.dir / ".trash").glob("dense.json.*"))
    assert [path.read_text(encoding="utf-8") for path in trashed] == ['{"old": true}']
    script = fake.shell_calls[-1] if fake.shell_calls else ""
    assert "action=project-config" in " ".join(fake.shell_calls)
    assert script  # the sha256sum check ran


def test_project_config_command_shows_the_audit_line_and_umask(fake):
    _add_lab(fake)
    spec = remote.get("lab")
    command = remote.project_config_command(spec, str(fake.dir), "dense")
    assert command.startswith("cat <local> | ")
    assert "'umask 077; mkdir -p" in command
    assert "action=project-config" in command
    assert "cat > " in command and "mv " in command


# -- S4b: umask, STOP clear, permissions, client host -----------------------

def _spec(fake):
    return {"ssh": "lab", "port": None, "dir": str(fake.dir), "home": str(fake.home),
            "pyz": str(fake.dir / "wakey.pyz"), "python": "python3", "owner": "michael"}


def test_remote_command_forwards_the_laptop_session_for_audit(fake, fake_pyz, monkeypatch):
    spec = _spec(fake)
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    assert "DSH_SESSION_ID" not in remote.remote_command(spec, ["queue", "list"])
    monkeypatch.setenv("DSH_SESSION_ID", "session-abc")
    command = remote.remote_command(spec, ["queue", "list"])
    assert "DSH_SESSION_ID=session-abc" in command


def test_every_shell_command_starts_with_umask(fake, fake_pyz, monkeypatch):
    assert remote_install.install("lab", dry_run=False) == 0
    spec = _spec(fake)
    assert remote.remote_command(spec, ["run"]).startswith(remote.UMASK)
    upload = remote.upload_command(spec, str(fake.dir))
    assert "'umask 077; if [ -e" in upload
    uninstall = remote.uninstall_command(spec)
    assert "'umask 077; ts=" in uninstall
    seen: list[list[str]] = []
    monkeypatch.setattr(remote.subprocess, "run", lambda argv, **kw: seen.append(argv) or cp(0))
    monkeypatch.setattr(remote, "ssh_shell", _REAL_SSH_SHELL)
    remote.ssh_shell(spec, "true")
    assert seen[0][-1].startswith(remote.UMASK)


def test_install_clears_leftover_stop_first(fake, fake_pyz):
    fake.dir.mkdir(parents=True)
    (fake.dir / "STOP").touch()
    assert remote_install.install("lab", dry_run=False) == 0
    assert not (fake.dir / "STOP").exists()
    upload = [call for call in fake.shell_calls if "cat >" in call][0]
    assert "action=clear-stop" in upload
    assert upload.index("clear-stop") < upload.index("action=upload")
    moved = list((fake.dir / ".trash").rglob("STOP*"))
    assert moved, "the old STOP must be kept in .trash"


def test_install_checks_permissions(fake, fake_pyz, capsys):
    assert remote_install.install("lab", dry_run=False) == 0
    out = capsys.readouterr().out
    assert any("stat -c" in call for call in fake.shell_calls)
    assert "perms: 700 michael" in out


def test_permissions_refuse_world_readable(monkeypatch):
    def world_readable(spec, script, *, data=None, timeout=120.0):
        return cp(0, "755 michael dir\n644 michael audit.log\n"
                     "700 michael state\n600 michael wakey.pyz\n")
    monkeypatch.setattr(remote, "ssh_shell", world_readable)
    spec = {"ssh": "lab"}
    with pytest.raises(remote.RemoteError, match="unsafe permissions"):
        remote.check_permissions(spec, "/d", "michael")


def test_stream_argv_carries_client_host():
    spec = {"ssh": "lab", "port": None, "dir": "/d", "home": "/d/state",
            "pyz": "/d/wakey.pyz", "python": "python3"}
    joined = " ".join(remote.stream_argv(spec, 3))
    assert "--client-host" in joined and remote.CLIENT_HOST in joined


def test_doctor_remotes_reports_failures(fake, monkeypatch, tmp_path):
    fake.dir.mkdir(parents=True)
    (fake.dir / "wakey.pyz").write_bytes(b"x")
    remote.add_remote(None, {"name": "ok", "ssh": "lab", "port": None,
                             "dir": str(fake.dir), "pyz": str(fake.dir / "wakey.pyz"),
                             "home": str(fake.home), "python": "python3"})
    real_shell = fake.ssh_shell

    def shell(spec, script, *, data=None, timeout=120.0):
        if spec.get("ssh") == "down":
            return cp(255, "", "no route")
        return real_shell(spec, script, data=data, timeout=timeout)
    monkeypatch.setattr(remote, "ssh_shell", shell)
    remote.add_remote(None, {"name": "down", "ssh": "down", "port": None,
                             "dir": "/x", "pyz": "/x/wakey.pyz", "home": "/x/state",
                             "python": "python3"})
    failures = remote_install.doctor_remotes()
    assert any("down" in line for line in failures)
    assert not any("remote ok:" in line for line in failures)


def test_doctor_remotes_reports_orphans_and_stale_pyz(fake, monkeypatch, tmp_path):
    fake.dir.mkdir(parents=True)
    (fake.dir / "wakey.pyz").write_bytes(b"server")
    remote.add_remote(None, {"name": "lab", "ssh": "lab", "port": None,
                             "dir": str(fake.dir), "pyz": str(fake.dir / "wakey.pyz"),
                             "home": str(fake.home), "python": "python3"})
    repo = tmp_path / "repo"
    (repo / "dist").mkdir(parents=True)
    (repo / "dist" / "wakey.pyz").write_bytes(b"local")
    monkeypatch.setattr(remote, "REPO_ROOT", repo)
    monkeypatch.setattr(remote, "python_version", lambda spec, **kw: (3, 10, 0))
    server_sha = "a" * 64

    def shell(spec, script, *, data=None, timeout=120.0):
        if script.startswith("test -f"):
            return cp(0)
        if script.startswith("sha256sum"):
            return cp(0, f"{server_sha}  {fake.dir}/wakey.pyz\n")
        if "events.jsonl" in script:
            return cp(0, "2\n")
        return cp(0)
    monkeypatch.setattr(remote, "ssh_shell", shell)
    lines: list[str] = []
    failures = remote_install.doctor_remotes(log=lines.append)
    assert not failures
    text = "\n".join(lines)
    assert "orphans 2" in text
    assert "WARN server pyz differs" in text

    # same sha, no orphans -> no warning
    local_sha = guard.sha256_bytes((repo / "dist" / "wakey.pyz").read_bytes())

    def shell_ok(spec, script, *, data=None, timeout=120.0):
        if script.startswith("sha256sum"):
            return cp(0, f"{local_sha}  {fake.dir}/wakey.pyz\n")
        if "events.jsonl" in script:
            return cp(0, "0\n")
        return cp(0)
    monkeypatch.setattr(remote, "ssh_shell", shell_ok)
    lines = []
    assert remote_install.doctor_remotes(log=lines.append) == []
    assert "WARN" not in "\n".join(lines)


def test_orphan_probe_counts_only_events_with_neither_session_nor_target(tmp_path):
    """A monitor event carries target, so it must not be counted as an orphan."""
    events = tmp_path / "events.jsonl"
    events.write_text("\n".join([
        json.dumps({"seq": 1, "session": "session-a", "type": "finished"}),
        json.dumps({"seq": 2, "session": "", "type": "monitor",
                    "target": "workspace:D:\\workspace\\CD-QueryPredict"}),
        json.dumps({"seq": 3, "session": "", "type": "smoke"}),
        "not json at all",
        json.dumps({"seq": 4, "target": "da_orchestrator"}),
    ]) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-c", remote_install._ORPHAN_CODE, str(events)],
                          capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == "1"


def test_queue_rows_reads_the_summary_shape(monkeypatch):
    """``queue list --json`` prints a summary object with ``jobs``, not a list."""
    from wakey import remote

    class Proc:
        returncode = 0
        stdout = '{"project": "dense", "counts": {}, "jobs": [{"name": "pn_k4_s1"}]}'
        stderr = ""

    monkeypatch.setattr(remote, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote, "ssh_exec",
                        lambda spec, args, timeout=120: Proc())
    assert remote.queue_rows("lab") == [{"name": "pn_k4_s1"}]


def test_lab_project_inventory_reads_exact_bytes_for_every_json_config(monkeypatch):
    wanted = {"dense": b'{"project":"dense"}\r\n', "mock": b'{"project":"mock"}\n'}
    payload = "".join(
        f"{name}.json\t{base64.b64encode(raw).decode('ascii')}\n"
        for name, raw in wanted.items()).encode("ascii")
    seen: dict = {}

    def fake_shell(record, script, *, data=None, timeout=120.0):
        seen.update(script=script, data=data, timeout=timeout)
        return cp(0, payload, b"")

    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/data/michael/wakeywakey"})
    monkeypatch.setattr(remote, "ssh_shell", fake_shell)
    assert remote.list_project_configs("lab") == wanted
    assert seen["data"] == b""  # byte mode, no newline conversion
    assert "base64 <" in seen["script"] and "for f in" in seen["script"]
    assert "mv " not in seen["script"] and "rm " not in seen["script"]


@pytest.mark.parametrize("stdout,errcode", [(b"not-a-line", 0), (b"", 7)])
def test_lab_project_inventory_fails_closed_on_transport_or_format_error(
        monkeypatch, stdout, errcode):
    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/w`/wakey"})
    monkeypatch.setattr(
        remote, "ssh_shell",
        lambda *args, **kwargs: cp(errcode, stdout, b"permission denied" if errcode else b""))
    with pytest.raises(remote.RemoteError,
                       match="cannot (list project configs|decode lab project config)|unexpected project config inventory"):
        remote.list_project_configs("lab")


def test_lab_container_names_include_stopped_and_ignore_blank_lines(monkeypatch):
    monkeypatch.setattr(remote, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote, "ssh_shell", lambda *args, **kwargs: cp(0, "fresh_job\n\nold_stopped\n"))
    assert remote.list_container_names("lab") == ["fresh_job", "old_stopped"]
    monkeypatch.setattr(remote, "ssh_shell", lambda *args, **kwargs: cp(1, "", "docker unavailable"))
    with pytest.raises(remote.RemoteError, match="docker unavailable"):
        remote.list_container_names("lab")


def test_create_project_config_is_write_once_and_never_uses_replace_upload(monkeypatch):
    data = b'{"project":"fresh"}\n'
    digest = hashlib.sha256(data).hexdigest()
    calls: list[tuple[str, bytes | None]] = []

    def fake_shell(record, script, *, data=None, timeout=120.0):
        calls.append((script, data))
        if len(calls) == 1:
            assert "ln " in script and "cat >" in script and ".trash" in script
            assert "mv " not in script and "rm " not in script
            return cp(0)
        if len(calls) == 2:
            assert script.startswith("sha256sum ") and data is None
            return cp(0, f"{digest}  /data/michael/wakeywakey/state/projects/fresh.json\n")
        return cp(1)
    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/data/michael/wakeywakey"})
    monkeypatch.setattr(remote, "ssh_shell", fake_shell)
    created = remote.create_project_config("lab", "fresh", data)
    assert created["sha256"] == digest
    assert len(calls) == 2  # create attempt + sha verification, no replace

    calls.clear()
    monkeypatch.setattr(remote, "ssh_shell",
                        lambda *args, **kwargs: (calls.append((args[1], kwargs.get("data"))), cp(1, "", "target exists"))[1])
    with pytest.raises(remote.RemoteError, match="target exists"):
        remote.create_project_config("lab", "fresh", data)
    assert len(calls) == 1  # failed create never proceeds to sha or a replace


def test_create_project_config_sha_mismatch_is_loud(monkeypatch):
    def fake_shell(record, script, *, data=None, timeout=120.0):
        if script.startswith("sha256sum "):
            return cp(0, "0" * 64 + "  //target\n")
        return cp(0)
    monkeypatch.setattr(remote, "get", lambda name: {"name": name, "dir": "/data/michael/wakeywakey"})
    monkeypatch.setattr(remote, "ssh_shell", fake_shell)
    with pytest.raises(remote.RemoteError, match="sha256 mismatch after first config create"):
        remote.create_project_config("lab", "fresh", b"payload")


def test_operator_widen_stops_only_the_old_observer_then_uploads(monkeypatch):
    rows = [{"id": "obs-1", "project": "mock", "pid_alive": True, "mode": "observe"}]
    stopped: list[str] = []
    uploaded: list[tuple[str, str, bytes]] = []

    def fake_stop(name, daemon_ref):
        stopped.append(daemon_ref)
        rows[0]["pid_alive"] = False
        return "/home/jobs/obs-1/STOP"

    def fake_upload(name, project_name, data):
        uploaded.append((name, project_name, data))
        return {"path": "/lab/state/projects/mock.json",
                "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(remote, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote, "daemon_status_rows", lambda name, project: [dict(r) for r in rows])
    monkeypatch.setattr(remote, "stop_daemon", fake_stop)
    monkeypatch.setattr(remote, "upload_project_config", fake_upload)
    result = remote.widen_project_config("lab", "mock", b"widened")
    assert stopped == ["obs-1"]
    assert uploaded == [("lab", "mock", b"widened")]
    assert result["stopped"] == ["obs-1"]
    assert result["upload"]["sha256"] == hashlib.sha256(b"widened").hexdigest()


def test_operator_widen_never_signals_smoke_only_or_uploads(monkeypatch):
    rows = [{"id": "smoke-1", "project": "mock", "pid_alive": True, "mode": "smoke-only"}]
    touched: list[str] = []
    monkeypatch.setattr(remote, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote, "daemon_status_rows", lambda name, project: [dict(r) for r in rows])
    monkeypatch.setattr(remote, "stop_daemon", lambda *a: touched.append("stop"))
    monkeypatch.setattr(remote, "upload_project_config", lambda *a: touched.append("upload"))
    with pytest.raises(remote.RemoteError, match="mode smoke-only; it was not stopped"):
        remote.widen_project_config("lab", "mock", b"widened")
    assert touched == []
    assert rows[0]["pid_alive"] is True


def test_operator_widen_waits_for_exit_before_upload_and_fails_loud_on_timeout(monkeypatch):
    rows = [{"id": "obs-1", "project": "mock", "pid_alive": True, "mode": "observe"}]
    stopped: list[str] = []
    uploaded: list[bytes] = []
    monkeypatch.setattr(remote, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote, "daemon_status_rows", lambda name, project: [dict(r) for r in rows])
    monkeypatch.setattr(remote, "stop_daemon", lambda name, daemon_ref: stopped.append(daemon_ref))
    monkeypatch.setattr(remote, "upload_project_config", lambda *a: uploaded.append(a[-1]))
    ticks = iter([0.0, 1.0])
    with pytest.raises(remote.RemoteError, match="still alive; no config was uploaded"):
        remote.widen_project_config("lab", "mock", b"widened", wait_s=1.0,
                                    interval=0.0, clock=lambda: next(ticks), sleep=lambda s: None)
    assert stopped == ["obs-1"]  # STOP was requested for the exact observed id
    assert uploaded == []       # but a still-running observer causes a loud refusal
