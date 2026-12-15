"""``wakey redeliver``: one new wake with the digests of events that went astray."""
from __future__ import annotations

import json

from wakey import cli, events, state


def _events():
    return [json.loads(line) for line in
            state.stream_path().read_text(encoding="utf-8").splitlines() if line.strip()]


def _seed():
    first = events.append_stream("protocol_e5l_s0", "monitor", rule="container_exited",
                                 label="completed", digest="[wakey] container_exited "
                                 "da_protocol_e5l_s0 exit=0 (completed)",
                                 project="dense", target="workspace:D:\\workspace\\CD-QueryPredict")
    second = events.append_stream("protocol_e5l_s2", "monitor", rule="container_exited",
                                  label="completed", digest="[wakey] container_exited "
                                  "da_protocol_e5l_s2 exit=0 (completed)",
                                  project="dense", target="workspace:D:\\workspace\\CD-QueryPredict")
    return first["seq"], second["seq"]


def test_redeliver_appends_one_event_marked_and_routes_to_the_session(wakey_home):
    first, second = _seed()
    session = "session-20efff3c-889a-4742-81de-bb3fa10330fb"
    assert cli.main(["redeliver", "--session", session, str(first), str(second)]) == 0
    lines = _events()
    assert len(lines) == 3, "one new stream event, originals untouched"
    event = lines[-1]
    assert event["job"] == "redelivery"
    assert event["type"] == "redeliver"
    assert event["label"] == "redelivered"
    assert event["session"] == session
    assert event["project"] == "dense"
    assert event["digest"].startswith("redelivered: these went to a retired session")
    assert "[wakey] container_exited da_protocol_e5l_s0 exit=0 (completed)" in event["digest"]
    assert "[wakey] container_exited da_protocol_e5l_s2 exit=0 (completed)" in event["digest"]
    assert f"event: protocol_e5l_s0#{first} completed" in event["digest"]
    assert event["redelivered_seqs"] == [first, second]
    assert event["id"] == f"redelivery:{event['seq']}"
    record = json.loads((state.home() / "redelivered.json").read_text(encoding="utf-8"))
    assert record == {session: [first, second]}


def test_redeliver_refuses_the_same_seq_twice_for_the_same_session(wakey_home):
    first, second = _seed()
    session = "session-x"
    assert cli.main(["redeliver", "--session", session, str(first)]) == 0
    assert len(_events()) == 3
    assert cli.main(["redeliver", "--session", session, str(first)]) == 2
    assert cli.main(["redeliver", "--session", session, str(first), str(second)]) == 2, (
        "a batch containing an already-redelivered seq is refused whole")
    assert len(_events()) == 3
    # Another session may still get the same event.
    assert cli.main(["redeliver", "--session", "session-y", str(second)]) == 0
    assert len(_events()) == 4


def test_redeliver_errors_on_unknown_seq_and_dry_run_writes_nothing(wakey_home, capsys):
    first, _ = _seed()
    assert cli.main(["redeliver", "--session", "session-x", "999"]) == 2
    assert len(_events()) == 2
    assert cli.main(["redeliver", "--dry-run", "--session", "session-x", str(first)]) == 0
    out = capsys.readouterr().out
    assert "redelivered: these went to a retired session" in out
    assert "dry run: would redeliver 1 event(s)" in out
    assert len(_events()) == 2
    assert not (state.home() / "redelivered.json").exists()


def test_redeliver_reads_a_remote_stream(wakey_home, monkeypatch):
    from types import SimpleNamespace

    from wakey import remote as remote_mod

    lines = [
        json.dumps({"seq": 41, "job": "protocol_e5l_s0", "type": "monitor",
                    "label": "completed", "project": "dense",
                    "digest": "[wakey] container_exited da_protocol_e5l_s0 exit=0 (completed)"}),
        json.dumps({"seq": 42, "job": "protocol_logicol_ref", "type": "monitor",
                    "label": "completed", "project": "dense",
                    "digest": "[wakey] container_exited da_protocol_logicol_ref exit=0 (completed)"}),
    ]
    calls = []

    def fake_exec(record, args, timeout=0):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n", stderr="")

    monkeypatch.setattr(remote_mod, "get", lambda name: {"name": name})
    monkeypatch.setattr(remote_mod, "ssh_exec", fake_exec)
    assert cli.main(["redeliver", "--remote", "lab", "--session", "session-1",
                     "41", "42"]) == 0
    assert calls == [remote_mod.stream_once_args(40)], (
        "the remote stream is read once, after the first wanted seq minus one")
    event = _events()[-1]
    assert event["session"] == "session-1"
    assert event["project"] == "dense"
    assert "da_protocol_e5l_s0 exit=0 (completed)" in event["digest"]
    assert "da_protocol_logicol_ref exit=0 (completed)" in event["digest"]


def test_redeliver_is_in_help():
    assert "redeliver --session S" in cli.HELP
