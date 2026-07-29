"""Recurring-scheduler tests: add, due detection, tick, catch-up, budget-defer (docs/06 s3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import Dispatcher, RecurringScheduler
from hwsched.spec import JobSpec
from hwsched.spec.enums import CatchupPolicy, JobState
from hwsched.store.sqlite import SqliteStore

T0 = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)


def _spec(name: str = "nightly", schedule: str | None = "1h") -> JobSpec:
    data: dict = {"name": name, "entrypoint": "m:f", "workload": "param_sweep"}
    if schedule is not None:
        data["schedule"] = schedule
    return JobSpec.model_validate(data)


def _scheduler(tmp_path, *, monthly: float = 30.0):
    store = SqliteStore(str(tmp_path / "s.db"), monthly_budget_usd=monthly, reserve_usd=0.0)
    return RecurringScheduler(HwschedConfig.defaults(), store), store


def test_add_requires_schedule(tmp_path):
    sched, _ = _scheduler(tmp_path)
    with pytest.raises(ValueError, match="no `schedule`"):
        sched.add(_spec(schedule=None))


def test_add_computes_next_run(tmp_path):
    sched, store = _scheduler(tmp_path)
    s = sched.add(_spec(schedule="6h"), now=T0)
    assert s.next_run == (T0 + timedelta(hours=6)).isoformat()
    assert store.get_schedule(s.id) is not None  # persisted


def test_not_due_before_next_run(tmp_path):
    sched, _ = _scheduler(tmp_path)
    sched.add(_spec(schedule="6h"), now=T0)
    assert sched.due(now=T0 + timedelta(hours=1)) == []


def test_tick_enqueues_and_advances(tmp_path):
    sched, store = _scheduler(tmp_path)
    s = sched.add(_spec("hourly", "1h"), now=T0)

    report = sched.tick(now=T0 + timedelta(hours=1, minutes=1))
    assert report.fired == [s.id]
    assert len(report.enqueued) == 1
    assert len(store.pending_entries()) == 1  # a run was queued

    advanced = store.get_schedule(s.id)
    assert advanced.last_run is not None
    assert datetime.fromisoformat(advanced.next_run) > T0 + timedelta(hours=1)
    assert advanced.runs_count == 1


def test_backfill_enqueues_every_missed_tick(tmp_path):
    sched, store = _scheduler(tmp_path)
    sched.add(_spec("hourly", "1h"), now=T0, catchup=CatchupPolicy.backfill)
    # Three hours later with no ticks in between -> 3 missed fires.
    report = sched.tick(now=T0 + timedelta(hours=3))
    assert len(report.enqueued) == 3
    assert len(store.pending_entries()) == 3


def test_skip_collapses_missed_ticks_to_one(tmp_path):
    sched, store = _scheduler(tmp_path)
    sched.add(_spec("hourly", "1h"), now=T0, catchup=CatchupPolicy.skip)
    report = sched.tick(now=T0 + timedelta(hours=3))
    assert len(report.enqueued) == 1
    assert len(store.pending_entries()) == 1


def test_materialized_runs_have_distinct_idempotency_keys(tmp_path):
    sched, store = _scheduler(tmp_path)
    sched.add(_spec("hourly", "1h"), now=T0, catchup=CatchupPolicy.backfill)
    sched.tick(now=T0 + timedelta(hours=3))
    keys = {e.spec.idempotency_key for e in store.pending_entries()}
    assert len(keys) == 3  # one distinct key per fire -> distinct runs


def test_schedule_survives_reopen(tmp_path):
    path = str(tmp_path / "s.db")
    store = SqliteStore(path)
    RecurringScheduler(HwschedConfig.defaults(), store).add(_spec("keep", "6h"), now=T0)
    store.close()

    reopened = SqliteStore(path)
    scheds = reopened.list_schedules()
    assert len(scheds) == 1 and scheds[0].spec.name == "keep"


def test_tick_then_dispatch_runs_the_recurring_job(tmp_path):
    sched, store = _scheduler(tmp_path)
    sched.add(_spec("hourly", "1h"), now=T0)
    sched.tick(now=T0 + timedelta(hours=1, minutes=1))

    dispatcher = Dispatcher(HwschedConfig.defaults(), FakeProvider(), store)
    report = dispatcher.run_until_idle()
    assert len(report.completed) == 1
    assert store.ledger_state().spent_this_month > 0.0


def test_recurring_run_is_budget_deferred_when_broke(tmp_path):
    sched, store = _scheduler(tmp_path, monthly=0.0)  # no budget
    sched.add(_spec("hourly", "1h"), now=T0)
    sched.tick(now=T0 + timedelta(hours=1, minutes=1))

    dispatcher = Dispatcher(HwschedConfig.defaults(), FakeProvider(), store)
    dispatcher.run_until_idle()
    entry = store.pending_entries()[0]
    assert entry.state is JobState.deferred  # auto-deferred, not run
    assert store.ledger_state().spent_this_month == 0.0
