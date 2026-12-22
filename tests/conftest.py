"""Safety guard for the test suite.

On 2026-12-09 most of ``C:\\Users\\Minh`` was deleted while a lab-phase agent
session was running in this repository.  The repository itself contains no delete
path outside its own directories.  The most plausible trigger was a shell command
from that session -- ``pytest --basetemp=<path>`` where the path resolved to the
user's home directory, which pytest recursively deletes before the run.

The rules that came out of that incident live in ``AGENTS.md``.  This module
enforces the three that pytest can enforce from the inside:

1. ``--basetemp`` is refused outright, and the session temp base must resolve
   inside the OS temp directory (``tempfile.gettempdir()``).
2. Every test's ``WAKEY_HOME`` must resolve inside that test's ``tmp_path``; when
   it is not set, a safe default inside ``tmp_path`` is provided.
3. Every test runs behind ``_workspace_guard``: opening, listing, or mutating a
   live project workspace, or this checkout's real ``.wakey`` directory, fails.

Violations abort the whole session with ``pytest.exit`` instead of failing one
test and continuing: a later test must never run against an unsafe environment.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from _workspace_guard import GUARD as WORKSPACE_GUARD

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEM_TEMP = Path(tempfile.gettempdir()).resolve()

_ABORT_PREFIX = "wakey test-suite safety guard"


def _is_within(child: Path, parent: Path) -> bool:
    """True when *child* resolves to *parent* or a directory below it."""
    try:
        child.resolve().relative_to(parent.resolve())
    except (OSError, ValueError):
        return False
    return True


def _abort(message: str) -> None:
    pytest.exit(f"{_ABORT_PREFIX}: {message}", returncode=2)


def pytest_configure(config: pytest.Config) -> None:
    given = config.getoption("basetemp", default=None)
    if given:
        _abort(
            f"refusing --basetemp={given!s}: pytest deletes that directory before "
            "the run. Use pytest's default temp directory (see AGENTS.md)."
        )
    debug_root = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    if debug_root and not _is_within(Path(debug_root), SYSTEM_TEMP):
        _abort(
            f"refusing PYTEST_DEBUG_TEMPROOT={debug_root!s}: it is outside the OS "
            f"temp directory {SYSTEM_TEMP}."
        )


def pytest_sessionstart(session: pytest.Session) -> None:
    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is None:
        _abort("pytest's tmp_path factory is missing; refusing to run.")
    base = factory.getbasetemp().resolve()
    if not _is_within(base, SYSTEM_TEMP):
        _abort(f"session temp base {base} is outside the OS temp directory {SYSTEM_TEMP}.")
    for forbidden in (SYSTEM_TEMP, Path.home().resolve(), REPO_ROOT):
        if base == forbidden:
            _abort(f"session temp base resolves to {forbidden}; refusing to run.")
    print(f"{_ABORT_PREFIX}: active, pytest temp base = {base}")


@pytest.fixture(autouse=True)
def _real_workspace_access_guard():
    """Fail a test before it can open, list, or mutate live project state."""
    WORKSPACE_GUARD.reset()
    WORKSPACE_GUARD.activate()
    try:
        yield
    finally:
        WORKSPACE_GUARD.deactivate()
        violations = WORKSPACE_GUARD.violations
        if violations:
            pytest.fail(
                "test accessed a forbidden real project path:\n  " + "\n  ".join(violations),
                pytrace=False,
            )


def _assert_wakey_home(node: pytest.Item, raw: str, tmp_path: Path) -> None:
    home = Path(os.path.expanduser(raw))
    if not home.is_absolute():
        home = Path.cwd() / home
    if not _is_within(home, tmp_path):
        _abort(
            f"{node.nodeid}: WAKEY_HOME={home} is not inside tmp_path={tmp_path}. "
            "Tests may only write state under their own temp directory."
        )


@pytest.fixture(autouse=True)
def _wakey_home_guard(tmp_path, monkeypatch, request):
    """Give every test a temp ``WAKEY_HOME`` and verify it stays inside tmp_path."""
    node = request.node
    node._wakey_tmp_path = tmp_path  # read by pytest_runtest_call below
    if not _is_within(tmp_path, SYSTEM_TEMP):
        _abort(f"{node.nodeid}: tmp_path={tmp_path} is outside {SYSTEM_TEMP}.")
    raw = os.environ.get("WAKEY_HOME")
    if raw is None:
        monkeypatch.setenv("WAKEY_HOME", str(tmp_path / "wakey-home"))
    else:
        _assert_wakey_home(node, raw, tmp_path)
    yield
    # The test's own monkeypatch is undone after this fixture (it is a
    # dependency), so a WAKEY_HOME the test changed is still visible here.
    current = os.environ.get("WAKEY_HOME")
    if current is not None:
        _assert_wakey_home(node, current, tmp_path)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    """Catch a WAKEY_HOME a test changes in its body, before teardown."""
    yield
    tmp_path = getattr(item, "_wakey_tmp_path", None)
    current = os.environ.get("WAKEY_HOME")
    if tmp_path is not None and current is not None:
        _assert_wakey_home(item, current, tmp_path)


@pytest.fixture()
def wakey_home(tmp_path, monkeypatch):
    home = tmp_path / "wakey-home"
    monkeypatch.setenv("WAKEY_HOME", str(home))
    return home
