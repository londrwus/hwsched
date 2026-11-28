"""ModalProvider tests (docs/04). Pure surface only: capabilities/validate/translate.

These MUST run with no ``modal`` installed and MUST NOT call ``submit`` -- they exercise
the provider-agnostic translation + fan-out logic that decides *what* to send Modal
without ever touching the SDK or credentials.
"""

from __future__ import annotations

import math
import sys

import pytest

from hwsched.constants import (
    MODAL_MAP_MAX_CONCURRENT,
    MODAL_MAX_GPU_CONCURRENCY,
    MODAL_MAX_TOTAL_INPUTS,
)
from hwsched.providers.base import ProviderJob
from hwsched.providers.modal import ModalProvider
from hwsched.spec import JobSpec, ResourcePlan
from hwsched.spec.enums import Device, WorkloadType


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def make_spec(n_tasks: int | None = None, **over) -> JobSpec:
    base = dict(
        name="demo-job",
        entrypoint="strategies.sma:run",
        workload=WorkloadType.param_sweep,
    )
    if n_tasks is not None:
        base["n_tasks"] = n_tasks
    base.update(over)
    return JobSpec(**base)


def cpu_plan(**over) -> ResourcePlan:
    base = dict(device=Device.cpu, cpu_cores=2.0, memory_mib=4096, timeout_s=600)
    base.update(over)
    return ResourcePlan(**base)


def gpu_plan(**over) -> ResourcePlan:
    base = dict(device=Device.gpu, gpu_type="A100-80GB", gpu_count=1, memory_mib=16384)
    base.update(over)
    return ResourcePlan(**base)


@pytest.fixture
def provider() -> ModalProvider:
    return ModalProvider()


# --------------------------------------------------------------------------- #
# capabilities
# --------------------------------------------------------------------------- #
def test_capabilities_match_constants(provider):
    caps = provider.capabilities()
    assert caps.provider == "modal"
    assert caps.max_gpu_concurrency == MODAL_MAX_GPU_CONCURRENCY == 10
    assert caps.map_max_concurrent == MODAL_MAP_MAX_CONCURRENT == 1000
    # Cheapest GPU on the ladder is the T4.
    assert caps.gpu_ladder()[0].name == "T4"
    assert provider.name == "modal"


# --------------------------------------------------------------------------- #
# validate (delegates to shared checks)
# --------------------------------------------------------------------------- #
def test_validate_rejects_fictional_gpu(provider):
    violations = provider.validate(gpu_plan(gpu_type="Z999"))
    codes = {v.code for v in violations}
    assert "gpu_unknown" in codes
    assert any(v.is_error for v in violations if v.code == "gpu_unknown")


def test_validate_rejects_too_high_gpu_count(provider):
    # A100-80GB allows at most 8 GPUs/container; 9 must be a hard error.
    violations = provider.validate(gpu_plan(gpu_type="A100-80GB", gpu_count=9))
    by_code = {v.code: v for v in violations}
    assert "gpu_count_high" in by_code
    assert by_code["gpu_count_high"].is_error


def test_validate_warns_on_more_than_two_gpus(provider):
    violations = provider.validate(gpu_plan(gpu_type="A100-80GB", gpu_count=3))
    warn = {v.code: v for v in violations}.get("gpu_count_wait")
    assert warn is not None
    assert warn.severity == "warn"
    # A 3-GPU plan is not itself an error (just a scheduling-wait warning).
    assert not any(v.is_error for v in violations)


def test_validate_clean_cpu_plan_has_no_errors(provider):
    violations = provider.validate(cpu_plan(n_workers=4, max_containers=4))
    assert not [v for v in violations if v.is_error]


# --------------------------------------------------------------------------- #
# translate: fan-out + native_config
# --------------------------------------------------------------------------- #
def test_translate_cpu_sweep_maps_and_chunks(provider):
    spec = make_spec(n_tasks=18)
    plan = cpu_plan(n_tasks=18, chunk_size=3, n_workers=6)
    pjob = provider.translate(plan, spec)

    assert isinstance(pjob, ProviderJob)
    assert pjob.provider == "modal"
    assert pjob.spec_name == "demo-job"
    assert len(pjob.task_inputs) == 18
    assert len(pjob.chunks) == 6  # ceil(18 / 3)
    assert pjob.fanout_api == "map"
    assert pjob.waves == 1  # 6 chunks <= 6 workers
    cfg = pjob.native_config
    assert cfg["gpu"] is None  # CPU job omits the GPU
    assert cfg["cpu"] == [2.0, 2.0]  # pinned request == limit (docs/12 L1)
    assert cfg["memory"] == 4096
    assert cfg["timeout"] == 600


def test_translate_waves_when_workers_below_chunk_count(provider):
    spec = make_spec(n_tasks=18)
    plan = cpu_plan(n_tasks=18, chunk_size=1, n_workers=5)
    pjob = provider.translate(plan, spec)
    assert pjob.fanout_api == "map"
    assert len(pjob.chunks) == 18
    assert pjob.waves == math.ceil(18 / 5) == 4


def test_translate_single_gpu_job(provider):
    spec = make_spec(entrypoint="train.dnn:fit", workload=WorkloadType.ml_train_dnn)
    plan = gpu_plan(gpu_type="A100-80GB", gpu_count=2, n_tasks=1)
    pjob = provider.translate(plan, spec)
    assert pjob.fanout_api == "single"
    assert pjob.waves == 1
    assert pjob.native_config["gpu"] == "A100-80GB:2"
    # cpu/memory/timeout are always present in the native config.
    assert "cpu" in pjob.native_config
    assert pjob.native_config["memory"] == 16384


def test_translate_gpu_fallback_list_is_passed_through(provider):
    spec = make_spec(workload=WorkloadType.inference)
    plan = gpu_plan(gpu_type=["L4", "A10"], gpu_count=1, n_tasks=1)
    pjob = provider.translate(plan, spec)
    assert pjob.native_config["gpu"] == ["L4", "A10"]


def test_translate_large_sweep_never_exceeds_map_cap(provider):
    n = 5000
    spec = make_spec(n_tasks=n)
    plan = cpu_plan(n_tasks=n, chunk_size=1, n_workers=100)
    pjob = provider.translate(plan, spec)

    assert len(pjob.chunks) == n  # 5000 chunks > 1000 map concurrency cap
    # Must switch off a single .map wave -> spawn (async, 1M pending headroom).
    assert pjob.fanout_api == "spawn"
    # Invariant: never emit a single .map wave larger than the concurrency cap.
    if pjob.fanout_api == "map":
        per_wave = math.ceil(len(pjob.chunks) / pjob.waves)
        assert per_wave <= MODAL_MAP_MAX_CONCURRENT
    # 5000 chunks is well under the 1M spawn pending cap -> one wave.
    assert pjob.waves == 1
    assert any("C1" in note for note in pjob.notes)


def test_translate_notes_total_input_ceiling(provider):
    # n_tasks over the 25k per-function ceiling must be flagged (C6) without crashing.
    n = MODAL_MAX_TOTAL_INPUTS + 5
    spec = make_spec(n_tasks=n)
    plan = cpu_plan(n_tasks=n, chunk_size=1000, n_workers=100)
    pjob = provider.translate(plan, spec)
    assert any("C6" in note for note in pjob.notes)


def test_translate_chunking_amortizes_cold_start(provider):
    # Bigger chunk_size -> fewer container invocations (docs/08 F2).
    spec = make_spec(n_tasks=20)
    plan = cpu_plan(n_tasks=20, chunk_size=5, n_workers=4)
    pjob = provider.translate(plan, spec)
    assert len(pjob.chunks) == 4
    assert all(len(chunk) == 5 for chunk in pjob.chunks)


def test_translate_optional_native_fields(provider):
    spec = make_spec(n_tasks=4, image="ghcr.io/acme/quant:1.2", env={"TZ": "UTC"},
                     secrets=["s3"], pip=["pandas", "yfinance"])
    plan = cpu_plan(
        n_tasks=4,
        chunk_size=1,
        n_workers=4,
        ephemeral_disk_mib=2048,
        region="us-west",
        preemptible=False,
    )
    cfg = provider.translate(plan, spec).native_config
    assert cfg["ephemeral_disk"] == 2048
    assert cfg["region"] == "us-west"
    assert cfg["preemptible"] is False
    assert cfg["image"] == "ghcr.io/acme/quant:1.2"
    assert cfg["env"] == {"TZ": "UTC"}
    assert cfg["secrets"] == ["s3"]
    # pip deps ride in native_config; submit() layers them onto the base image.
    assert cfg["pip"] == ["pandas", "yfinance"]


def test_pip_defaults_empty_and_invalidates_idempotency(provider):
    # Default: no extra deps.
    assert provider.translate(cpu_plan(n_tasks=1), make_spec(1)).native_config["pip"] == []
    # A changed dependency set is a different run (a dep can change results).
    base = make_spec(1, name="dep")
    with_dep = make_spec(1, name="dep", pip=["numpy==2.0"])
    assert base.compute_idempotency_key() != with_dep.compute_idempotency_key()


def test_translate_omits_disk_and_region_by_default(provider):
    cfg = provider.translate(cpu_plan(n_tasks=2, chunk_size=1, n_workers=2), make_spec(2)).native_config
    assert "ephemeral_disk" not in cfg  # ephemeral_disk_mib defaults to 0 -> omitted
    assert "region" not in cfg  # region None -> omitted
    assert "schedule" not in cfg


def test_translate_schedule_cron_vs_period(provider):
    cron = provider.translate(cpu_plan(n_tasks=1), make_spec(1, schedule="0 8 * * *"))
    assert cron.native_config["schedule"] == {"cron": "0 8 * * *"}
    period = provider.translate(cpu_plan(n_tasks=1), make_spec(1, schedule="6h"))
    assert period.native_config["schedule"] == {"period": "6h"}


def test_native_config_is_json_serializable(provider):
    import json

    spec = make_spec(n_tasks=6, env={"K": "V"}, secrets=["a", "b"])
    plan = cpu_plan(n_tasks=6, chunk_size=2, n_workers=3, region="eu")
    cfg = provider.translate(plan, spec).native_config
    # Round-trips cleanly => no stray modal objects leaked into the plain config.
    assert json.loads(json.dumps(cfg)) == cfg


# --------------------------------------------------------------------------- #
# estimate_cost + purity (no modal needed)
# --------------------------------------------------------------------------- #
def test_estimate_cost_returns_a_range(provider):
    est = provider.estimate_cost(cpu_plan(n_tasks=10, chunk_size=1, n_workers=5, est_task_time_s=5.0))
    assert est.low < est.expected < est.high
    assert est.high > 0


def test_safety_multiplier_comes_from_config():
    from hwsched.config import HwschedConfig

    cfg = HwschedConfig.defaults()
    cfg.budget.safety_multiplier = 2.0
    provider = ModalProvider(config=cfg)
    plan = cpu_plan(n_tasks=1, est_task_time_s=100.0, confidence=1.0)
    est = provider.estimate_cost(plan)
    # confidence 1.0 -> high == expected * safety_multiplier exactly.
    assert est.high == pytest.approx(est.expected * 2.0, rel=1e-9)


def test_pure_methods_work_without_modal(provider, monkeypatch):
    # Simulate modal being unimportable: capabilities/validate/translate/estimate_cost
    # must all still work (they never touch the SDK).
    monkeypatch.setitem(sys.modules, "modal", None)
    assert "modal" not in {m for m in sys.modules if sys.modules[m] is not None}

    assert provider.capabilities().provider == "modal"
    assert isinstance(provider.validate(cpu_plan(n_tasks=1)), list)
    pjob = provider.translate(cpu_plan(n_tasks=3, chunk_size=1, n_workers=3), make_spec(3))
    assert pjob.fanout_api in {"single", "map", "spawn"}
    assert provider.estimate_cost(cpu_plan(n_tasks=1)).high > 0
