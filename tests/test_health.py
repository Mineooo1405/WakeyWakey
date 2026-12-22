"""``wakey health`` reads the plugin telemetry and prints one actionable line."""
from __future__ import annotations

import json
import time

from wakey import cli, health, state

NOW = 1_800_000_000_000.0


def _healthy(now: float = NOW) -> dict:
    return {
        "health": {
            "updatedAt": now - 1_000,
            "daemons": {"dense": {
                "pid_alive": True, "status": "running", "last_tick_at": now - 5_000,
            }},
            "streams": {"lab": {"connected": True, "last_line_at": now - 2_000}},
        },
        "liveSessions": [{"id": "session-a", "cwd": "D:\\workspace\\DenseAnalysis"}],
        "workspaces": {"dense": "d:\\workspace\\denseanalysis"},
        "pending": {},
        "workspacePending": [],
        "held": {},
        "lastDeliveryAt": now - 8_000,
    }


def _pins() -> dict:
    return {"dense": {"session": "session-a", "force": False}}


def _remotes() -> dict:
    return {"remotes": {"lab": {"ssh": "lab"}}}


def test_health_is_ok_and_covers_every_metric():
    report = health.assess(_healthy(), _pins(), _remotes(), now_ms=NOW)
    line = report.line()
    assert report.ok
    assert line.startswith("OK ")
    assert "\n" not in line
    assert "daemon=dense:alive,tick_age=5.0s" in line
    assert "stream=lab:connected,data_age=2.0s" in line
    assert "pin=dense:live" in line
    assert "pending=0" in line
    assert "held=0" in line
    assert "oldest_pending_held=none" in line
    assert "last_delivery=2027-01-15T07:59:52.000Z" in line


def test_health_names_each_problem_and_still_reports_the_metrics():
    data = _healthy()
    data["health"]["updatedAt"] = NOW - 700_000
    data["health"]["daemons"]["dense"].update(
        {"pid_alive": False, "status": "stopped", "last_tick_at": NOW - 700_000})
    data["health"]["streams"]["lab"] = {"connected": False, "last_line_at": NOW - 800_000}
    data["liveSessions"] = []
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    line = report.line()
    assert not report.ok
    assert line.startswith("PROBLEM ")
    assert "\n" not in line
    assert "plugin: telemetry is 11m40s old" in line
    assert "daemon dense: not alive" in line
    assert "daemon dense: tick is stale (11m40s > 10m)" in line
    assert "stream lab: disconnected" in line
    assert "stream lab: stale (13m20s > 10m without data)" in line
    assert "pin dense: session-a is not live" in line
    assert "pin=dense:not-live" in line
    assert "stream=lab:disconnected,data_age=13m20s" in line


def test_health_flags_a_wrong_workspace_pin_and_missing_telemetry():
    data = _healthy()
    data["liveSessions"][0]["cwd"] = "D:\\WakeyWakey"
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert not report.ok
    assert "pin dense: cwd D:\\WakeyWakey is not workspace d:\\workspace\\denseanalysis" in report.line()
    assert "pin=dense:wrong-workspace" in report.line()

    old = health.assess({}, _pins(), _remotes(), now_ms=NOW)
    assert not old.ok
    assert "plugin: no health telemetry" in old.line()
    assert "daemon=none" in old.line()
    assert "stream=lab:no-snapshot" in old.line()


def test_health_oldest_age_includes_pending_workspace_pending_and_held():
    data = _healthy()
    data["pending"] = {"session-x": [
        {"id": "a", "ts": "2027-01-15T07:58:00.000Z"},  # 120 s old
    ]}
    data["workspacePending"] = [
        {"id": "b", "project": "dense", "ts": "2027-01-15T07:56:00.000Z"},  # 240 s old
    ]
    data["held"] = {"dense": [{"id": "c", "ts": NOW - 60_000}]}
    report = health.assess(data, {}, _remotes(), now_ms=NOW)
    assert report.ok
    assert "pending=2" in report.line()
    assert "held=1" in report.line()
    assert "oldest_pending_held=4m0s" in report.line()


def test_health_last_delivery_falls_back_to_the_plugin_log(wakey_home):
    state.home().mkdir(parents=True, exist_ok=True)
    log = state.home() / "wakey-plugin.log"
    log.write_text(
        "2026-12-21T11:58:53.827Z followup: s [_project-dense#?]\n"
        "2026-12-21T12:01:27.013Z followup: s [old-job#516]\n"
        "2026-12-22T01:38:50.550Z steer: s [new-job#518]\n"
        "2026-12-22T01:39:00.000Z dry-run: would steer s [dry#1]\n",
        encoding="utf-8",
    )
    delivered = 1_797_903_530_550.0
    assert health.last_delivery_from_log(log) == delivered
    report = health.assess_home(state.home(), now_ms=delivered + 60_000)
    assert "last_delivery=2026-12-22T01:38:50.550Z" in report.line()


def test_health_cli_ok_then_problem_exit_codes(wakey_home, capsys):
    home = state.home()
    home.mkdir(parents=True, exist_ok=True)
    now = time.time() * 1000.0
    data = _healthy(now)
    (home / "wakey-plugin-state.json").write_text(json.dumps(data), encoding="utf-8")
    (home / "session-pins.json").write_text(json.dumps(_pins()), encoding="utf-8")
    (home / "remotes.json").write_text(json.dumps(_remotes()), encoding="utf-8")
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("OK ")
    assert len(out.splitlines()) == 1

    data["health"]["daemons"]["dense"]["last_tick_at"] = now - 700_000
    (home / "wakey-plugin-state.json").write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(["health"]) == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("PROBLEM ")
    assert "tick is stale" in out
    assert len(out.splitlines()) == 1


def test_health_is_in_help():
    assert "health" in cli.HELP
