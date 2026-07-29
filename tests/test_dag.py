"""DAG pipeline engine tests: per-stage plans, whole-DAG budget, failure policies (docs/06 s4)."""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import DagRunner
from hwsched.spec import PipelineSpec
from hwsched.spec.enums import ErrorClass
from hwsched.store.sqlite import SqliteStore


def _job(name: str, deps: list[str] | None = None, on_failure: str | None = None) -> dict:
    d: dict = {"name": name, "entrypoint": "m:f", "workload": "generic"}
    if deps:
        d["depends_on"] = deps
    if on_failure:
        d["on_failure"] = on_failure
    return d


def _pipeline(jobs: list[dict], *, name: str = "p", budget: float | None = None) -> PipelineSpec:
    data: dict = {"name": name, "jobs": jobs}
    if budget is not None:
        data["budget"] = {"max_usd": budget}
    return PipelineSpec.model_validate(data)


def _dag(tmp_path, provider=None, *, monthly: float = 30.0):
    store = SqliteStore(str(tmp_path / "d.db"), monthly_budget_usd=monthly, reserve_usd=0.0)
    return DagRunner(HwschedConfig.defaults(), provider or FakeProvider(), store), store


class _FailNodeProvider(FakeProvider):
    """Fails only the node named ``fail_node`` (every attempt)."""

    def __init__(self, *args, fail_node: str, fail_class: ErrorClass = ErrorClass.deterministic, **kw):
        super().__init__(*args, **kw)
        self._fail_node = fail_node
        self._fail_class = fail_class

    def submit(self, pjob):
        self._fail_with = self._fail_class if pjob.spec_name == self._fail_node else None
        return super().submit(pjob)


class _FailOnceProvider(FakeProvider):
    """Fails ``fail_node`` on its first submission only, then succeeds (for retry tests)."""

    def __init__(self, *args, fail_node: str, **kw):
        super().__init__(*args, **kw)
        self._fail_node = fail_node
        self._seen: set[str] = set()

    def submit(self, pjob):
        if pjob.spec_name == self._fail_node and pjob.spec_name not in self._seen:
            self._seen.add(pjob.spec_name)
            self._fail_with = ErrorClass.transient
        else:
            self._fail_with = None
        return super().submit(pjob)


def _by_name(result):
    return {n.name: n for n in result.nodes}


# --------------------------------------------------------------------------- #
def test_plan_dag_sums_per_stage_costs(tmp_path):
    dag, _ = _dag(tmp_path)
    pipeline = _pipeline([_job("a"), _job("b", ["a"]), _job("c", ["b"])])
    plan = dag.plan_dag(pipeline)
    assert len(plan.nodes) == 3
    assert plan.total_high == sum(n.report.cost.high for n in plan.nodes)
    assert not plan.refused


def test_run_dag_runs_all_stages_in_order(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = _pipeline([_job("a"), _job("b", ["a"]), _job("c", ["b"])])
    result = dag.run_dag(pipeline)
    assert result.status == "succeeded"
    assert all(n.state == "succeeded" for n in result.nodes)
    assert store.ledger_state().spent_this_month >= 0.0


def test_whole_dag_budget_refuses_before_running(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = _pipeline([_job("a"), _job("b", ["a"]), _job("c", ["b"])], budget=0.0001)
    result = dag.run_dag(pipeline)
    assert result.status == "refused"
    assert all(n.state == "skipped" for n in result.nodes)  # nothing ran
    assert store.ledger_state().spent_this_month == 0.0


def test_failed_node_blocks_descendants(tmp_path):
    dag, _ = _dag(tmp_path, _FailNodeProvider(fail_node="b"))
    pipeline = _pipeline([_job("a"), _job("b", ["a"]), _job("c", ["b"])])
    result = dag.run_dag(pipeline)
    nodes = _by_name(result)
    assert nodes["a"].state == "succeeded"
    assert nodes["b"].state == "failed"
    assert nodes["c"].state == "skipped"  # blocked by b
    assert result.status == "partial"


def test_independent_branch_continues_after_failure(tmp_path):
    dag, _ = _dag(tmp_path, _FailNodeProvider(fail_node="a1"))
    pipeline = _pipeline([
        _job("a1"), _job("a2", ["a1"]),  # this branch fails at a1
        _job("b1"), _job("b2", ["b1"]),  # independent branch
    ])
    result = dag.run_dag(pipeline)
    nodes = _by_name(result)
    assert nodes["a1"].state == "failed" and nodes["a2"].state == "skipped"
    assert nodes["b1"].state == "succeeded" and nodes["b2"].state == "succeeded"
    assert result.status == "partial"


def test_fail_fast_aborts_remaining(tmp_path):
    dag, _ = _dag(tmp_path, _FailNodeProvider(fail_node="b"))
    pipeline = _pipeline([_job("a"), _job("b", ["a"], on_failure="fail_fast"), _job("c", ["b"])])
    result = dag.run_dag(pipeline)
    nodes = _by_name(result)
    assert nodes["b"].state == "failed"
    assert nodes["c"].state == "skipped"
    assert "aborted" in nodes["c"].message


def test_on_failure_retry_reattempts_and_succeeds(tmp_path):
    dag, _ = _dag(tmp_path, _FailOnceProvider(fail_node="b"))
    pipeline = _pipeline([_job("a"), _job("b", ["a"], on_failure="retry"), _job("c", ["b"])])
    result = dag.run_dag(pipeline)
    assert result.status == "succeeded"  # b recovered on retry, c then ran


def test_partial_rerun_skips_succeeded_nodes(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = _pipeline([_job("a"), _job("b", ["a"])])
    dag.run_dag(pipeline)
    spent = store.ledger_state().spent_this_month

    result = dag.run_dag(pipeline)  # identical -> idempotent skips, no extra spend
    assert result.status == "succeeded"
    assert store.ledger_state().spent_this_month == spent


def test_dry_run_pipeline_does_not_spend(tmp_path):
    dag, store = _dag(tmp_path)
    pipeline = _pipeline([_job("a"), _job("b", ["a"])])
    result = dag.run_dag(pipeline, dry_run=True)
    assert result.status == "planned"
    assert store.ledger_state().spent_this_month == 0.0
