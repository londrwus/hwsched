"""Dispatcher tests: admission control under caps + budget, ordering, backpressure, reap.

Uses a ``HoldingProvider`` whose jobs report ``running`` until released, so admitted
jobs actually occupy workspace capacity across ticks -- that is what makes cap-based
deferral (the core Phase 2 invariant) observable.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import Dispatcher
from hwsched.spec import Capabilities, JobSpec, JobStatus, QueueEntry
from hwsched.spec.enums import ErrorClass, JobState
from hwsched.store.sqlite import SqliteStore


class HoldingProvider(FakeProvider):
    """FakeProvider whose submitted jobs stay ``running`` until ``holding`` is cleared."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.holding = True

    def status(self, handle) -> JobStatus:
        base = super().status(handle)
        if self.holding:
            return JobStatus(
                state=JobState.running,
                total_tasks=base.total_tasks,
                completed_tasks=0,
                running_workers=handle.n_workers,
            )
        return base


# --------------------------------------------------------------------------- #
# spec + dispatcher builders
# --------------------------------------------------------------------------- #
def _cpu_spec(name: str, priority: int = 0, deadline: str | None = None) -> JobSpec:
    data: dict = {"name": name, "entrypoint": "m:f", "workload": "param_sweep", "priority": priority}
    if deadline is not None:
        data["deadline"] = deadline
    return JobSpec.model_validate(data)


def _gpu_spec(name: str, priority: int = 0) -> JobSpec:
    return JobSpec.model_validate(
        {
            "name": name,
            "entrypoint": "m:train",
            "workload": "ml_train_dnn",
            "framework": "pytorch",
            "priority": priority,
            "resources": {"device": "gpu", "gpu_type": "T4", "gpu_count": 1},
        }
    )


def _build(
    tmp_path,
    *,
    caps: Capabilities | None = None,
    monthly: float = 30.0,
    reserve: float = 0.0,
    holding: bool = True,
    config: HwschedConfig | None = None,
) -> tuple[Dispatcher, SqliteStore, HoldingProvider]:
    cfg = config or HwschedConfig.defaults()
    store = SqliteStore(str(tmp_path / "d.db"), monthly_budget_usd=monthly, reserve_usd=reserve)
    provider = HoldingProvider(cfg, capabilities=caps)
    provider.holding = holding
    return Dispatcher(cfg, provider, store), store, provider


# --------------------------------------------------------------------------- #
# admission control
# --------------------------------------------------------------------------- #
def test_admission_respects_gpu_cap(tmp_path):
    caps = modal_capabilities().model_copy(update={"max_gpu_concurrency": 2})
    disp, store, provider = _build(tmp_path, caps=caps)
    for i, prio in enumerate([1, 2, 3]):
        disp.enqueue(_gpu_spec(f"g{i}", priority=prio))

    report = disp.tick()
    assert len(report.admitted) == 2  # only 2 GPUs free
    assert len(report.deferred) >= 1
    used_gpu = sum(e.plan.concurrent_gpus for e in store.active_entries() if e.plan)
    assert used_gpu <= 2  # never overshoot the cap

    # Release the running jobs; the next tick reaps them and admits the held one.
    provider.holding = False
    report2 = disp.tick()
    assert len(report2.reaped) == 2
    assert store.pending_entries() == []
    assert all(e.state is JobState.succeeded for e in store.list_queue())


def test_admission_respects_container_cap(tmp_path):
    caps = modal_capabilities().model_copy(update={"max_container_concurrency": 2})
    disp, store, _ = _build(tmp_path, caps=caps)
    for i in range(3):
        disp.enqueue(_cpu_spec(f"c{i}", priority=i))

    report = disp.tick()
    assert len(report.admitted) == 2
    used = sum(e.plan.concurrent_containers for e in store.active_entries() if e.plan)
    assert used <= 2


def test_budget_guard_blocks_admission(tmp_path):
    # Zero budget -> every job is refused/deferred, nothing is admitted or committed.
    disp, store, _ = _build(tmp_path, monthly=0.0)
    for i in range(2):
        disp.enqueue(_gpu_spec(f"g{i}", priority=i))

    report = disp.tick()
    assert report.admitted == []
    assert len(report.deferred) == 2
    assert store.ledger_state().committed == 0.0


def test_admits_in_priority_order(tmp_path):
    caps = modal_capabilities().model_copy(update={"max_gpu_concurrency": 1})
    disp, store, _ = _build(tmp_path, caps=caps)
    disp.enqueue(_gpu_spec("low", priority=1))
    disp.enqueue(_gpu_spec("high", priority=9))
    disp.enqueue(_gpu_spec("mid", priority=5))

    disp.tick()
    active = store.active_entries()
    assert len(active) == 1
    assert active[0].spec.name == "high"  # only the top priority fits the single GPU slot


def test_aging_bumps_long_waiting_job(tmp_path):
    cfg = HwschedConfig.model_validate({"scheduler": {"aging_period_s": 1.0}})
    store = SqliteStore(str(tmp_path / "a.db"))
    disp = Dispatcher(cfg, HoldingProvider(cfg), store)

    old = QueueEntry.of(_cpu_spec("old", priority=0))
    old.enqueued_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    fresh = QueueEntry.of(_cpu_spec("fresh", priority=3))
    store.enqueue(old)
    store.enqueue(fresh)

    ordered = disp._ordered_pending()
    # An hour of aging at +1/s dwarfs the priority gap of 3 -> the old job leads.
    assert ordered[0].spec.name == "old"


# --------------------------------------------------------------------------- #
# end-to-end + lifecycle
# --------------------------------------------------------------------------- #
def test_fifty_jobs_drain_within_caps_and_budget(tmp_path):
    disp, store, _ = _build(tmp_path, monthly=30.0, holding=False)
    for i in range(50):
        disp.enqueue(_cpu_spec(f"j{i}", priority=i % 5))

    report = disp.run_until_idle()
    ledger = store.ledger_state()
    assert ledger.spent_this_month <= 30.0  # never overspend
    assert ledger.committed == 0.0  # everything reconciled
    succeeded = [e for e in store.list_queue() if e.state is JobState.succeeded]
    assert len(succeeded) == 50
    assert len(report.completed) == 50


def test_deadline_risk_surfaces_warning(tmp_path):
    disp, _, _ = _build(tmp_path)
    disp.enqueue(_cpu_spec("tight", priority=0, deadline="1s"))
    report = disp.tick()
    assert any("deadline" in w for w in report.warnings)


def test_cancel_running_entry_releases_budget(tmp_path):
    disp, store, _ = _build(tmp_path)
    entry = disp.enqueue(_gpu_spec("g", priority=1))

    disp.tick()  # admit -> running, commits the estimate
    running = store.get_queue_entry(entry.id)
    assert running is not None and running.state is JobState.running
    assert store.ledger_state().committed > 0.0

    assert disp.cancel(entry.id) is True
    canceled = store.get_queue_entry(entry.id)
    assert canceled is not None and canceled.state is JobState.canceled
    assert store.ledger_state().committed == 0.0


def test_cancel_unknown_entry_is_false(tmp_path):
    disp, _, _ = _build(tmp_path)
    assert disp.cancel("does-not-exist") is False


def test_duplicate_submission_is_idempotent(tmp_path):
    disp, store, _ = _build(tmp_path, holding=False)
    disp.enqueue(_cpu_spec("dup"))
    disp.run_until_idle()
    spent_after_first = store.ledger_state().spent_this_month
    assert spent_after_first > 0.0

    disp.enqueue(_cpu_spec("dup"))  # identical spec -> same idempotency key
    disp.run_until_idle()
    # The second run is an idempotent skip: no additional spend.
    assert store.ledger_state().spent_this_month == pytest.approx(spent_after_first)


# --------------------------------------------------------------------------- #
# failure classification + retry/escalation ladders (docs/08 A1, D2)
# --------------------------------------------------------------------------- #
class _CountingFailProvider(FakeProvider):
    """Fails with ``fail_class`` for the first ``fail_times`` runs, then succeeds.
    Records the memory of every submitted plan (to observe OOM escalation)."""

    def __init__(self, *args, fail_class: ErrorClass, fail_times: int, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._fail_class = fail_class
        self._fail_times = fail_times
        self._runs = 0
        self.submitted_mem: list[int] = []

    def submit(self, pjob):
        self._runs += 1
        self.submitted_mem.append(pjob.plan.memory_mib)
        self._fail_with = self._fail_class if self._runs <= self._fail_times else None
        return super().submit(pjob)


def _with_provider(tmp_path, provider, *, monthly: float = 30.0):
    store = SqliteStore(str(tmp_path / "r.db"), monthly_budget_usd=monthly, reserve_usd=0.0)
    return Dispatcher(HwschedConfig.defaults(), provider, store), store


def test_transient_failure_retries_then_succeeds(tmp_path):
    provider = _CountingFailProvider(fail_class=ErrorClass.transient, fail_times=1)
    disp, store = _with_provider(tmp_path, provider)
    entry = disp.enqueue(_cpu_spec("flaky", priority=1))

    report = disp.run_until_idle()
    final = store.get_queue_entry(entry.id)
    assert final is not None and final.state is JobState.succeeded
    assert final.attempts == 2  # one failed run + one successful retry
    assert len(report.retried) == 1


def test_transient_failure_respects_retry_budget(tmp_path):
    provider = _CountingFailProvider(fail_class=ErrorClass.transient, fail_times=99)
    disp, store = _with_provider(tmp_path, provider)
    entry = disp.enqueue(_cpu_spec("always_flaky"))  # spec.retries defaults to 2

    report = disp.run_until_idle()
    final = store.get_queue_entry(entry.id)
    assert final is not None and final.state is JobState.failed
    assert final.attempts == 3  # 1 initial + 2 retries
    assert len(report.retried) == 2
    assert "exhausted" in (final.message or "")


def test_deterministic_failure_is_not_retried(tmp_path):
    provider = FakeProvider(fail_with=ErrorClass.deterministic)
    disp, store = _with_provider(tmp_path, provider)
    entry = disp.enqueue(_cpu_spec("buggy"))

    report = disp.run_until_idle()
    final = store.get_queue_entry(entry.id)
    assert final is not None and final.state is JobState.failed
    assert final.attempts == 1  # failed once, never retried (would burn budget)
    assert report.retried == []
    assert "not retrying" in (final.message or "")


def test_oom_escalates_memory_then_succeeds(tmp_path):
    provider = _CountingFailProvider(fail_class=ErrorClass.oom, fail_times=1)
    disp, store = _with_provider(tmp_path, provider)
    entry = disp.enqueue(_cpu_spec("hungry"))

    report = disp.run_until_idle()
    final = store.get_queue_entry(entry.id)
    assert final is not None and final.state is JobState.succeeded
    assert final.oom_retries == 1
    assert len(provider.submitted_mem) == 2
    assert provider.submitted_mem[1] > provider.submitted_mem[0]  # memory escalated on retry
    assert len(report.retried) == 1


def test_oom_fails_after_ladder_exhausted(tmp_path):
    provider = _CountingFailProvider(fail_class=ErrorClass.oom, fail_times=99)
    disp, store = _with_provider(tmp_path, provider)
    entry = disp.enqueue(_cpu_spec("oom_forever"))

    disp.run_until_idle()
    final = store.get_queue_entry(entry.id)
    assert final is not None and final.state is JobState.failed
    assert final.oom_retries == 2  # ladder length is [1.5, 2.5]
    assert len(provider.submitted_mem) == 3  # original + 2 escalated attempts
    assert provider.submitted_mem[2] > provider.submitted_mem[1] > provider.submitted_mem[0]
    assert "oom" in (final.last_error or "").lower()
