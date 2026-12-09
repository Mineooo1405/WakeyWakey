"""Append-only events: dense seq numbers and deliver-once cursors."""
from wakey import events, state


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
