"""B6: per-task retry of a partial sweep (docs/08 D5).

A fan-out job that finishes ``partial`` (some tasks failed) must retry ONLY the failed
tasks, not rerun the ones that succeeded -- so the follow-up run's cost reflects just the
retried subset. The pure retry-spec builder is tested directly; the end-to-end path runs
through the dispatcher with a provider that fails a subset on the first run and passes the
retry.
"""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import Dispatcher
from hwsched.scheduler.partial_retry import build_partial_retry_spec
from hwsched.spec import JobSpec
from hwsched.spec.enums import JobState
from hwsched.store.sqlite import SqliteStore


def _sweep(name: str = "sweep", n_tasks: int = 5) -> JobSpec:
    return JobSpec.model_validate(
        {"name": name, "entrypoint": "m:f", "workload": "param_sweep", "n_tasks": n_tasks}
    )


class _PartialThenPassProvider(FakeProvider):
    """Fails ``fail_indices`` on the original run; retry runs (name has ``#pt``) all pass."""

    def __init__(self, *args, fail_indices: set[int], **kw) -> None:
        super().__init__(*args, **kw)
        self._orig_fail = set(fail_indices)

    def submit(self, pjob):
        self._fail_indices = None if "#pt" in pjob.spec_name else set(self._orig_fail)
        return super().submit(pjob)


class _AlwaysPartialProvider(FakeProvider):
    """Every run (original and retry) fails the same-position subset -> partial forever."""

    def __init__(self, *args, fail_indices: set[int], **kw) -> None:
        super().__init__(*args, **kw)
        self._fail_indices = set(fail_indices)

    def submit(self, pjob):
        # Re-apply the subset each submit so a smaller retry set still leaves >=1 success.
        n = pjob.plan.n_tasks
        self._fail_indices = {i for i in range(n) if i % 2 == 1} or {0} if n > 1 else set()
        return super().submit(pjob)


def _disp(tmp_path, provider, *, config=None):
    store = SqliteStore(str(tmp_path / "p.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    return Dispatcher(config or HwschedConfig.defaults(), provider, store), store


# --------------------------------------------------------------------------- #
# pure retry-spec builder
# --------------------------------------------------------------------------- #
def test_builder_selects_only_failed_inputs():
    spec = _sweep(n_tasks=5)
    retry = build_partial_retry_spec(spec, [1, 3], generation=1)
    assert retry is not None
    assert retry.tasks == [1, 3]  # only failed indices
    assert retry.name == "sweep#pt1"
    assert retry.resolved_n_tasks == 2
    assert retry.params == {}


def test_builder_maps_grid_inputs():
    spec = JobSpec.model_validate({
        "name": "grid", "entrypoint": "m:f", "workload": "param_sweep",
        "params": {"a": [1, 2], "b": [3, 4]},  # 4 tasks: (1,3),(1,4),(2,3),(2,4)
    })
    retry = build_partial_retry_spec(spec, [0, 2], generation=2)
    assert retry.tasks == [{"a": 1, "b": 3}, {"a": 2, "b": 3}]
    assert retry.name == "grid#pt2"


def test_builder_returns_none_when_nothing_to_retry():
    assert build_partial_retry_spec(_sweep(n_tasks=5), [], generation=1) is None
    assert build_partial_retry_spec(_sweep(n_tasks=1), [0], generation=1) is None  # single task
    assert build_partial_retry_spec(_sweep(n_tasks=5), [9, 10], generation=1) is None  # OOB


def test_builder_strips_prior_generation_suffix():
    retry = build_partial_retry_spec(_sweep("sweep#pt1", n_tasks=5), [0], generation=2)
    assert retry.name == "sweep#pt2"  # not sweep#pt1#pt2


# --------------------------------------------------------------------------- #
# end-to-end through the dispatcher
# --------------------------------------------------------------------------- #
def test_partial_sweep_retries_only_failed_subset(tmp_path):
    disp, store = _disp(tmp_path, _PartialThenPassProvider(fail_indices={1, 3}))
    orig = disp.enqueue(_sweep("sweep", n_tasks=5))

    report = disp.run_until_idle()

    entries = {e.spec.name: e for e in store.list_queue()}
    retry = entries["sweep#pt1"]
    assert entries["sweep"].id == orig.id
    assert entries["sweep"].state is JobState.succeeded  # the original ran (partial)
    assert retry.state is JobState.succeeded
    assert retry.spec.tasks == [1, 3]
    assert retry.partial_generation == 1
    assert retry.id in report.retried

    # The retry's cost is only the 2 failed tasks -- not a rerun of all 5.
    orig_rec = store.get_run(entries["sweep"].run_id)
    retry_rec = store.get_run(retry.run_id)
    assert retry_rec.n_tasks == 2 and orig_rec.n_tasks == 5
    assert retry_rec.actual_cost_usd < orig_rec.actual_cost_usd


def test_partial_retry_disabled_by_config(tmp_path):
    cfg = HwschedConfig.model_validate({"scheduler": {"max_partial_retries": 0}})
    disp, store = _disp(tmp_path, _PartialThenPassProvider(fail_indices={1, 3}), config=cfg)
    disp.enqueue(_sweep("sweep", n_tasks=5))
    report = disp.run_until_idle()
    assert not any(e.spec.name.startswith("sweep#pt") for e in store.list_queue())
    assert report.retried == []


def test_partial_retry_is_bounded(tmp_path):
    # Retry keeps coming back partial; the generation bound stops it (no infinite loop).
    cfg = HwschedConfig.model_validate({"scheduler": {"max_partial_retries": 1}})
    disp, store = _disp(tmp_path, _AlwaysPartialProvider(fail_indices={1}), config=cfg)
    disp.enqueue(_sweep("sweep", n_tasks=5))
    disp.run_until_idle()
    generations = sorted(e.partial_generation for e in store.list_queue())
    assert max(generations) == 1  # one follow-up only, then it stops
