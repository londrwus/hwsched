"""Budget guard tests: approve / downgrade ladder / refuse, committed accounting."""

from __future__ import annotations

import pytest

from hwsched.budget import BudgetGuard
from hwsched.config import BudgetConfig, HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost
from hwsched.spec import ResourcePlan
from hwsched.spec.enums import BudgetDecision, Device
from hwsched.store.base import LedgerState


@pytest.fixture
def caps():
    return modal_capabilities()


@pytest.fixture
def reest(caps):
    return lambda p: estimate_cost(p, caps, safety_multiplier=1.2)


def _ledger(spent=0.0, committed=0.0, monthly=30.0, reserve=3.0):
    return LedgerState(
        window="2026-07",
        monthly_budget_usd=monthly,
        reserve_usd=reserve,
        spent_this_month=spent,
        committed=committed,
    )


def _gpu_plan(gpu="T4", preemptible=True, task_time=3600.0):
    return ResourcePlan(
        device=Device.gpu, gpu_type=gpu, gpu_count=1, gpu_mem_gb_needed=16.0,
        cpu_cores=1, memory_mib=4096, n_tasks=1, chunk_size=1, n_workers=1,
        est_task_time_s=task_time, confidence=1.0, preemptible=preemptible,
    )


def test_approve_when_cheap(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = ResourcePlan(device=Device.cpu, cpu_cores=2, memory_mib=4096, n_tasks=18,
                        chunk_size=3, n_workers=6, est_task_time_s=10.0, confidence=1.0)
    est = reest(plan)
    out = guard.evaluate(plan, est, _ledger(), reestimate=reest)
    assert out.decision is BudgetDecision.approve
    assert out.approved


def test_downgrade_enables_preemptible(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = _gpu_plan(gpu="T4", preemptible=False)  # 3x non-preemptible
    est = reest(plan)
    # job cap between preemptible-high and non-preemptible-high
    out = guard.evaluate(plan, est, _ledger(), reestimate=reest, job_budget_max_usd=1.0)
    assert out.decision is BudgetDecision.downgrade
    assert out.plan.preemptible is True
    assert out.plan.downgraded is True
    assert out.estimate.high <= 1.0
    assert "preemptible" in out.message


def test_downgrade_steps_down_gpu_ladder(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = _gpu_plan(gpu="H100", preemptible=True)
    est = reest(plan)
    out = guard.evaluate(plan, est, _ledger(), reestimate=reest, job_budget_max_usd=1.0)
    assert out.decision is BudgetDecision.downgrade
    assert out.plan.device is Device.gpu
    # stepped to a cheaper GPU than H100
    assert caps.gpu_by_name(out.plan.gpu_type_primary).usd_per_s < caps.gpu_by_name("H100").usd_per_s
    assert out.estimate.high <= 1.0


def test_refuse_when_nothing_fits(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = _gpu_plan(gpu="H100", preemptible=True)
    est = reest(plan)
    out = guard.evaluate(plan, est, _ledger(), reestimate=reest, job_budget_max_usd=0.10)
    assert out.decision is BudgetDecision.refuse
    assert not out.approved
    assert "REFUSED" in out.message
    assert "CPU" in out.message  # suggests GPU->CPU


def test_committed_reduces_available_budget(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = _gpu_plan(gpu="T4", preemptible=True)  # ~$0.81 high
    est = reest(plan)
    # remaining = 30 - 0 - 28.5 - 3 = -1.5 -> refuse even though plan is cheap
    out = guard.evaluate(plan, est, _ledger(committed=28.5), reestimate=reest, job_budget_max_usd=5.0)
    assert out.decision is BudgetDecision.refuse


def test_allow_overage_relaxes_monthly_but_keeps_job_cap(caps, reest):
    cfg = HwschedConfig(budget=BudgetConfig(allow_overage=True, per_job_max_usd=5.0))
    guard = BudgetGuard(cfg, caps)
    plan = _gpu_plan(gpu="T4", preemptible=True)  # ~$0.81
    est = reest(plan)
    # monthly fully spent, but overage allowed + within job cap -> approve
    out = guard.evaluate(plan, est, _ledger(spent=30.0), reestimate=reest)
    assert out.decision is BudgetDecision.approve
    # the per-job cap (kill switch) still binds under overage: an H100 at $4.87 high
    # exceeds a $1 job cap, so the guard must downgrade/refuse rather than approve.
    big = _gpu_plan(gpu="H100", preemptible=True)
    out2 = guard.evaluate(big, reest(big), _ledger(spent=30.0), reestimate=reest, job_budget_max_usd=1.0)
    assert out2.decision in (BudgetDecision.downgrade, BudgetDecision.refuse)


def test_conservative_mode_flag_near_cap(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    plan = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=1,
                        est_task_time_s=1.0, confidence=1.0)
    est = reest(plan)
    out = guard.evaluate(plan, est, _ledger(spent=28.7), reestimate=reest)
    assert out.conservative_mode is True


def test_scope_cut_only_with_opt_in(caps, reest):
    guard = BudgetGuard(HwschedConfig.defaults(), caps)
    # a big CPU sweep whose only remaining lever is scope
    plan = ResourcePlan(device=Device.cpu, cpu_cores=2, memory_mib=4096, n_tasks=2000,
                        chunk_size=1, n_workers=100, est_task_time_s=120.0, confidence=1.0,
                        preemptible=True)
    est = reest(plan)
    # without opt-in -> refuse (never silently cut scope)
    out = guard.evaluate(plan, est, _ledger(), reestimate=reest, job_budget_max_usd=1.0,
                         allow_scope_cut=False)
    assert out.decision is BudgetDecision.refuse
    # with opt-in, scope cut may bring it under
    out2 = guard.evaluate(plan, est, _ledger(), reestimate=reest, job_budget_max_usd=1.0,
                          allow_scope_cut=True)
    assert out2.decision in (BudgetDecision.downgrade, BudgetDecision.refuse)
    if out2.decision is BudgetDecision.downgrade:
        assert out2.plan.n_tasks < plan.n_tasks
