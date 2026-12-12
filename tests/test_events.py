"""Append-only events: dense seq numbers and deliver-once cursors."""
import re
from pathlib import Path

from wakey import events, state

REPO = Path(__file__).resolve().parents[1]


def test_an_event_id_is_the_job_and_its_seq(wakey_home) -> None:
    directory = state.make_job_dir()
    first = events.append(directory, "finished", status="success")
    second = events.append(directory, "finished", status="failed")
    assert first["id"] == f"{directory.name}:1"
    assert second["id"] == f"{directory.name}:2"
    streamed = events.append_stream("d-test", "monitor", rule="container_exited")
    assert streamed["id"] == f"d-test:{streamed['seq']}"


def test_two_events_in_the_same_second_never_share_an_id(wakey_home, monkeypatch) -> None:
    """Same tick, same timestamp: the seq keeps ids distinct (property test)."""
    monkeypatch.setattr(events, "iso", lambda: "2026-12-12T00:22:27+00:00")
    first = events.append_stream("d-test", "monitor", rule="container_exited",
                                 evidence={"container": "da_a"})
    second = events.append_stream("d-test", "monitor", rule="container_exited",
                                  evidence={"container": "da_b"})
    assert first["ts"] == second["ts"]
    assert first["id"] != second["id"]
    assert {first["id"], second["id"]} == {f"d-test:{first['seq']}", f"d-test:{second['seq']}"}


def test_only_one_event_id_builder_exists() -> None:
    """Grep test: the id comes from events.event_id, nowhere else."""
    pattern = re.compile(r'\["id"\]\s*=\s*f["\']')
    offenders = [path.name for path in (REPO / "src" / "wakey").glob("*.py")
                 if path.name != "events.py" and pattern.search(path.read_text(encoding="utf-8"))]
    assert offenders == []
    source = (REPO / "src" / "wakey" / "events.py").read_text(encoding="utf-8")
    assert source.count("def event_id(") == 1
    assert source.count('event["id"] = event_id(') == 2
    for path in (REPO / "plugin").glob("*.js"):
        text = path.read_text(encoding="utf-8")
        assert "event.id =" not in text, f"{path.name} builds its own event id"
        assert ":${event.ts" not in text, f"{path.name} builds a timestamp-only id"
        assert "`r:${remote}" not in text, f"{path.name} builds a remote id"


def test_seq_is_dense_and_monotonic(wakey_home) -> None:
    directory = state.make_job_dir()
    for _ in range(3):
        events.append(directory, "finished", status="success")
    seqs = [event["seq"] for event in events.read_all(directory)]
    assert seqs == [1, 2, 3]
    assert events.last_event(directory)["seq"] == 3


def test_cursor_delivers_each_event_once(wakey_home) -> None:
    directory = state.make_job_dir()
    for status in ("success", "failed", "timeout"):
        events.append(directory, "finished", status=status)

    delivered = []
    for _ in range(3):
        found = events.wait_for_event("consumer-a", timeout=0)
        assert found is not None
        delivered.append(found[1]["status"])
    assert delivered == ["success", "failed", "timeout"]
    assert events.wait_for_event("consumer-a", timeout=0) is None


def test_cursors_are_per_consumer(wakey_home) -> None:
    directory = state.make_job_dir()
    events.append(directory, "finished", status="success")
    assert events.wait_for_event("a", timeout=0)[1]["seq"] == 1
    assert events.wait_for_event("b", timeout=0)[1]["seq"] == 1


def test_wait_returns_none_after_deadline(wakey_home) -> None:
    state.make_job_dir()
    assert events.wait_for_event("slow", timeout=0.2) is None


def test_cross_job_delivery_order(wakey_home) -> None:
    first = state.make_job_dir()
    second = state.make_job_dir()
    events.append(first, "finished", status="success")
    events.append(second, "finished", status="failed")
    seen = [events.wait_for_event("c", timeout=0)[0].name for _ in range(2)]
    assert set(seen) == {first.name, second.name}


def test_job_scope_does_not_steal_other_jobs(wakey_home) -> None:
    target = state.make_job_dir()
    other = state.make_job_dir()
    events.append(other, "finished", status="success")
    events.append(target, "finished", status="failed")

    found = events.wait_for_event("scoped", timeout=0, jobs=[target])
    assert found is not None and found[0] == target
    # the other job's event was not marked delivered for this consumer
    rest = events.wait_for_event("scoped", timeout=0)
    assert rest is not None and rest[0] == other
    assert events.wait_for_event("scoped", timeout=0) is None


def test_type_filter_skips_started_events(wakey_home) -> None:
    directory = state.make_job_dir()
    events.append(directory, "started")
    events.append(directory, "finished", status="success")
    found = events.wait_for_event("typed", timeout=0, types={"finished"})
    assert found is not None and found[1]["type"] == "finished"
