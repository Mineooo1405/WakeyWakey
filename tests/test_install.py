"""Installer tests: a fake dsh profile under tmp_path, never the real one."""
import json
import os
from datetime import datetime, timezone

from wakey import cli, installer


def _write_profile(root, *, with_row=True):
    root.mkdir(parents=True, exist_ok=True)
    package = {
        "name": "dsh-profile-test",
        "private": True,
        "dependencies": {"billion-context": "^0.1.219"},
        "dsh": {"profile": {"bundles": ["base", "web-app"]}},
    }
    (root / "package.json").write_text(json.dumps(package, indent=2) + "\n", encoding="utf-8")
    patch = "- id: ui-chat\n  config:\n    enabled: true\n"
    if with_row:
        patch = (
            "- id: mcp-manager\n"
            "  config:\n"
            "    servers:\n"
            "      other:\n"
            "        transport: stdio\n"
            '        command: "other.exe"\n'
            "        args: [\"serve\"]\n"
        ) + patch
    (root / "cordis.patch.yml").write_text(patch, encoding="utf-8")
    link = root / "node_modules" / "@mineooo" / "dsh-plugin-wakey"
    link.mkdir(parents=True)
    return root


def _fake_profile(tmp_path, monkeypatch):
    profile = _write_profile(tmp_path / "profile")
    monkeypatch.setenv("WAKEY_BACKUP_ROOT", str(tmp_path / "backups"))
    home = tmp_path / "wakey-home"
    home.mkdir()
    (home / "wakey-plugin.log").write_text(
        "wakey-dsh: started instance=deadbeef pid=123 dryRun=false\n", encoding="utf-8")
    return profile


def _run(capsys, *argv):
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def _utc_stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _write_started_log(home, ts: float) -> None:
    (home / "wakey-plugin.log").write_text(
        f"{_utc_stamp(ts)} wakey-dsh: started instance=deadbeef pid=123 dryRun=false\n",
        encoding="utf-8")


def _installed_at(tmp_path) -> float:
    directory = next((tmp_path / "backups").iterdir())
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    return float(manifest["installed_at"])


def _package(profile):
    return json.loads((profile / "package.json").read_text(encoding="utf-8"))


def _patch(profile):
    return (profile / "cordis.patch.yml").read_text(encoding="utf-8")


def test_install_dry_run_prints_diff_and_writes_nothing(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    before_package = (profile / "package.json").read_text(encoding="utf-8")
    before_patch = (profile / "cordis.patch.yml").read_text(encoding="utf-8")
    code, out = _run(capsys, "install", "--profile", str(profile), "--dry-run")
    assert code == 0
    assert "a/package.json" in out and "b/package.json" in out
    assert "a/cordis.patch.yml" in out and "dry run: nothing written" in out
    assert "@mineooo/dsh-plugin-wakey" in out
    assert (profile / "package.json").read_text(encoding="utf-8") == before_package
    assert (profile / "cordis.patch.yml").read_text(encoding="utf-8") == before_patch
    assert not (tmp_path / "backups").exists()


def test_install_writes_rows_and_backup(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    before_patch = (profile / "cordis.patch.yml").read_text(encoding="utf-8")
    code, out = _run(capsys, "install", "--profile", str(profile))
    assert code == 0
    assert "backup written:" in out

    package = _package(profile)
    assert package["dependencies"][installer.PLUGIN_PACKAGE].startswith("link:")
    assert installer.PLUGIN_PACKAGE in package["dsh"]["profile"]["bundles"]

    patch = _patch(profile)
    assert "      wakey:" in patch
    assert 'transport: stdio' in patch
    assert f'WAKEY_HOME: "{installer.REPO_ROOT.as_posix()}/.wakey"' in patch
    assert 'WAKEY_MAX_WAIT: "590"' in patch
    # the other server and the unrelated row survive
    assert "other:" in patch and '"other.exe"' in patch
    assert "- id: ui-chat" in patch
    assert before_patch.count("other:") == patch.count("other:")

    backups = list((tmp_path / "backups").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "package.json").is_file()
    assert (backups[0] / "cordis.patch.yml").read_text(encoding="utf-8") == before_patch


def test_install_second_time_is_a_no_op(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    assert _run(capsys, "install", "--profile", str(profile))[0] == 0
    code, out = _run(capsys, "install", "--profile", str(profile))
    assert code == 0
    assert "already installed" in out


def test_uninstall_removes_wakey_but_keeps_other_servers(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    code, out = _run(capsys, "uninstall", "--profile", str(profile))
    assert code == 0
    package = _package(profile)
    assert installer.PLUGIN_PACKAGE not in package.get("dependencies", {})
    assert installer.PLUGIN_PACKAGE not in package["dsh"]["profile"]["bundles"]
    patch = _patch(profile)
    assert "wakey:" not in patch
    assert "other:" in patch
    assert "- id: ui-chat" in patch


def test_uninstall_dry_run_leaves_files(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    before = (profile / "cordis.patch.yml").read_text(encoding="utf-8")
    code, out = _run(capsys, "uninstall", "--profile", str(profile), "--dry-run")
    assert code == 0 and "dry run: nothing written" in out
    assert (profile / "cordis.patch.yml").read_text(encoding="utf-8") == before


def test_uninstall_when_not_installed(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    code, out = _run(capsys, "uninstall", "--profile", str(profile))
    assert code == 0 and "not installed" in out


def test_install_adds_a_row_when_none_exists(tmp_path, monkeypatch, capsys):
    profile = _write_profile(tmp_path / "profile", with_row=False)
    monkeypatch.setenv("WAKEY_BACKUP_ROOT", str(tmp_path / "backups"))
    code, out = _run(capsys, "install", "--profile", str(profile))
    assert code == 0
    patch = _patch(profile)
    assert "- id: mcp-manager" in patch
    assert "      wakey:" in patch
    assert "- id: ui-chat" in patch


def test_doctor_passes_for_an_installed_profile(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    _write_started_log(tmp_path / "wakey-home", _installed_at(tmp_path) + 30)
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "OK" in out and "mcp-row" in out and "bundle" in out
    assert "FAIL" not in out


def test_doctor_summary_counts_remote_failures(tmp_path, monkeypatch, capsys):
    from wakey import remote_install

    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    _write_started_log(tmp_path / "wakey-home", _installed_at(tmp_path) + 30)
    monkeypatch.setattr(remote_install, "doctor_remotes",
                        lambda stats=None: ["remote lab: FAIL unreachable"])
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 1, out
    # The clean fixture has one local warning: the stream has no events yet.
    assert "doctor: 1 failure(s), 1 warning(s)" in out


def test_doctor_summary_counts_remote_pyz_warning(tmp_path, monkeypatch, capsys):
    from wakey import remote_install

    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    _write_started_log(tmp_path / "wakey-home", _installed_at(tmp_path) + 30)

    def stale(stats=None):
        stats["warnings"] += 1
        print("remote lab: WARN server pyz differs")
        return []

    monkeypatch.setattr(remote_install, "doctor_remotes", stale)
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "doctor: 0 failure(s), 2 warning(s)" in out


def test_doctor_warns_when_a_plan_was_approved_from_an_agent_session(tmp_path, monkeypatch,
                                                                    capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    _write_started_log(tmp_path / "wakey-home", _installed_at(tmp_path) + 30)
    (tmp_path / "wakey-home" / "audit.log").write_text(
        "2026-12-11T03:00:00Z session=session-abc action=plan-approve "
        "target=family=train_e5_base sha256=" + "a" * 64 + " text='ok'\n",
        encoding="utf-8")
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "WARN plans" in out and "agent session" in out and "session-abc" in out


def test_doctor_accepts_a_plan_approved_from_a_terminal(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    _write_started_log(tmp_path / "wakey-home", _installed_at(tmp_path) + 30)
    (tmp_path / "wakey-home" / "audit.log").write_text(
        "2026-12-11T03:00:00Z session=terminal action=plan-approve "
        "target=family=train_e5_base sha256=" + "b" * 64 + " text='ok'\n",
        encoding="utf-8")
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "OK   plans" in out and "terminal session" in out
    assert "agent session" not in out


def test_doctor_load_line_must_be_newer_than_the_install(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    _run(capsys, "install", "--profile", str(profile))
    home = tmp_path / "wakey-home"
    installed = _installed_at(tmp_path)

    _write_started_log(home, installed - 120)
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 1, out
    assert "load-line" in out and "not newer than install" in out

    _write_started_log(home, installed + 120)
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "load-line" in out


def test_doctor_load_line_warns_without_a_manifest(tmp_path, monkeypatch, capsys):
    profile = _write_profile(tmp_path / "profile")
    home = tmp_path / "wakey-home"
    home.mkdir()
    monkeypatch.setenv("WAKEY_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setenv("WAKEY_HOME", str(home))
    _write_started_log(home, datetime.now(timezone.utc).timestamp())
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 1
    assert "cannot compare to an install" in out


def test_install_writes_a_manifest(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    assert _run(capsys, "install", "--profile", str(profile))[0] == 0
    directory = next((tmp_path / "backups").iterdir())
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["action"] == "install"
    assert manifest["profile"] == str(profile)
    assert manifest["files"] == ["package.json", "cordis.patch.yml"]
    assert manifest["installed_at_iso"]

    _run(capsys, "uninstall", "--profile", str(profile))
    newer = max((tmp_path / "backups").iterdir())
    manifest = json.loads((newer / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["action"] == "uninstall"


def test_doctor_fails_without_rows(tmp_path, monkeypatch, capsys):
    profile = _write_profile(tmp_path / "profile")
    home = tmp_path / "wakey-home"
    home.mkdir()
    monkeypatch.setenv("WAKEY_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setenv("WAKEY_HOME", str(home))
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 1
    assert "FAIL" in out and "bundle" in out
    assert "mcp-row" in out


def test_install_refuses_a_missing_profile(tmp_path, capsys):
    code, out = _run(capsys, "install", "--profile", str(tmp_path / "nope"))
    assert code == 2


def test_doctor_warns_when_plugin_code_is_newer_than_the_last_start(tmp_path, monkeypatch, capsys):
    profile = _fake_profile(tmp_path, monkeypatch)
    assert _run(capsys, "install", "--profile", str(profile))[0] == 0
    installed = _installed_at(tmp_path)
    home = tmp_path / "wakey-home"
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "index.js").write_text("// plugin\n", encoding="utf-8")
    (plugin / "remotes.js").write_text("// remotes\n", encoding="utf-8")
    (plugin / "package.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(installer, "PLUGIN_DIR", plugin)
    _write_started_log(home, installed + 30)

    for name in ("index.js", "remotes.js", "package.json"):
        os.utime(plugin / name, (installed - 100, installed - 100))
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert "restart the app" not in out

    # remotes.js alone is plugin code too: a change there needs a restart
    os.utime(plugin / "remotes.js", (installed + 300, installed + 300))
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert "WARN" in out and "restart the app" in out
