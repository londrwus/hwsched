"""B3: DAG independent branches run concurrently under caps + budget (docs/06 s4, C2).

A ``_WaveProvider`` holds each submitted job ``running`` for one extra poll so overlap is
observable, and tracks the peak number of simultaneously-running containers. A diamond
``a -> {b,c} -> d`` must run b and c together when the container cap allows, and never
exceed the cap when it does not -- while the E2 failure semantics stay intact.
"""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import DagRunner
from hwsched.spec import Capabilities, JobStatus, PipelineSpec
from hwsched.spec.enums import ErrorClass, JobState
from hwsched.store.sqlite import SqliteStore


class _WaveProvider(FakeProvider):
    """Holds each job ``running`` for ``hold_polls`` polls, then completes; tracks the
    peak count of simultaneously in-flight jobs (their container footprint here is 1)."""

    def __init__(self, *args, hold_polls: int = 1, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._hold = hold_polls
        self._remaining: dict[str, int] = {}
        self._running: set[str] = set()
        self.max_running = 0

    def submit(self, pjob):
        handle = super().submit(pjob)
        self._remaining[handle.id] = self._hold
        self._running.add(handle.id)
        self.max_running = max(self.max_running, len(self._running))
        return handle

    def status(self, handle) -> JobStatus:
        left = self._remaining.get(handle.id, 0)
        if left > 0:
            self._remaining[handle.id] = left - 1
            self.max_running = max(self.max_running, len(self._running))
            return JobStatus(state=JobState.running, total_tasks=1, completed_tasks=0,
                             running_workers=handle.n_workers)
        self._running.discard(handle.id)
        return super().status(handle)


def _diamond(**extra) -> PipelineSpec:
    def job(name, deps=None, **kw):
        d = {"name": name, "entrypoint": "m:f", "workload": "param_sweep", **kw}
        if deps:
            d["depends_on"] = deps
        return d

    return PipelineSpec.model_validate({
        "name": "diamond",
        "jobs": [job("a"), job("b", ["a"]), job("c", ["a"]), job("d", ["b", "c"])],
        **extra,
    })


def _runner(tmp_path, provider, *, caps: Capabilities | None = None):
    store = SqliteStore(str(tmp_path / "g.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    if caps is not None:
        provider._caps = caps
    return DagRunner(HwschedConfig.defaults(), provider, store), store


def test_independent_branches_run_concurrently(tmp_path):
    caps = modal_capabilities().model_copy(update={"max_container_concurrency": 2})
    dag, _ = _runner(tmp_path, _WaveProvider(hold_polls=1), caps=caps)
    provider = dag.provider

    result = dag.run_dag(_diamond())
    assert result.status == "succeeded"
    assert all(n.state == "succeeded" for n in result.nodes)
    assert provider.max_running == 2  # b and c overlapped


def test_caps_are_never_exceeded(tmp_path):
    # Only ONE container allowed: b and c must serialize, never exceeding the cap.
    caps = modal_capabilities().model_copy(update={"max_container_concurrency": 1})
    dag, _ = _runner(tmp_path, _WaveProvider(hold_polls=1), caps=caps)
    provider = dag.provider

    result = dag.run_dag(_diamond())
    assert result.status == "succeeded"
    assert provider.max_running == 1  # never two at once


class _FailNodeWaveProvider(_WaveProvider):
    """Held wave provider that fails one named node deterministically (blocks descendants)."""

    def __init__(self, *args, fail_node: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._fail_node = fail_node

    def submit(self, pjob):
        self._fail_with = ErrorClass.deterministic if pjob.spec_name == self._fail_node else None
        return super().submit(pjob)


def test_dag_runs_under_conservative_budget(tmp_path):
    """A whole-DAG-approved pipeline must still run when the ledger is in the conservative
    band (>=95%): its nodes are exempt from the dispatcher's low-priority deferral (B1)."""
    from datetime import UTC, datetime

    from hwsched.spec import RunRecord
    from hwsched.spec.enums import Outcome

    dag, store = _runner(tmp_path, _WaveProvider(hold_polls=1))
    store.record_run(RunRecord(  # 95.3% used, ~$1.4 remaining -> a cheap DAG still fits
        id="seed", name="seed", signature="seed", actual_cost_usd=28.6,
        outcome=Outcome.succeeded, finished_at=datetime.now(UTC).isoformat()))

    result = dag.run_dag(_diamond())
    assert result.status == "succeeded"
    assert all(n.state == "succeeded" for n in result.nodes)


def test_failure_semantics_hold_under_parallelism(tmp_path):
    caps = modal_capabilities().model_copy(update={"max_container_concurrency": 4})
    dag, _ = _runner(tmp_path, _FailNodeWaveProvider(fail_node="b", hold_polls=1), caps=caps)

    result = dag.run_dag(_diamond())
    nodes = {n.name: n for n in result.nodes}
    assert nodes["a"].state == "succeeded"
    assert nodes["b"].state == "failed"
    assert nodes["c"].state == "succeeded"  # independent branch still ran
    assert nodes["d"].state == "skipped"  # blocked by b
    assert result.status == "partial"
