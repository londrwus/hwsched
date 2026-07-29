"""End-to-end Phase 1 slice via FakeProvider: profile -> plan -> cost -> guard ->
submit -> telemetry -> ledger, with no Modal SDK and no credentials."""

from __future__ import annotations

import pytest

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import OnDemandRunner
from hwsched.spec import JobSpec
from hwsched.spec.enums import BudgetDecision, Device, JobState, WorkloadType
from hwsched.store.sqlite import SqliteStore


@pytest.fixture
def runner():
    return OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), SqliteStore(":memory:"))


def test_plan_sweep_is_cpu_and_approved(runner, sweep_spec):
    report = runner.plan(sweep_spec)
    assert report.plan.device is Device.cpu
    assert report.plan.gpu_type is None
    assert report.outcome.decision is BudgetDecision.approve
    assert not report.refused
    assert report.cost.expected < 1.0  # cheap sweep
    assert report.plan.rationale


def test_run_sweep_end_to_end_records_telemetry_and_ledger(runner, sweep_spec):
    res = runner.run(sweep_spec)
    assert res.submitted is True
    assert res.status is JobState.succeeded
    assert res.actual_cost_usd is not None
    assert res.run_record is not None
    assert res.handle is not None

    ledger = runner.store.ledger_state()
    # spend reconciled to the actual cost; commitment released
    assert ledger.spent_this_month == pytest.approx(res.actual_cost_usd)
    assert ledger.committed == pytest.approx(0.0)

    # history now available for this signature
    hist = runner.store.lookup_history(sweep_spec.signature())
    assert hist.n_runs == 1


def test_run_collect_results_populates_results(runner):
    # collect_results=True pulls the fan-out's per-task return values onto RunResult.results.
    # The fake echoes the index task_inputs, so a 4-task job returns [0, 1, 2, 3].
    spec = JobSpec(name="collect", entrypoint="mod:fn",
                   workload=WorkloadType.param_sweep, n_tasks=4)
    res = runner.run(spec, collect_results=True)
    assert res.status is JobState.succeeded
    assert res.results == [0, 1, 2, 3]


def test_run_without_collect_leaves_results_none(runner):
    spec = JobSpec(name="no-collect", entrypoint="mod:fn",
                   workload=WorkloadType.param_sweep, n_tasks=4)
    res = runner.run(spec)  # default: no fc.get() round-trip
    assert res.status is JobState.succeeded
    assert res.results is None


def test_idempotent_skip_then_force_rerun(runner, sweep_spec):
    first = runner.run(sweep_spec)
    assert first.submitted is True
    second = runner.run(sweep_spec)
    assert second.submitted is False
    assert "idempotent" in (second.message or "")
    assert second.status is JobState.succeeded
    forced = runner.run(sweep_spec, force=True)
    assert forced.submitted is True


def test_dry_run_never_submits(runner, sweep_spec):
    res = runner.run(sweep_spec, dry_run=True)
    assert res.submitted is False
    assert res.dry_run is True
    assert res.actual_cost_usd is None


def test_budget_refuses_unaffordable_gpu_job(runner):
    spec = JobSpec(
        name="too-big-train",
        entrypoint="models.big:train",
        workload="ml_train_dnn",
        framework="pytorch",
        budget={"max_usd": 0.01},  # far below any GPU-hour
    )
    report = runner.plan(spec)
    assert report.plan.device is Device.gpu
    assert report.refused
    res = runner.run(spec)
    assert res.submitted is False
    assert res.status is JobState.deferred
    assert "REFUSED" in (res.message or "")


def test_montecarlo_runs_cheaply(runner, montecarlo_spec):
    res = runner.run(montecarlo_spec)
    assert res.submitted is True
    assert res.status is JobState.succeeded
    assert res.plan.device is Device.cpu
    assert res.actual_cost_usd is not None
    assert res.actual_cost_usd < montecarlo_spec.budget.max_usd  # under the $0.50 cap


def test_runner_without_store_still_plans_and_runs(sweep_spec):
    # no store -> ledger comes from config defaults; still fully functional
    runner = OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=None)
    report = runner.plan(sweep_spec)
    assert report.outcome.decision is BudgetDecision.approve
    res = runner.run(sweep_spec)
    assert res.submitted is True
    assert res.status is JobState.succeeded
