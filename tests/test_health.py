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


def test_health_reports_an_undeliverable_wake_as_a_problem():
    data = _healthy()
    reason = "event has no session or target and project 'ghost' has no registration"
    data["undeliverable"] = [{
        "key": "job:41", "id": "job:41", "seq": 41, "project": "ghost",
        "target": "", "rule": "progress_check", "reason": reason,
    }]
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    line = report.line()
    assert not report.ok
    assert line.startswith("PROBLEM ")
    assert "undeliverable=1" in line
    assert (
        "undeliverable wake job:41: project=ghost target=(none) "
        f"rule=progress_check reason={reason}"
    ) in line


def test_health_ignores_session_replaced_courtesy_notices():
    data = _healthy()
    notice = {
        "id": "session:35", "seq": 35, "ts": NOW - 60_000, "project": "mock",
        "job": "session", "type": "monitor", "rule": "session_replaced",
        "label": "session_replaced", "session": "session-old",
        "target": "session:session-old",
    }
    data["pending"] = {"session-old": [notice]}
    data["workspacePending"] = [notice]
    data["held"] = {"mock": [notice]}
    data["undeliverable"] = [{**notice, "reason": "must not be reported"}]
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    line = report.line()
    assert report.ok
    assert "pending=0" in line
    assert "held=0" in line
    assert "oldest_pending_held=none" in line
    assert "undeliverable=0" in line
    assert "session_replaced" not in line


def test_health_ignores_a_planned_stop_after_its_route_is_removed():
    data = _healthy()
    data["health"]["daemons"]["dense"].update(
        {"pid_alive": False, "status": "stopped", "last_tick_at": NOW - 700_000})
    report = health.assess(data, {}, _remotes(), now_ms=NOW)
    assert report.ok
    assert "daemon=dense:retired" in report.line()
    assert "not alive" not in report.line()
    assert "tick is stale" not in report.line()


def test_health_still_flags_a_planned_stop_when_its_route_is_registered():
    data = _healthy()
    data["health"]["daemons"]["dense"].update(
        {"pid_alive": False, "status": "stopped", "last_tick_at": NOW - 5_000})
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert not report.ok
    assert "daemon dense: not alive" in report.line()
    assert "daemon=dense:stopped" in report.line()


def test_health_still_flags_a_crashed_daemon_without_a_route():
    data = _healthy()
    data["health"]["daemons"]["dense"].update(
        {"pid_alive": False, "status": "running", "last_tick_at": NOW - 5_000})
    report = health.assess(data, {}, _remotes(), now_ms=NOW)
    assert not report.ok
    assert "daemon dense: not alive" in report.line()
    assert "daemon=dense:dead" in report.line()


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


def test_health_reports_unhealthy_only_after_ten_minutes_without_a_stable_stream():
    data = _healthy()
    data["health"]["streams"]["lab"] = {
        "connected": True, "stable": False, "unhealthy": True, "reconnects": 2,
        "unstable_since": NOW - 300_000, "last_line_at": NOW - 1_000,
    }
    early = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert early.ok
    assert "stream=lab:unhealthy,reconnects=2,unstable_age=5m0s" in early.line()

    data["health"]["streams"]["lab"]["unstable_since"] = NOW - 600_000
    boundary = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert boundary.ok, "ten minutes is not more than ten minutes"
    late = health.assess(data, _pins(), _remotes(), now_ms=NOW + 1)
    assert not late.ok
    assert "stream lab: no stable stream for 10m0s (>10m)" in late.line()

    data["health"]["streams"]["lab"].update(
        {"stable": True, "unhealthy": False, "reconnects": 0, "unstable_since": 0})
    recovered = health.assess(data, _pins(), _remotes(), now_ms=NOW + 2)
    assert recovered.ok
    assert "stream=lab:stable,data_age=1.0s" in recovered.line()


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


def test_health_is_starting_until_the_first_keepalive_for_at_most_two_minutes():
    # A snapshot inherited from the old plugin process must not make a fresh
    # epoch look either OK or broken during its grace window.
    data = _healthy()
    data["health"].update(startedAt=NOW - 1_000, lastKeepaliveAt=0)
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    line = report.line()
    assert report.ok and report.starting
    assert line.startswith("STARTING ")
    assert "daemon=starting" in line
    assert "daemon=dense:alive" not in line
    assert "no heartbeat snapshot" not in line

    # Exactly two minutes is still inside the bounded grace window.
    data["health"]["startedAt"] = NOW - 120_000
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert report.ok and report.starting
    assert report.line().startswith("STARTING ")

    data["health"]["startedAt"] = NOW - 120_001
    report = health.assess(data, _pins(), _remotes(), now_ms=NOW)
    assert not report.ok and not report.starting
    assert report.line().startswith("PROBLEM ")
    assert "daemon: no keepalive within 2m startup grace" in report.line()
    assert "daemon=starting" not in report.line()


def test_health_after_the_first_keepalive_reports_the_current_snapshot():
    empty = _healthy()
    empty["health"].update(startedAt=NOW - 2_000, lastKeepaliveAt=NOW - 500,
                           daemons={})
    report = health.assess(empty, _pins(), _remotes(), now_ms=NOW)
    assert not report.ok and not report.starting
    assert report.line().startswith("PROBLEM ")
    assert "daemon=none" in report.line()
    assert "daemon: no heartbeat snapshot" in report.line()

    current = _healthy()
    current["health"].update(startedAt=NOW - 2_000, lastKeepaliveAt=NOW - 500)
    report = health.assess(current, _pins(), _remotes(), now_ms=NOW)
    assert report.ok and not report.starting
    assert report.line().startswith("OK ")
    assert "daemon=dense:alive,tick_age=5.0s" in report.line()


def test_health_cli_starting_is_one_line_and_not_a_problem(wakey_home, capsys):
    home = state.home()
    home.mkdir(parents=True, exist_ok=True)
    now = time.time() * 1000.0
    data = _healthy(now)
    data["health"].update(startedAt=now - 1_000, lastKeepaliveAt=0)
    (home / "wakey-plugin-state.json").write_text(json.dumps(data), encoding="utf-8")
    (home / "session-pins.json").write_text(json.dumps(_pins()), encoding="utf-8")
    (home / "remotes.json").write_text(json.dumps(_remotes()), encoding="utf-8")
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("STARTING ")
    assert "PROBLEM" not in out
    assert len(out.splitlines()) == 1


def test_health_reports_a_disagreement_between_route_files(wakey_home, tmp_path):
    """register/pin own registrations.json; stale mirrors must be a PROBLEM."""
    home = state.home()
    home.mkdir(parents=True, exist_ok=True)
    now = time.time() * 1000.0
    workspace = tmp_path / "DenseAnalysis"
    copy = workspace / ".wakey" / "session.json"
    copy.parent.mkdir(parents=True)
    data = _healthy(now)
    data["liveSessions"] = [{"id": "session-a", "cwd": str(workspace)}]
    data["workspaces"] = {"dense": str(workspace)}
    record = {"project": "dense", "session": "session-a", "workspace": str(workspace)}
    (home / "wakey-plugin-state.json").write_text(json.dumps(data), encoding="utf-8")
    (home / "registrations.json").write_text(json.dumps({
        "dense": {"session": "session-a", "workspace": str(workspace), "source": "register"},
    }), encoding="utf-8")
    (home / "session-pins.json").write_text(json.dumps({"dense": "session-old"}), encoding="utf-8")
    (home / "remotes.json").write_text(json.dumps(_remotes()), encoding="utf-8")
    copy.write_text(json.dumps(record), encoding="utf-8")

    report = health.assess_home(home, now_ms=now)
    assert not report.ok
    line = report.line()
    assert line.startswith("PROBLEM ")
    assert "session-pins.json disagrees with canonical session-a" in line
    assert "pin is session-old" in line
    assert "\n" not in line

    (home / "session-pins.json").write_text(json.dumps({"dense": "session-a"}), encoding="utf-8")
    assert health.assess_home(home, now_ms=now).ok
    copy.write_text(json.dumps({**record, "session": "session-stale"}), encoding="utf-8")
    report = health.assess_home(home, now_ms=now)
    assert not report.ok
    assert ".wakey/session.json disagrees with canonical session-a (differs: session)" in report.line()
