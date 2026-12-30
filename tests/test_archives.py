"""The pinned archive copy: a live server process never reads a replaced pyz."""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest

from wakey import archives


def _write(path: Path, text: str = "archive-bytes") -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_ensure_copy_pins_the_archive_under_its_digest(tmp_path):
    source = _write(tmp_path / "wakey.pyz")
    directory = tmp_path / "home"
    directory.mkdir()
    copy = archives.ensure_copy(source, directory)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert copy.name == f"wakey-{digest[:12]}.pyz"
    assert copy.read_bytes() == source.read_bytes()
    assert archives.is_versioned(copy)
    assert archives.ensure_copy(source, directory) == copy   # idempotent
    assert sorted(path.name for path in directory.iterdir()) == [copy.name]


def test_a_copy_with_the_same_name_but_other_bytes_is_not_overwritten(tmp_path):
    source = _write(tmp_path / "wakey.pyz", "new")
    directory = tmp_path / "home"
    directory.mkdir()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    pinned = directory / f"wakey-{digest[:12]}.pyz"
    pinned.write_text("old bytes a live process is reading", encoding="utf-8")
    with pytest.raises(archives.ArchiveError) as caught:
        archives.ensure_copy(source, directory)
    assert "different bytes" in str(caught.value)
    assert pinned.read_text(encoding="utf-8") == "old bytes a live process is reading"


def test_cleanup_moves_only_unreferenced_copies_to_trash(tmp_path):
    directory = tmp_path / "home"
    directory.mkdir()
    current = _write(directory / "wakey-aaaaaaaaaaaa.pyz", "current")
    referenced = _write(directory / "wakey-bbbbbbbbbbbb.pyz", "live")
    stale = _write(directory / "wakey-cccccccccccc.pyz", "old")
    lines = {11: f"python3 {referenced} daemon run", 12: "python3 other.py"}
    read = lambda pid: lines.get(pid, "")
    moved = archives.cleanup(directory, current, read_cmdline=read, pids=[11, 12],
                             now=1_790_000_000)
    assert [path.name for path in moved] == [stale.name]
    trash = directory / ".trash" / time.strftime("%Y%m%d-%H%M%S", time.gmtime(1_790_000_000))
    assert (trash / stale.name).is_file()
    assert not stale.exists()
    assert current.is_file() and referenced.is_file()


def test_reexec_does_nothing_outside_server_mode(tmp_path):
    _write(tmp_path / "wakey.pyz")
    assert archives.reexec_from_copy(env={}, argv=[str(tmp_path / "wakey.pyz")],
                                     execv=lambda *a: pytest.fail("must not run")) is None


def test_reexec_replaces_the_process_with_the_pinned_copy(tmp_path):
    source = _write(tmp_path / "wakey.pyz")
    directory = tmp_path / "home"
    directory.mkdir()
    calls: list[list[str]] = []
    argv = archives.reexec_from_copy(
        env={"WAKEY_SERVER": "1", "WAKEY_DIR": str(directory)},
        argv=[str(source), "daemon", "run", "--project", "dense"],
        execv=lambda exe, args: calls.append([exe, *args]),
        read_cmdline=lambda pid: "")
    assert len(calls) == 1
    exe, python, copy, *rest = calls[0]
    assert exe.endswith(("python", "python.exe", "python3"))
    assert python == exe
    assert Path(copy).name == archives.copy_name(archives.sha256_file(source))
    assert Path(copy).is_file()
    assert rest == ["daemon", "run", "--project", "dense"]
    assert argv == [exe, copy, *rest]


def test_a_process_already_on_a_pinned_copy_only_tidies_old_ones(tmp_path):
    directory = tmp_path / "home"
    directory.mkdir()
    current = _write(directory / "wakey-dddddddddddd.pyz", "current")
    stale = _write(directory / "wakey-eeeeeeeeeeee.pyz", "old")
    result = archives.reexec_from_copy(
        env={"WAKEY_SERVER": "1", "WAKEY_DIR": str(directory)},
        argv=[str(current), "stream", "--after", "3"],
        execv=lambda *a: pytest.fail("must not re-exec a pinned copy"),
        read_cmdline=lambda pid: "")
    assert result is None
    assert not stale.exists()
    assert list((directory / ".trash").rglob(stale.name))


def test_reexec_gives_up_quietly_without_an_archive(tmp_path):
    assert archives.reexec_from_copy(
        env={"WAKEY_SERVER": "1", "WAKEY_DIR": str(tmp_path)},
        argv=[str(tmp_path / "missing.pyz")],
        execv=lambda *a: pytest.fail("must not run")) is None


def test_running_build_comes_from_the_archive_in_the_live_argv(tmp_path):
    archive = _write(tmp_path / "wakey.pyz")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    directory = tmp_path / "home"
    directory.mkdir()
    pinned = archives.ensure_copy(archive, directory)
    argv = {71: f"python3 {pinned} daemon run --project mock --mode observe",
            72: f"python3 {archive} daemon run --project mock --mode observe"}
    # A pinned live process is identifiable without asking that old daemon to
    # record a new heartbeat field.  An unpinned/source argv is not guessed.
    assert archives.running_build_id(71, argv.get) == digest[:12]
    assert archives.running_build_id(72, argv.get) == ""
    assert archives.running_build_id(73, argv.get) == ""


def test_current_build_reads_a_direct_archive_or_the_checkouts_built_pyz(tmp_path):
    archive = _write(tmp_path / "wakey.pyz")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()[:12]
    assert archives.current_build_id(
        argv=[str(archive), "up"], package_file=tmp_path / "absent.py") == digest

    repo = tmp_path / "repo"
    package = repo / "src" / "wakey" / "archives.py"
    package.parent.mkdir(parents=True)
    package.write_text("# source marker\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='wakey'\n", encoding="utf-8")
    assert archives.current_build_id(argv=[str(repo / ".venv" / "wakey.exe")],
                                     package_file=package) == ""
    built = repo / "dist" / "wakey.pyz"
    built.parent.mkdir(parents=True)
    _write(built, "built archive")
    assert archives.current_build_id(argv=[str(repo / ".venv" / "wakey.exe")],
                                     package_file=package) == hashlib.sha256(
                                         built.read_bytes()).hexdigest()[:12]
