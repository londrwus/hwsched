"""Regression tests for the adversarial-review findings (Phase D). Each test is named
for the finding it locks down so a future change can't silently reintroduce the bug."""

from __future__ import annotations

import pytest

from hwsched.config import GeneralConfig, HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost
from hwsched.planner import plan_resources
from hwsched.providers.fake import FakeProvider
from hwsched.providers.modal import ModalProvider
from hwsched.scheduler import OnDemandRunner
from hwsched.spec import (
    DeclaredSignals,
    HistorySignals,
    JobSpec,
    JobStatus,
    ResourceOverrides,
    ResourcePlan,
    Signals,
    StaticSignals,
)
from hwsched.spec.enums import Device, JobState, Outcome, Precision, WorkloadType
from hwsched.store.sqlite import SqliteStore


@pytest.fixture
def caps():
    return modal_capabilities()


@pytest.fixture
def config():
    return HwschedConfig.defaults()


def _sig(workload, *, overrides=None, history=None, gpu_frameworks=(), timeout_s=None,
         framework=None, size_gb=1.0, n_tasks=1):
    declared = DeclaredSignals(
        workload=workload, framework=framework, data_size_gb=size_gb, n_tasks=n_tasks,
        overrides=overrides or ResourceOverrides(), timeout_s=timeout_s,
    )
    static = StaticSignals(gpu_frameworks=list(gpu_frameworks),
                           device_hint=Device.gpu if gpu_frameworks else None)
    return Signals(declared=declared, static=static, history=history or HistorySignals(),
                   base_confidence=0.7)


# --------------------------------------------------------------------------- #
# #2 history memory refinement must not override a hard memory pin
# --------------------------------------------------------------------------- #
def test_history_does_not_override_pinned_memory(caps, config):
    ov = ResourceOverrides(memory_gb=16.0)
    hist = HistorySignals(n_runs=5, p95_peak_mem_mib=1000.0)  # would shrink to ~1150 MiB
    plan = plan_resources(_sig(WorkloadType.param_sweep, overrides=ov, history=hist), caps, config)
    assert plan.memory_mib == 16 * 1024  # pin honored, NOT shrunk by history


# --------------------------------------------------------------------------- #
# #3 idle-GPU history downgrade must not override a hard device pin
# --------------------------------------------------------------------------- #
def test_history_does_not_override_pinned_gpu_device(caps, config):
    ov = ResourceOverrides(device=Device.gpu, gpu_type="A100-80GB", gpu_count=1)
    hist = HistorySignals(n_runs=5, mean_gpu_util=0.02)  # would downgrade to CPU if unpinned
    plan = plan_resources(_sig(WorkloadType.ml_train_dnn, overrides=ov, history=hist,
                               gpu_frameworks=["torch"]), caps, config)
    assert plan.device is Device.gpu  # pin honored


def test_history_does_not_override_pinned_gpu_type_without_device(caps, config):
    # gpu_type is a hard pin even when `device` itself is left unset -> no idle-GPU downgrade
    ov = ResourceOverrides(gpu_type="A100-80GB")  # device NOT pinned
    hist = HistorySignals(n_runs=5, mean_gpu_util=0.02)
    plan = plan_resources(_sig(WorkloadType.ml_train_dnn, overrides=ov, history=hist,
                               gpu_frameworks=["torch"]), caps, config)
    assert plan.device is Device.gpu  # gpu_type pin honored, not dropped to CPU
    assert plan.gpu_type == "A100-80GB"


# --------------------------------------------------------------------------- #
# #10 history must not shrink an explicit user timeout
# --------------------------------------------------------------------------- #
def test_history_does_not_shrink_pinned_timeout(caps, config):
    hist = HistorySignals(n_runs=5, p95_duration_s=100.0)  # would set timeout ~150s
    plan = plan_resources(_sig(WorkloadType.param_sweep, history=hist, timeout_s=7200), caps, config)
    assert plan.timeout_s == 7200  # explicit pin honored, not shrunk to 150


# --------------------------------------------------------------------------- #
# #7 modal translate must keep gpu_count on every fallback-list entry
# --------------------------------------------------------------------------- #
def test_modal_gpu_fallback_list_keeps_count():
    prov = ModalProvider()
    plan = ResourcePlan(device=Device.gpu, gpu_type=["H100", "A100-80GB"], gpu_count=2,
                        n_tasks=1, cpu_cores=4, memory_mib=16384)
    spec = JobSpec(name="t", entrypoint="m:f", workload="ml_train_dnn")
    pjob = prov.translate(plan, spec)
    assert pjob.native_config["gpu"] == ["H100:2", "A100-80GB:2"]


# --------------------------------------------------------------------------- #
# #8 idempotency key must include env + secrets
# --------------------------------------------------------------------------- #
def test_idempotency_key_includes_env_and_secrets():
    base = JobSpec(name="x", entrypoint="m:f", workload="generic")
    k = base.compute_idempotency_key()
    assert base.model_copy(update={"env": {"MODE": "prod"}}).compute_idempotency_key() != k
    assert base.model_copy(update={"secrets": ["broker-key"]}).compute_idempotency_key() != k


# --------------------------------------------------------------------------- #
# #12 FakeProvider must report a fully-failed run as failed (state + outcome)
# --------------------------------------------------------------------------- #
def test_fake_full_failure_is_failed_not_partial():
    prov = FakeProvider(fail_tasks=10)
    spec = JobSpec(name="x", entrypoint="m:f", workload="generic")
    plan = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=3,
                        est_task_time_s=1.0, est_cost_usd=0.01)
    handle = prov.submit(prov.translate(plan, spec))
    assert prov.status(handle).state is JobState.failed
    assert prov.collect_telemetry(handle).outcome is Outcome.failed


def test_fake_partial_failure_is_partial():
    prov = FakeProvider(fail_tasks=1)
    spec = JobSpec(name="x", entrypoint="m:f", workload="generic")
    plan = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=5,
                        est_task_time_s=1.0, est_cost_usd=0.01)
    handle = prov.submit(prov.translate(plan, spec))
    assert prov.collect_telemetry(handle).outcome is Outcome.partial


# --------------------------------------------------------------------------- #
# #13 JobSpec.provider precedence (CLI > JobSpec > config)
# --------------------------------------------------------------------------- #
def test_spec_provider_is_used_over_config():
    from hwsched.api import plan_report

    cfg = HwschedConfig(general=GeneralConfig(provider="nonexistent-provider"))
    spec = JobSpec(name="x", entrypoint="m:f", workload="param_sweep", provider="fake",
                   params={"a": [1, 2]})
    # no explicit provider -> must fall back to spec.provider ("fake"), not the bad config value
    report = plan_report(spec, config=cfg)
    assert report.plan is not None


def test_explicit_provider_overrides_spec():
    from hwsched.api import plan_report

    spec = JobSpec(name="x", entrypoint="m:f", workload="generic", provider="nonexistent-provider")
    report = plan_report(spec, provider="fake")  # explicit wins over the bad spec value
    assert report.plan is not None


# --------------------------------------------------------------------------- #
# #5 / #6 runner: still-running and poll-failure paths keep the commitment
# --------------------------------------------------------------------------- #
class _StuckProvider(FakeProvider):
    """submit() succeeds but the job never reaches a terminal state."""

    def status(self, handle):
        base = super().status(handle)
        return JobStatus(state=JobState.running, total_tasks=base.total_tasks)


class _SubmitFails(FakeProvider):
    def submit(self, pjob):
        raise RuntimeError("capacity error")


class _PollFails(FakeProvider):
    def status(self, handle):
        raise RuntimeError("network blip while polling")


def _spec():
    return JobSpec(name="sweep", entrypoint="s:run", workload="param_sweep",
                   framework="vectorbt", params={"a": [1, 2, 3]}, data={"size_gb": 1.0})


def test_still_running_at_wait_bound_keeps_commitment(config):
    store = SqliteStore(":memory:")
    runner = OnDemandRunner(config, _StuckProvider(), store)
    res = runner.run(_spec(), max_wait_s=0.0)  # bound hit immediately, job "running"
    assert res.submitted is True
    assert res.status is JobState.running
    assert res.actual_cost_usd is None  # estimate NOT recorded as actual
    assert store.ledger_state().committed > 0  # commitment kept, not reconciled away
    assert store.completed_run_for_key(_spec().compute_idempotency_key()) is None  # not cached


def test_submit_failure_releases_commitment(config):
    store = SqliteStore(":memory:")
    runner = OnDemandRunner(config, _SubmitFails(), store)
    res = runner.run(_spec())
    assert res.submitted is False
    assert res.status is JobState.failed
    assert "submit error" in (res.message or "")
    assert store.ledger_state().committed == pytest.approx(0.0)  # reservation released


def test_poll_failure_keeps_handle_and_commitment(config):
    store = SqliteStore(":memory:")
    runner = OnDemandRunner(config, _PollFails(), store)
    res = runner.run(_spec())
    assert res.submitted is True  # a container may be live
    assert res.handle is not None
    assert "polling failed" in (res.message or "")
    assert store.ledger_state().committed > 0  # NOT released -> no orphan double-pay


# --------------------------------------------------------------------------- #
# #15 cold start attributed per container, not per chunk
# --------------------------------------------------------------------------- #
def test_cold_start_is_per_container(caps):
    # 100 tasks, chunk 1 -> 100 invocations, but only 10 workers -> 10 containers cold-start
    plan = ResourcePlan(device=Device.cpu, cpu_cores=1, memory_mib=1024, n_tasks=100,
                        chunk_size=1, n_workers=10, est_task_time_s=10.0, confidence=1.0)
    est = estimate_cost(plan, caps)
    # overhead = container_rate * (10 containers * 3s cold), NOT 100 * 3s
    rate = 0.0000131 * 1 + 0.00000222 * 1
    assert est.breakdown.overhead == pytest.approx(rate * 10 * 3.0, rel=1e-6)


# --------------------------------------------------------------------------- #
# #14 safety_multiplier is clamped >= 1.0 so high >= expected always
# --------------------------------------------------------------------------- #
def test_safety_multiplier_floor_config():
    from hwsched.config import BudgetConfig

    with pytest.raises(ValueError):
        BudgetConfig(safety_multiplier=0.5)


def test_dnn_still_plans_on_gpu_after_fixes(caps, config):
    # sanity: the finding fixes did not regress core sizing -- a dnn still plans on a GPU
    sig = _sig(WorkloadType.ml_train_dnn, gpu_frameworks=["torch"], framework="pytorch")
    sig.declared.precision = Precision.bf16
    plan = plan_resources(sig, caps, config)
    assert plan.device is Device.gpu
    assert plan.gpu_count == 1
