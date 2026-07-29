"""B4: DAG first-class artifact passing between stages (docs/06 s4).

A downstream node must receive its upstream deps' declared ``outputs`` as ``inputs`` so
stage 2 can read what stage 1 produced. The core wiring is provider-agnostic (tested with
the fake provider via the persisted queue entry); the Modal volume plumbing is tested
through the pure URI helpers + the native config.
"""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.providers.modal import ModalProvider, parse_volume_uri, volume_mounts
from hwsched.scheduler import DagRunner
from hwsched.spec import JobSpec, PipelineSpec, ResourcePlan
from hwsched.store.sqlite import SqliteStore


def _dag(tmp_path, provider=None):
    store = SqliteStore(str(tmp_path / "art.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    return DagRunner(HwschedConfig.defaults(), provider or FakeProvider(), store), store


def _stage2_entry(store):
    return next(e for e in store.list_queue() if e.spec.name == "stage2")


# --------------------------------------------------------------------------- #
# core wiring (provider-agnostic)
# --------------------------------------------------------------------------- #
def test_downstream_node_receives_upstream_outputs(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = PipelineSpec.model_validate({
        "name": "pipe",
        "jobs": [
            {"name": "stage1", "entrypoint": "m:f", "workload": "etl",
             "outputs": {"features": "volume://pipeline/features"}},
            {"name": "stage2", "entrypoint": "m:g", "workload": "generic",
             "depends_on": ["stage1"]},
        ],
    })
    result = dag.run_dag(pipeline)
    assert result.status == "succeeded"
    assert _stage2_entry(store).spec.inputs == {"features": "volume://pipeline/features"}


def test_explicit_inputs_override_upstream(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = PipelineSpec.model_validate({
        "name": "pipe",
        "jobs": [
            {"name": "stage1", "entrypoint": "m:f", "workload": "etl",
             "outputs": {"features": "volume://pipeline/features"}},
            {"name": "stage2", "entrypoint": "m:g", "workload": "generic",
             "depends_on": ["stage1"], "inputs": {"features": "volume://custom/override"}},
        ],
    })
    dag.run_dag(pipeline)
    assert _stage2_entry(store).spec.inputs["features"] == "volume://custom/override"


def test_node_without_deps_is_unchanged(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = PipelineSpec.model_validate({
        "name": "pipe",
        "jobs": [{"name": "solo", "entrypoint": "m:f", "workload": "generic"}],
    })
    dag.run_dag(pipeline)
    entry = next(e for e in store.list_queue() if e.spec.name == "solo")
    assert entry.spec.inputs == {}


def test_wiring_changes_idempotency_key():
    base = JobSpec.model_validate({"name": "s", "entrypoint": "m:f", "workload": "generic"})
    wired = base.model_copy(update={"inputs": {"features": "volume://pipeline/features"}})
    assert base.compute_idempotency_key() != wired.compute_idempotency_key()


# --------------------------------------------------------------------------- #
# Modal volume plumbing (pure helpers + native config)
# --------------------------------------------------------------------------- #
def test_parse_volume_uri():
    assert parse_volume_uri("volume://pipeline/features") == ("pipeline", "features")
    assert parse_volume_uri("volume://pipeline") == ("pipeline", "")
    assert parse_volume_uri("s3://bucket/key") is None
    assert parse_volume_uri("volume://") is None


def test_volume_mounts_dedupes_by_name():
    spec = JobSpec.model_validate({
        "name": "s", "entrypoint": "m:f", "workload": "generic",
        "inputs": {"a": "volume://pipeline/features", "b": "s3://x/y"},
        "outputs": {"c": "volume://pipeline/results", "d": "volume://other/z"},
    })
    assert volume_mounts(spec) == {"/vol/other": "other", "/vol/pipeline": "pipeline"}


def test_modal_native_config_includes_volumes():
    provider = ModalProvider()
    spec = JobSpec.model_validate({
        "name": "s", "entrypoint": "m:f", "workload": "generic",
        "inputs": {"feat": "volume://pipeline/features"},
        "outputs": {"res": "volume://pipeline/results"},
    })
    pjob = provider.translate(ResourcePlan(n_tasks=1), spec)
    assert pjob.native_config["volumes"] == {"/vol/pipeline": "pipeline"}


def test_modal_native_config_omits_volumes_when_none():
    provider = ModalProvider()
    spec = JobSpec.model_validate({"name": "s", "entrypoint": "m:f", "workload": "generic"})
    pjob = provider.translate(ResourcePlan(n_tasks=1), spec)
    assert "volumes" not in pjob.native_config
