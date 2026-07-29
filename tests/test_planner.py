"""Rule-engine tests (table-driven, no I/O). Signals are built directly so the planner
suite does not depend on the profiler."""

from __future__ import annotations

import pytest

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.planner import plan_resources
from hwsched.spec import (
    DeclaredSignals,
    HistorySignals,
    ResourceOverrides,
    Signals,
    StaticSignals,
)
from hwsched.spec.enums import Device, Objective, Precision, WorkloadType


@pytest.fixture
def caps():
    return modal_capabilities()


@pytest.fixture
def config():
    return HwschedConfig.defaults()


def _signals(
    workload,
    *,
    framework=None,
    precision=Precision.auto,
    size_gb=0.0,
    rows=None,
    n_tasks=1,
    has_grid=False,
    objective=Objective.balanced,
    deadline_s=None,
    overrides=None,
    gpu_frameworks=(),
    history=None,
    base_confidence=0.7,
    preemptible=None,
    region=None,
):
    declared = DeclaredSignals(
        workload=workload,
        framework=framework,
        precision=precision,
        data_size_gb=size_gb,
        data_rows=rows,
        n_tasks=n_tasks,
        has_grid=has_grid,
        objective=objective,
        deadline_s=deadline_s,
        overrides=overrides or ResourceOverrides(),
        preemptible=preemptible,
        region=region,
    )
    static = StaticSignals(
        gpu_frameworks=list(gpu_frameworks),
        device_hint=Device.gpu if gpu_frameworks else None,
    )
    return Signals(
        declared=declared,
        static=static,
        history=history or HistorySignals(),
        base_confidence=base_confidence,
    )


# --------------------------------------------------------------------------- #
def test_sma_sweep_is_cpu_fanout(caps, config):
    s = _signals(WorkloadType.param_sweep, framework="vectorbt", size_gb=2.0, n_tasks=18,
                 has_grid=True, deadline_s=3600)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu
    assert plan.gpu_type is None and plan.gpu_count == 0
    assert plan.n_tasks == 18
    assert 1 < plan.n_workers <= 100
    assert plan.chunk_size * plan.n_workers * plan.waves >= 18  # covers all tasks
    assert plan.preemptible is True
    assert plan.cpu_cores == 2.0
    assert plan.memory_mib > 512
    assert plan.rationale  # explained
    assert plan.est_task_time_s and plan.est_task_time_s > 0


def test_montecarlo_max_throughput_cpu(caps, config):
    s = _signals(WorkloadType.monte_carlo, framework="numpy", size_gb=0.1, n_tasks=20,
                 objective=Objective.max_throughput)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu
    assert plan.n_workers >= 1
    # max_throughput favors fewer, bigger-chunk workers than min_time would
    s_time = _signals(WorkloadType.monte_carlo, framework="numpy", size_gb=0.1, n_tasks=20,
                      objective=Objective.min_time)
    plan_time = plan_resources(s_time, caps, config)
    assert plan_time.n_workers >= plan.n_workers


def test_dnn_train_picks_smallest_gpu(caps, config):
    s = _signals(WorkloadType.ml_train_dnn, framework="pytorch", precision=Precision.bf16,
                 size_gb=8.0, gpu_frameworks=["torch"], deadline_s=3 * 3600)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.gpu
    assert plan.gpu_count == 1
    assert caps.gpu_by_name(plan.gpu_type_primary) is not None
    assert plan.gpu_mem_gb_needed is not None
    assert plan.cpu_fallback is False
    assert plan.n_workers == 1  # single job
    assert plan.n_tasks == 1


def test_gpu_type_override_with_fallback_list(caps, config):
    ov = ResourceOverrides(device=Device.gpu, gpu_type=["L4", "A10"], gpu_count=1)
    s = _signals(WorkloadType.ml_train_dnn, framework="pytorch", overrides=ov,
                 gpu_frameworks=["torch"])
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.gpu
    assert plan.gpu_type == ["L4", "A10"]
    assert plan.gpu_type_primary == "L4"


def test_trees_stay_on_cpu_many_cores(caps, config):
    s = _signals(WorkloadType.ml_train_trees, framework="lightgbm", size_gb=4.0, rows=8_000_000)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu
    assert plan.cpu_cores == 8.0
    assert plan.n_workers == 1
    assert plan.est_task_time_s >= 300


def test_history_downgrades_idle_gpu_to_cpu(caps, config):
    hist = HistorySignals(n_runs=5, p95_peak_mem_mib=8000.0, mean_gpu_util=0.05,
                          p95_duration_s=1200.0, mean_cost_per_task_usd=0.5)
    s = _signals(WorkloadType.ml_train_dnn, framework="pytorch", gpu_frameworks=["torch"],
                 history=hist)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu  # idle GPU -> CPU
    # memory set from p95 * 1.15
    assert plan.memory_mib == pytest.approx(round(8000 * 1.15))
    assert any("util" in r for r in plan.rationale)


def test_feature_eng_huge_data_caps_ram_and_warns(caps, config):
    s = _signals(WorkloadType.feature_eng, framework="polars", size_gb=20.0, n_tasks=1)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu
    assert plan.memory_gib <= 64.0
    assert any("shard" in r or "stream" in r for r in plan.rationale)


def test_gpu_concurrency_cap_is_respected(caps, config):
    ov = ResourceOverrides(device=Device.gpu, gpu_type="T4", gpu_count=1)
    s = _signals(WorkloadType.param_sweep, framework="numpy", size_gb=0.1, n_tasks=100,
                 has_grid=True, overrides=ov, gpu_frameworks=["torch"])
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.gpu
    # 10-GPU workspace cap: no more than 10 concurrent single-GPU workers
    assert plan.n_workers * plan.gpu_count <= caps.max_gpu_concurrency
    assert plan.waves >= 1
    assert plan.chunk_size * plan.n_workers * plan.waves >= 100


def test_generic_is_low_confidence(caps, config):
    s = _signals(WorkloadType.generic, base_confidence=0.7)
    plan = plan_resources(s, caps, config)
    assert plan.device is Device.cpu
    assert plan.confidence <= 0.4


def test_plan_is_reproducible(caps, config):
    s = _signals(WorkloadType.param_sweep, framework="vectorbt", size_gb=2.0, n_tasks=18,
                 has_grid=True)
    p1 = plan_resources(s, caps, config)
    p2 = plan_resources(s, caps, config)
    assert p1.signals_digest == p2.signals_digest
    assert p1.model_dump() == p2.model_dump()


def test_chunk_size_override_is_honored(caps, config):
    s = _signals(WorkloadType.param_sweep, framework="vectorbt", size_gb=1.0, n_tasks=50,
                 has_grid=True)
    plan = plan_resources(s, caps, config, chunk_size=10)
    assert plan.chunk_size == 10


def test_non_preemptible_declared_is_respected(caps, config):
    s = _signals(WorkloadType.ml_train_dnn, framework="pytorch", gpu_frameworks=["torch"],
                 preemptible=False)
    plan = plan_resources(s, caps, config)
    assert plan.preemptible is False
