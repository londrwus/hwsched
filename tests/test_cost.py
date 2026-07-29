"""Cost estimator tests. Uses the Modal-derived capabilities as the reference."""

from __future__ import annotations

import pytest

from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost
from hwsched.spec import HistorySignals, ResourcePlan
from hwsched.spec.enums import Device


@pytest.fixture
def caps():
    return modal_capabilities()


def test_cpu_sweep_is_cheap_and_ordered(caps):
    plan = ResourcePlan(
        device=Device.cpu,
        cpu_cores=2.0,
        memory_mib=4096,
        n_tasks=18,
        chunk_size=3,
        n_workers=6,
        waves=1,
        est_task_time_s=10.0,
        confidence=1.0,
        preemptible=True,
    )
    est = estimate_cost(plan, caps, safety_multiplier=1.2)
    # 18 tasks * 10s compute + 6 invocations * 3s cold start = 180 + 18 = 198 container-s
    # rate = (0.0000131*2 + 0.00000222*4) = 3.508e-5 $/s ; *198 ~= 0.006946
    assert est.expected == pytest.approx(0.006946, rel=1e-3)
    assert est.low < est.expected < est.high
    # confidence 1.0 -> high = expected * safety exactly
    assert est.high == pytest.approx(est.expected * 1.2, rel=1e-6)
    # breakdown components sum to expected
    assert est.breakdown.total == pytest.approx(est.expected, rel=1e-6)
    assert est.breakdown.gpu == 0.0


def test_wall_clock_uses_waves(caps):
    plan = ResourcePlan(
        device=Device.cpu, cpu_cores=1, memory_mib=2048,
        n_tasks=20, chunk_size=1, n_workers=10, waves=2, est_task_time_s=5.0,
    )
    est = estimate_cost(plan, caps)
    # per-container runtime = 1*5 + 3 (cpu cold start) = 8 ; 2 waves => 16s wall clock
    assert est.duration_s == pytest.approx(16.0, rel=1e-6)


def test_gpu_plan_prices_the_gpu(caps):
    plan = ResourcePlan(
        device=Device.gpu, gpu_type="L4", gpu_count=1, cpu_cores=1, memory_mib=8192,
        n_tasks=1, chunk_size=1, n_workers=1, est_task_time_s=3600.0, confidence=0.8,
    )
    est = estimate_cost(plan, caps)
    l4 = caps.gpu_by_name("L4").usd_per_s  # 0.000222
    # dominant term: gpu rate * 3600s of compute
    assert est.breakdown.gpu == pytest.approx(l4 * 3600, rel=1e-6)
    assert est.expected > est.breakdown.gpu  # cpu+mem+coldstart add a little


def test_non_preemptible_triples_cost(caps):
    base = ResourcePlan(device=Device.gpu, gpu_type="T4", gpu_count=1, cpu_cores=1,
                        memory_mib=4096, n_tasks=1, est_task_time_s=100.0, confidence=1.0,
                        preemptible=True)
    guaranteed = base.with_changes(preemptible=False)
    e1 = estimate_cost(base, caps)
    e2 = estimate_cost(guaranteed, caps)
    assert e2.expected == pytest.approx(3.0 * e1.expected, rel=1e-6)


def test_region_pin_multiplier(caps):
    base = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=1,
                        est_task_time_s=100.0, confidence=1.0, preemptible=True)
    pinned = base.with_changes(region="us-west")
    assert estimate_cost(pinned, caps).expected == pytest.approx(
        1.75 * estimate_cost(base, caps).expected, rel=1e-6
    )


def test_history_runtime_repriced_at_current_rates(caps):
    # planner guess is ignored in favor of the MEASURED runtime, priced at current rates
    plan = ResourcePlan(device=Device.cpu, cpu_cores=2, memory_mib=4096, n_tasks=100,
                        chunk_size=10, n_workers=10, est_task_time_s=999.0, preemptible=True)
    hist = HistorySignals(n_runs=5, mean_task_time_s=20.0)
    est = estimate_cost(plan, caps, history=hist)
    assert est.from_history is True
    rate = 0.0000131 * 2 + 0.00000222 * 4  # 3.508e-5 $/s per container
    # compute 100*20=2000s + coldstart 10 containers * 3s = 30s -> 2030 billed container-s
    assert est.expected == pytest.approx(rate * 2030, rel=1e-6)
    assert est.breakdown.total == pytest.approx(est.expected, rel=1e-6)


def test_history_runtime_applies_current_multipliers(caps):
    # REGRESSION (critical finding #1): a measured runtime must be re-priced at the CURRENT
    # plan's multipliers, so opting into non-preemptible (3x) is NOT hidden by cheap history.
    base = ResourcePlan(device=Device.gpu, gpu_type="A100-80GB", gpu_count=1, cpu_cores=2,
                        memory_mib=8192, n_tasks=100, chunk_size=10, n_workers=10,
                        est_task_time_s=999.0, confidence=1.0, preemptible=True)
    hist = HistorySignals(n_runs=5, mean_task_time_s=30.0)  # rolled up from cheap preemptible runs
    guaranteed = base.with_changes(preemptible=False)  # user opts into 3x guaranteed execution
    e_base = estimate_cost(base, caps, history=hist)
    e_guaranteed = estimate_cost(guaranteed, caps, history=hist)
    assert e_guaranteed.expected == pytest.approx(3.0 * e_base.expected, rel=1e-6)
    assert e_guaranteed.high == pytest.approx(3.0 * e_base.high, rel=1e-6)  # not hidden by history


def test_lower_confidence_widens_the_range(caps):
    lo = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=1,
                     est_task_time_s=100.0, confidence=0.4)
    hi = lo.with_changes(confidence=1.0)
    e_lo = estimate_cost(lo, caps)
    e_hi = estimate_cost(hi, caps)
    # same expected, but low-confidence 'high' is more conservative
    assert e_lo.expected == pytest.approx(e_hi.expected, rel=1e-6)
    assert e_lo.high > e_hi.high
