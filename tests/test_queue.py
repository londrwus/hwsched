"""Priority-queue store tests: persistence, state filtering, lifecycle (docs/06 section 2)."""

from __future__ import annotations

from hwsched.spec import JobSpec, QueueEntry
from hwsched.spec.enums import JobState
from hwsched.store.sqlite import SqliteStore


def _spec(name: str = "j", priority: int = 0, deadline: str | None = None) -> JobSpec:
    data: dict = {"name": name, "entrypoint": "m:f", "workload": "param_sweep", "priority": priority}
    if deadline is not None:
        data["deadline"] = deadline
    return JobSpec.model_validate(data)


def test_enqueue_and_get_roundtrip():
    store = SqliteStore(":memory:")
    entry = QueueEntry.of(_spec("a", priority=3, deadline="1h"))
    store.enqueue(entry)
    got = store.get_queue_entry(entry.id)
    assert got is not None
    assert got.spec.name == "a"
    assert got.priority == 3
    assert got.deadline_s == 3600
    assert got.state is JobState.queued


def test_list_queue_filters_by_state():
    store = SqliteStore(":memory:")
    pending_entry = QueueEntry.of(_spec("a"))
    active_entry = QueueEntry.of(_spec("b"))
    store.enqueue(pending_entry)
    store.enqueue(active_entry)
    active_entry.touch(state=JobState.running)
    store.update_queue_entry(active_entry)

    assert [e.spec.name for e in store.pending_entries()] == ["a"]
    assert [e.spec.name for e in store.active_entries()] == ["b"]
    assert len(store.list_queue()) == 2


def test_update_persists_state_change():
    store = SqliteStore(":memory:")
    entry = QueueEntry.of(_spec("a"))
    store.enqueue(entry)
    entry.touch(state=JobState.succeeded)
    store.update_queue_entry(entry)

    reloaded = store.get_queue_entry(entry.id)
    assert reloaded is not None and reloaded.state is JobState.succeeded
    assert store.pending_entries() == []


def test_queue_survives_reopen(tmp_path):
    path = str(tmp_path / "q.db")
    store = SqliteStore(path)
    entry = QueueEntry.of(_spec("persisted", priority=7))
    store.enqueue(entry)
    store.close()

    reopened = SqliteStore(path)
    got = reopened.get_queue_entry(entry.id)
    assert got is not None and got.priority == 7
    assert [e.spec.name for e in reopened.pending_entries()] == ["persisted"]


def test_empty_state_filter_returns_empty():
    store = SqliteStore(":memory:")
    store.enqueue(QueueEntry.of(_spec("a")))
    assert store.list_queue(states=[]) == []


def test_get_missing_entry_is_none():
    store = SqliteStore(":memory:")
    assert store.get_queue_entry("nope") is None
