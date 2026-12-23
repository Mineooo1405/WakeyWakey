"""``wakey pin``: validated project -> live dsh session pins."""
from __future__ import annotations

import json
import os
import time

from wakey import cli, state
from wakey.util import write_json


def _pins_file():
    return state.home() / "session-pins.json"


def _seed_plugin(wakey_home, sessions, workspaces, *, now_ms=None, pid=None):
    """Write the snapshot the running bridge publishes on every pump."""
    wakey_home.mkdir(parents=True, exist_ok=True)
    known = {row["id"]: row["cwd"] for row in sessions if row.get("cwd")}
    write_json(wakey_home / "wakey-plugin-state.json", {
        "liveSessions": sessions,
        "liveSessionsAt": time.time() * 1000.0 if now_ms is None else now_ms,
        "pluginPid": os.getpid() if pid is None else pid,
        "knownSessions": known,
        "workspaces": workspaces,
    })


def test_pin_sets_and_removes_a_project_route(wakey_home, tmp_path):
    ws = str(tmp_path / "DenseAnalysis")
    _seed_plugin(
        wakey_home,
        [{"id": "session-20efff3c-889a-4742-81de-bb3fa10330fb", "cwd": ws},
         {"id": "session-x", "cwd": ws}],
        {"dense": ws, "other": ws},
    )
    code = cli.main(["pin", "dense", "session-20efff3c-889a-4742-81de-bb3fa10330fb"])
    assert code == 0
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"dense": "session-20efff3c-889a-4742-81de-bb3fa10330fb"}
    canonical = json.loads((state.home() / "registrations.json").read_text(encoding="utf-8"))
    assert canonical["dense"]["session"] == "session-20efff3c-889a-4742-81de-bb3fa10330fb"
    assert canonical["dense"]["source"] == "pin"
    assert json.loads((tmp_path / "DenseAnalysis" / ".wakey" / "session.json")
                      .read_text(encoding="utf-8"))["session"] == canonical["dense"]["session"]
    assert cli.main(["pin", "other", "session-x"]) == 0
    assert set(json.loads(_pins_file().read_text(encoding="utf-8"))) == {"dense", "other"}
    assert cli.main(["pin", "--remove", "dense"]) == 0
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"other": "session-x"}
    canonical = json.loads((state.home() / "registrations.json").read_text(encoding="utf-8"))
    assert set(canonical) == {"other"}
    # The fixture gives both projects one workspace; removing dense must leave
    # the copy belonging to the still-pinned project untouched.
    assert json.loads((tmp_path / "DenseAnalysis" / ".wakey" / "session.json")
                      .read_text(encoding="utf-8"))["project"] == "other"
    # Removing a project that is not pinned is a no-op, not an error.
    assert cli.main(["pin", "--remove", "dense"]) == 0
    assert json.loads(_pins_file().read_text(encoding="utf-8")) == {"other": "session-x"}


def test_pin_list_and_argument_errors(wakey_home, tmp_path, capsys):
    ws = str(tmp_path / "DenseAnalysis")
    _seed_plugin(wakey_home, [{"id": "session-a", "cwd": ws}], {"dense": ws})
    assert cli.main(["pin", "--list"]) == 0
    assert "pins file:" in capsys.readouterr().out
    assert cli.main(["pin", "dense", "session-a"]) == 0
    capsys.readouterr()
    assert cli.main(["pin", "--list"]) == 0
    out = capsys.readouterr().out
    assert "dense: session-a" in out
    assert cli.main(["pin", "dense"]) == 2
    assert cli.main(["pin", "--remove"]) == 2


def test_pin_is_in_help():
    assert "pin PROJECT SESSION" in cli.HELP


def test_pin_refuses_a_live_session_outside_the_project_workspace(wakey_home, tmp_path, capsys):
    dense = str(tmp_path / "DenseAnalysis")
    other = str(tmp_path / "OtherProject")
    _seed_plugin(
        wakey_home,
        [{"id": "session-a", "cwd": dense}, {"id": "session-b", "cwd": other}],
        {"dense": dense},
    )
    assert cli.main(["pin", "dense", "session-b"]) == 1
    err = capsys.readouterr().err
    assert "refused to pin dense -> session-b" in err
    assert "does not match project dense workspace" in err
    assert not _pins_file().exists(), "a refused pin is not saved"


def test_pin_refuses_a_session_that_is_not_live(wakey_home, tmp_path, capsys):
    dense = str(tmp_path / "DenseAnalysis")
    _seed_plugin(wakey_home, [{"id": "session-a", "cwd": dense}], {"dense": dense})
    assert cli.main(["pin", "dense", "session-ghost"]) == 1
    err = capsys.readouterr().err
    assert "session-ghost is not live" in err
    assert not _pins_file().exists()


def test_pin_refuses_without_a_fresh_live_snapshot(wakey_home, tmp_path, capsys):
    dense = str(tmp_path / "DenseAnalysis")
    assert cli.main(["pin", "dense", "session-a"]) == 1
    assert "cannot prove session session-a is live" in capsys.readouterr().err
    _seed_plugin(
        wakey_home,
        [{"id": "session-a", "cwd": dense}],
        {"dense": dense},
        now_ms=(time.time() - 60.0) * 1000.0,
    )
    assert cli.main(["pin", "dense", "session-a"]) == 1
    err = capsys.readouterr().err
    assert "cannot prove session session-a is live" in err
    assert "60." in err and "old" in err
    _seed_plugin(
        wakey_home,
        [{"id": "session-a", "cwd": dense}],
        {"dense": dense},
        pid=2_000_000_000,
    )
    assert cli.main(["pin", "dense", "session-a"]) == 1
    assert "Wakey plugin process" in capsys.readouterr().err
    assert not _pins_file().exists()


def test_pin_force_overrides_cwd_and_liveness_but_is_recorded(wakey_home, tmp_path, capsys):
    dense = str(tmp_path / "DenseAnalysis")
    other = str(tmp_path / "OtherProject")
    _seed_plugin(
        wakey_home,
        [{"id": "session-other", "cwd": other}],
        {"dense": dense},
    )
    assert cli.main(["pin", "dense", "session-other", "--force"]) == 0
    capsys.readouterr()
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"dense": {"session": "session-other", "force": True}}
    canonical = json.loads((state.home() / "registrations.json").read_text(encoding="utf-8"))
    assert canonical["dense"]["force"] is True
    assert canonical["dense"]["source"] == "pin"
    assert cli.main(["pin", "dense", "session-ghost", "--force"]) == 0
    capsys.readouterr()
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"dense": {"session": "session-ghost", "force": True}}
    canonical = json.loads((state.home() / "registrations.json").read_text(encoding="utf-8"))
    assert canonical["dense"]["session"] == "session-ghost"
    assert cli.main(["pin", "--list"]) == 0
    out = capsys.readouterr().out
    assert "dense: session-ghost (forced)" in out


def test_wakeywakey_session_can_never_be_pinned_for_another_project(wakey_home, tmp_path, capsys):
    dense = str(tmp_path / "DenseAnalysis")
    _seed_plugin(
        wakey_home,
        [{"id": "session-wakey", "cwd": str(tmp_path)}],
        {"dense": dense},
    )
    assert cli.main(["pin", "dense", "session-wakey"]) == 1
    err = capsys.readouterr().err
    assert "belongs to the WakeyWakey workspace" in err
    assert "can never be pinned for another project" in err
    assert cli.main(["pin", "dense", "session-wakey", "--force"]) == 1
    assert "can never be pinned for another project" in capsys.readouterr().err
    assert not _pins_file().exists()
