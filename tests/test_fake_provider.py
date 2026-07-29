"""FakeProvider tests (docs/01 testing seam, docs/04 Provider interface).

Imports only the frozen contract (``hwsched.spec``, ``hwsched.providers.base``,
``hwsched.constants``, ``hwsched.config``) plus the module under test, so the suite
runs standalone while sibling leaf modules are half-built.
"""

from __future__ import annotations

import pytest

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.providers.base import Provider, ProviderJob
from hwsched.providers.fake import FakeProvider
from hwsched.spec import (
    Capabilities,
    CostEstimate,
    Handle,
    JobSpec,
    JobStatus,
    ResourcePlan,
    RunRecord,
    Violation,
)
from hwsched.spec.enums import Device, JobState, Outcome, WorkloadType


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _spec(n_tasks: int = 1, name: str = "job") -> JobSpec:
    return JobSpec(
        name=name,
        entrypoint="strat.backtest:run",
        workload=WorkloadType.param_sweep,
        n_tasks=n_tasks,
    )


def _cpu_plan(**changes: object) -> ResourcePlan:
    base = ResourcePlan(
        device=Device.cpu,
        cpu_cores=2.0,
        memory_mib=4096,
        n_tasks=18,
        chunk_size=3,
        n_workers=6,
        est_task_time_s=10.0,
        confidence=1.0,
    )
    return base.with_changes(**changes) if changes else base


def _gpu_plan(**changes: object) -> ResourcePlan:
    base = ResourcePlan(
        device=Device.gpu,
        gpu_type="L4",
        gpu_count=1,
        cpu_cores=1.0,
        memory_mib=8192,
        n_tasks=1,
        est_task_time_s=120.0,
    )
    return base.with_changes(**changes) if changes else base


# --------------------------------------------------------------------------- #
# protocol conformance + construction
# --------------------------------------------------------------------------- #
def test_is_a_provider_instance():
    assert isinstance(FakeProvider(), Provider)
    assert FakeProvider().name == "fake"


def test_capabilities_defaults_to_modal():
    prov = FakeProvider()
    assert isinstance(prov.capabilities(), Capabilities)
    assert prov.capabilities() == modal_capabilities()


def test_capabilities_injection():
    custom = modal_capabilities().model_copy(update={"provider": "toy"})
    prov = FakeProvider(capabilities=custom)
    assert prov.capabilities().provider == "toy"


def test_estimate_cost_uses_config_safety_multiplier():
    plan = _cpu_plan()
    default = FakeProvider()
    assert isinstance(default.estimate_cost(plan), CostEstimate)

    cfg = HwschedConfig.defaults().model_copy(deep=True)
    cfg.budget.safety_multiplier = 2.0
    aggressive = FakeProvider(config=cfg)
    # Higher safety multiplier only widens `high` (expected is unchanged).
    e_default = default.estimate_cost(plan)
    e_aggr = aggressive.estimate_cost(plan)
    assert e_aggr.expected == pytest.approx(e_default.expected, rel=1e-9)
    assert e_aggr.high > e_default.high


# --------------------------------------------------------------------------- #
# validate (delegates to shared checks)
# --------------------------------------------------------------------------- #
def test_validate_flags_unknown_gpu():
    prov = FakeProvider()
    violations = prov.validate(_gpu_plan(gpu_type="NoSuchGPU"))
    codes = {v.code for v in violations}
    assert "gpu_unknown" in codes
    assert all(isinstance(v, Violation) for v in violations)


def test_validate_flags_over_max_gpu_count():
    prov = FakeProvider()
    # A10 caps at max_per_container=4; asking for 5 is a hard error.
    a10 = prov.capabilities().gpu_by_name("A10")
    assert a10 is not None and a10.max_per_container == 4
    violations = prov.validate(_gpu_plan(gpu_type="A10", gpu_count=5))
    codes = {v.code for v in violations}
    assert "gpu_count_high" in codes
    assert any(v.is_error for v in violations if v.code == "gpu_count_high")


def test_validate_clean_plan_has_no_errors():
    prov = FakeProvider()
    violations = prov.validate(_cpu_plan())
    assert not [v for v in violations if v.is_error]


# --------------------------------------------------------------------------- #
# translate
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("n_tasks", "chunk_size", "n_workers", "exp_chunks", "exp_waves", "exp_api"),
    [
        (18, 3, 6, 6, 1, "map"),      # 18 tasks / 3 = 6 chunks, one wave
        (18, 3, 2, 6, 3, "map"),      # 6 chunks over 2 workers -> 3 waves
        (1, 1, 1, 1, 1, "single"),    # single job -> no fan-out
        (10, 4, 5, 3, 1, "map"),      # 10/4 -> chunks of [4,4,2]
    ],
)
def test_translate_fanout_shape(n_tasks, chunk_size, n_workers, exp_chunks, exp_waves, exp_api):
    prov = FakeProvider()
    plan = _cpu_plan(n_tasks=n_tasks, chunk_size=chunk_size, n_workers=n_workers)
    pjob = prov.translate(plan, _spec(n_tasks=n_tasks))
    assert isinstance(pjob, ProviderJob)
    assert pjob.provider == "fake"
    assert len(pjob.task_inputs) == n_tasks
    assert len(pjob.chunks) == exp_chunks
    assert pjob.waves == exp_waves
    assert pjob.fanout_api == exp_api
    # Chunks partition the task inputs with none larger than chunk_size.
    flat = [t for c in pjob.chunks for t in c]
    assert flat == pjob.task_inputs
    assert all(len(c) <= chunk_size for c in pjob.chunks)


def test_translate_native_config_echoes_resources():
    prov = FakeProvider()
    plan = _gpu_plan(gpu_type="H100", gpu_count=2, memory_mib=16384, timeout_s=600, retries=3)
    pjob = prov.translate(plan, _spec(n_tasks=1))
    nc = pjob.native_config
    assert nc["device"] == "gpu"
    assert nc["gpu"] == "H100:2"  # Modal-style "type:count" when count > 1
    assert nc["memory_mib"] == 16384
    assert nc["timeout_s"] == 600
    assert nc["retries"] == 3


def test_translate_native_config_cpu_has_no_gpu():
    prov = FakeProvider()
    pjob = prov.translate(_cpu_plan(), _spec(n_tasks=18))
    assert pjob.native_config["gpu"] is None
    assert pjob.native_config["cpu"] == 2.0


# --------------------------------------------------------------------------- #
# submit / status / logs / cancel
# --------------------------------------------------------------------------- #
def test_submit_returns_handle_without_running_code():
    prov = FakeProvider()
    pjob = prov.translate(_cpu_plan(), _spec(n_tasks=18))
    handle = prov.submit(pjob)
    assert isinstance(handle, Handle)
    assert handle.provider == "fake"
    assert handle.native_ref == "fake://" + handle.id
    assert handle.n_workers == pjob.plan.n_workers
    assert handle.gpu_count == pjob.plan.gpu_count


def test_submit_handles_are_unique():
    prov = FakeProvider()
    pjob = prov.translate(_cpu_plan(), _spec(n_tasks=18))
    ids = {prov.submit(pjob).id for _ in range(5)}
    assert len(ids) == 5


def test_status_terminal_succeeded():
    prov = FakeProvider()
    plan = _cpu_plan(est_cost_usd=0.05)
    handle = prov.submit(prov.translate(plan, _spec(n_tasks=18)))
    status = prov.status(handle)
    assert isinstance(status, JobStatus)
    assert status.state is JobState.succeeded
    assert status.is_terminal
    assert status.total_tasks == 18
    assert status.failed_tasks == 0
    assert status.completed_tasks == 18
    assert status.running_cost_usd == 0.05


def test_status_reflects_failures():
    prov = FakeProvider(fail_tasks=2)
    handle = prov.submit(prov.translate(_cpu_plan(), _spec(n_tasks=18)))
    status = prov.status(handle)
    assert status.failed_tasks == 2
    assert status.completed_tasks == 16


def test_logs_are_synthetic_and_nonempty():
    prov = FakeProvider()
    handle = prov.submit(prov.translate(_cpu_plan(), _spec(n_tasks=18)))
    lines = list(prov.logs(handle))
    assert lines and all(isinstance(line, str) for line in lines)
    assert any(handle.id in line for line in lines)


def test_cancel_marks_job_canceled():
    prov = FakeProvider()
    handle = prov.submit(prov.translate(_cpu_plan(), _spec(n_tasks=18)))
    prov.cancel(handle)
    assert prov.status(handle).state is JobState.canceled


def test_unknown_handle_raises():
    prov = FakeProvider()
    stray = Handle(id="does-not-exist", provider="fake")
    with pytest.raises(KeyError):
        prov.status(stray)


# --------------------------------------------------------------------------- #
# collect_telemetry
# --------------------------------------------------------------------------- #
def test_mini_flow_translate_submit_status_telemetry():
    prov = FakeProvider()
    plan = _cpu_plan(memory_mib=4096, est_cost_usd=None, est_duration_s=None)
    pjob = prov.translate(plan, _spec(n_tasks=18, name="mini"))
    handle = prov.submit(pjob)
    assert prov.status(handle).state is JobState.succeeded

    rec = prov.collect_telemetry(handle)
    assert isinstance(rec, RunRecord)
    assert rec.name == "mini"
    assert rec.provider == "fake"
    assert rec.handle_id == handle.id
    assert rec.signature == ""
    # actual_cost falls back to the estimate when the plan carries none.
    assert rec.actual_cost_usd is not None
    assert rec.actual_cost_usd == pytest.approx(prov.estimate_cost(plan).expected, rel=1e-9)
    # peak memory echoes ~0.7 * plan memory.
    assert rec.peak_mem_mib == pytest.approx(0.7 * 4096, abs=1.0)
    # cpu plan -> no gpu utilization; duration defaults to 60s.
    assert rec.cpu_util == 0.6
    assert rec.gpu_util is None
    assert rec.duration_s == 60.0
    assert rec.outcome is Outcome.succeeded
    assert rec.n_failed_tasks == 0


def test_telemetry_prefers_plan_estimates_when_set():
    prov = FakeProvider()
    plan = _cpu_plan(est_cost_usd=0.42, est_duration_s=123.0)
    handle = prov.submit(prov.translate(plan, _spec(n_tasks=18)))
    rec = prov.collect_telemetry(handle)
    assert rec.actual_cost_usd == 0.42
    assert rec.duration_s == 123.0


def test_telemetry_gpu_plan_reports_gpu_util():
    prov = FakeProvider()
    plan = _gpu_plan(est_cost_usd=1.0)
    handle = prov.submit(prov.translate(plan, _spec(n_tasks=1)))
    rec = prov.collect_telemetry(handle)
    assert rec.gpu_util == 0.5
    assert rec.peak_mem_mib == pytest.approx(0.7 * plan.memory_mib, abs=1.0)


def test_telemetry_partial_on_failures():
    prov = FakeProvider(fail_tasks=2)
    plan = _cpu_plan()
    handle = prov.submit(prov.translate(plan, _spec(n_tasks=18)))
    rec = prov.collect_telemetry(handle)
    assert rec.outcome is Outcome.partial
    assert rec.n_failed_tasks == 2
    assert rec.n_tasks == 18


def test_telemetry_id_is_stable_for_a_handle():
    prov = FakeProvider()
    handle = prov.submit(prov.translate(_cpu_plan(), _spec(n_tasks=18)))
    assert prov.collect_telemetry(handle).id == prov.collect_telemetry(handle).id


# --------------------------------------------------------------------------- #
# results (collect_results plumbing; docs/04 Provider.results)
# --------------------------------------------------------------------------- #
def _tasks_spec(tasks: list[object], name: str = "job") -> JobSpec:
    return JobSpec(
        name=name, entrypoint="mod:fn", workload=WorkloadType.param_sweep, tasks=tasks
    )


def test_results_echoes_task_inputs_in_order():
    prov = FakeProvider()
    tasks = [{"x": 1}, {"x": 2}, {"x": 3}]
    plan = _cpu_plan(n_tasks=3, chunk_size=2, n_workers=2)
    handle = prov.submit(prov.translate(plan, _tasks_spec(tasks)))
    assert prov.results(handle) == tasks  # fake has no user code -> echoes inputs, in order


def test_results_pads_failed_positions_with_none():
    prov = FakeProvider(fail_indices={1})
    plan = _cpu_plan(n_tasks=3, chunk_size=3, n_workers=1)
    handle = prov.submit(prov.translate(plan, _tasks_spec(["a", "b", "c"])))
    # A failed task position echoes None, keeping the list index-aligned (mirrors the real
    # adapter's pad-on-failure so partial-failure result handling is testable without Modal).
    assert prov.results(handle) == ["a", None, "c"]


def test_results_all_failed_are_all_none():
    prov = FakeProvider(fail_tasks=3)
    plan = _cpu_plan(n_tasks=3, chunk_size=1, n_workers=3)
    handle = prov.submit(prov.translate(plan, _tasks_spec([1, 2, 3])))
    assert prov.results(handle) == [None, None, None]
