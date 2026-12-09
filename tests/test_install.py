"""Installer tests: a fake dsh profile under tmp_path, never the real one."""
import json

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
    assert 'WAKEY_HOME: "D:/WakeyWakey/.wakey"' in patch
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
    capsys.readouterr()
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 0, out
    assert "OK" in out and "mcp-row" in out and "bundle" in out
    assert "FAIL" not in out


def test_doctor_fails_without_rows(tmp_path, monkeypatch, capsys):
    profile = _write_profile(tmp_path / "profile")
    monkeypatch.setenv("WAKEY_BACKUP_ROOT", str(tmp_path / "backups"))
    code, out = _run(capsys, "doctor", "--profile", str(profile))
    assert code == 1
    assert "FAIL" in out and "bundle" in out
    assert "mcp-row" in out


def test_install_refuses_a_missing_profile(tmp_path, capsys):
    code, out = _run(capsys, "install", "--profile", str(tmp_path / "nope"))
    assert code == 2
