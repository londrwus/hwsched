"""Contract tests for the spec layer: parsing, durations, derived helpers, digests."""

from __future__ import annotations

import pytest

from hwsched.spec import (
    DataLocality,
    Device,
    JobSpec,
    Objective,
    PipelineSpec,
    Precision,
    ResourcePlan,
    WorkloadType,
    load_spec_file,
    parse_duration,
)
from hwsched.spec.durations import format_duration


# --------------------------------------------------------------------------- #
# durations
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("90s", 90),
        ("30m", 1800),
        ("2h", 7200),
        ("1d", 86400),
        ("1h30m", 5400),
        ("45", 45),
        (120, 120),
        (None, None),
        ("", None),
    ],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["abc", "10x", "1h2z", "-5m"])
def test_parse_duration_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_format_duration_roundtrip_ish():
    assert format_duration(90) == "1m30s"
    assert format_duration(7200) == "2h"
    assert format_duration(45) == "45s"


# --------------------------------------------------------------------------- #
# JobSpec
# --------------------------------------------------------------------------- #
def test_minimal_spec():
    spec = JobSpec(name="x", entrypoint="m:f", workload="param_sweep")
    assert spec.workload is WorkloadType.param_sweep
    assert spec.objective is None  # falls back to config default
    assert spec.resolved_n_tasks == 1
    assert spec.module == "m" and spec.function == "f"


def test_grid_expands_to_cartesian_product():
    spec = JobSpec(
        name="sweep",
        entrypoint="s:run",
        workload="param_sweep",
        params={"fast": [5, 10, 20], "slow": [50, 100], "symbol": ["BTC"]},
    )
    assert spec.resolved_n_tasks == 6
    tasks = spec.enumerate_tasks()
    assert len(tasks) == 6
    assert tasks[0] == {"fast": 5, "slow": 50, "symbol": "BTC"}


def test_scalar_param_is_wrapped_as_axis():
    spec = JobSpec(
        name="s", entrypoint="s:run", workload="param_sweep", params={"fast": 5, "slow": [10, 20]}
    )
    assert spec.resolved_n_tasks == 2


def test_params_and_tasks_are_mutually_exclusive():
    with pytest.raises(ValueError):
        JobSpec(
            name="s",
            entrypoint="s:run",
            workload="param_sweep",
            params={"a": [1]},
            tasks=[1, 2],
        )


def test_duration_fields_normalize_to_seconds():
    spec = JobSpec(name="x", entrypoint="m:f", workload="ml_train_dnn", deadline="3h", timeout="2h")
    assert spec.deadline == 10800
    assert spec.timeout == 7200


def test_data_locality_inferred_from_source():
    spec = JobSpec(
        name="x",
        entrypoint="m:f",
        workload="param_sweep",
        data={"size_gb": 2.0, "source": "volume://market/ohlcv"},
    )
    assert spec.data.locality is DataLocality.volume


def test_idempotency_key_changes_with_image():
    base = JobSpec(name="x", entrypoint="m:f", workload="param_sweep", params={"a": [1, 2]})
    k1 = base.compute_idempotency_key()
    k2 = base.model_copy(update={"image": "myimg:v2"}).compute_idempotency_key()
    assert k1 != k2
    # stable across identical specs
    assert base.compute_idempotency_key() == base.model_copy(deep=True).compute_idempotency_key()


def test_explicit_idempotency_key_is_honored():
    spec = JobSpec(
        name="x", entrypoint="m:f", workload="generic", idempotency_key="pinned-123"
    )
    assert spec.compute_idempotency_key() == "pinned-123"


def test_signature_is_stable_and_buckets_size():
    a = JobSpec(name="x", entrypoint="m:f", workload="param_sweep", framework="vectorbt",
                data={"size_gb": 2.04})
    b = JobSpec(name="x", entrypoint="m:f", workload="param_sweep", framework="vectorbt",
                data={"size_gb": 2.03})
    assert a.signature() == b.signature()


def test_resource_override_pins_are_captured():
    spec = JobSpec(
        name="x",
        entrypoint="m:f",
        workload="ml_train_dnn",
        resources={"device": "gpu", "gpu_type": ["L4", "A10"], "gpu_count": 1},
    )
    assert spec.resources.device is Device.gpu
    assert spec.resources.gpu_type == ["L4", "A10"]
    assert not spec.resources.is_empty


def test_precision_enum():
    spec = JobSpec(name="x", entrypoint="m:f", workload="ml_train_dnn", precision="bf16")
    assert spec.precision is Precision.bf16


# --------------------------------------------------------------------------- #
# Example files parse
# --------------------------------------------------------------------------- #
def test_all_example_job_specs_parse(example_files):
    assert example_files, "no example specs found"
    for path in example_files:
        spec = load_spec_file(path)
        assert isinstance(spec, (JobSpec, PipelineSpec))


def test_pipeline_spec_parses_and_orders(example_files):
    dag = load_spec_file(next(p for p in example_files if "pipeline" in p.name))
    assert isinstance(dag, PipelineSpec)
    order = [j.name for j in dag.topological_order()]
    # fetch has no deps -> comes before its dependents
    assert order.index("fetch_data") < order.index("build_features")
    assert order.index("build_features") < order.index("backtest_sweep")
    assert order.index("backtest_sweep") < order.index("aggregate_report")


def test_pipeline_rejects_cycle():
    with pytest.raises(ValueError):
        PipelineSpec(
            name="bad",
            jobs=[
                JobSpec(name="a", entrypoint="m:f", workload="generic", depends_on=["b"]),
                JobSpec(name="b", entrypoint="m:f", workload="generic", depends_on=["a"]),
            ],
        )


def test_pipeline_rejects_unknown_dep():
    with pytest.raises(ValueError):
        PipelineSpec(
            name="bad",
            jobs=[JobSpec(name="a", entrypoint="m:f", workload="generic", depends_on=["ghost"])],
        )


# --------------------------------------------------------------------------- #
# ResourcePlan
# --------------------------------------------------------------------------- #
def test_resource_plan_helpers():
    plan = ResourcePlan(
        device=Device.gpu,
        gpu_type=["L4", "A10"],
        gpu_count=1,
        memory_mib=8192,
        n_workers=1,
        est_cost_usd=1.5,
        est_duration_s=3600,
    )
    assert plan.gpu_type_primary == "L4"
    assert plan.memory_gib == 8.0
    plan.add_reason("because tests")
    assert "because tests" in plan.rationale_text()
    assert "L4" in plan.one_line()


def test_resource_plan_with_changes_is_a_copy():
    plan = ResourcePlan(device=Device.cpu, cpu_cores=2, n_workers=4)
    cheaper = plan.with_changes(n_workers=2, downgraded=True)
    assert plan.n_workers == 4  # original untouched
    assert cheaper.n_workers == 2 and cheaper.downgraded is True


def test_objective_default_none_lets_config_win():
    spec = JobSpec(name="x", entrypoint="m:f", workload="generic")
    assert spec.objective is None
    spec2 = JobSpec(name="x", entrypoint="m:f", workload="generic", objective="min_cost")
    assert spec2.objective is Objective.min_cost
