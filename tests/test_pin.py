"""``wakey pin``: the plugin-side project -> dsh session pin."""
from __future__ import annotations

import json

from wakey import cli, state


def _pins_file():
    return state.home() / "session-pins.json"


def test_pin_sets_and_removes_a_project_route(wakey_home):
    code = cli.main(["pin", "dense", "session-20efff3c-889a-4742-81de-bb3fa10330fb"])
    assert code == 0
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"dense": "session-20efff3c-889a-4742-81de-bb3fa10330fb"}
    assert cli.main(["pin", "other", "session-x"]) == 0
    assert set(json.loads(_pins_file().read_text(encoding="utf-8"))) == {"dense", "other"}
    assert cli.main(["pin", "--remove", "dense"]) == 0
    pins = json.loads(_pins_file().read_text(encoding="utf-8"))
    assert pins == {"other": "session-x"}
    # Removing a project that is not pinned is a no-op, not an error.
    assert cli.main(["pin", "--remove", "dense"]) == 0
    assert json.loads(_pins_file().read_text(encoding="utf-8")) == {"other": "session-x"}


def test_pin_list_and_argument_errors(wakey_home, capsys):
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
