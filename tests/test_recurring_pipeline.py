"""B5: a pipeline (DAG) registered on the recurring scheduler runs the whole DAG on each
due fire, through the whole-DAG budget guard (docs/06 s3+s4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import RecurringScheduler
from hwsched.spec import PipelineSpec
from hwsched.spec.enums import CatchupPolicy
from hwsched.store.sqlite import SqliteStore

T0 = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)


def _pipeline(schedule: str = "1h") -> PipelineSpec:
    return PipelineSpec.model_validate({
        "name": "nightly-dag",
        "schedule": schedule,
        "jobs": [
            {"name": "a", "entrypoint": "m:f", "workload": "etl",
             "outputs": {"x": "volume://p/x"}},
            {"name": "b", "entrypoint": "m:g", "workload": "generic", "depends_on": ["a"]},
        ],
    })


def _sched(tmp_path, *, provider=None, monthly: float = 30.0):
    store = SqliteStore(str(tmp_path / "rp.db"), monthly_budget_usd=monthly, reserve_usd=0.0)
    return RecurringScheduler(HwschedConfig.defaults(), store, provider or FakeProvider()), store


def test_add_pipeline_schedule_persists(tmp_path):
    sched, store = _sched(tmp_path)
    s = sched.add(_pipeline("6h"), now=T0)
    assert s.is_pipeline
    assert s.next_run == (T0 + timedelta(hours=6)).isoformat()
    reloaded = store.get_schedule(s.id)
    assert reloaded is not None and reloaded.is_pipeline
    assert reloaded.spec.name == "nightly-dag"


def test_tick_runs_pipeline_dag_once(tmp_path):
    sched, store = _sched(tmp_path)
    s = sched.add(_pipeline("1h"), now=T0)

    report = sched.tick(now=T0 + timedelta(hours=1, minutes=1))
    assert report.ran == [s.id]
    assert report.enqueued == []  # pipelines run inline, not via the queue
    assert store.ledger_state().spent_this_month > 0.0
    assert len(store.list_runs()) == 2  # both stages recorded

    advanced = store.get_schedule(s.id)
    assert advanced.runs_count == 1
    assert datetime.fromisoformat(advanced.next_run) > T0 + timedelta(hours=1)


def test_pipeline_backfill_runs_each_missed_fire(tmp_path):
    sched, store = _sched(tmp_path)
    sched.add(_pipeline("1h"), now=T0, catchup=CatchupPolicy.backfill)
    sched.tick(now=T0 + timedelta(hours=3))  # 3 missed fires
    # 3 fires x 2 nodes, each fire keyed distinctly -> 6 distinct runs.
    assert len(store.list_runs(limit=100)) == 6


def test_pipeline_skip_collapses_missed_ticks(tmp_path):
    sched, store = _sched(tmp_path)
    sched.add(_pipeline("1h"), now=T0, catchup=CatchupPolicy.skip)
    sched.tick(now=T0 + timedelta(hours=3))
    assert len(store.list_runs(limit=100)) == 2  # one fire only


def test_pipeline_is_budget_deferred_when_broke(tmp_path):
    sched, store = _sched(tmp_path, monthly=0.0)
    s = sched.add(_pipeline("1h"), now=T0)
    report = sched.tick(now=T0 + timedelta(hours=1, minutes=1))
    assert report.ran == [s.id]
    assert store.ledger_state().spent_this_month == 0.0  # whole-DAG guard refused it
    assert any("refused" in w for w in report.warnings)


def test_re_tick_same_fire_is_idempotent(tmp_path):
    sched, store = _sched(tmp_path)
    s = sched.add(_pipeline("1h"), now=T0)
    sched.tick(now=T0 + timedelta(hours=1, minutes=1))
    spent = store.ledger_state().spent_this_month

    # Force a re-run of the SAME fire by rewinding last_run/next_run, then tick again.
    reloaded = store.get_schedule(s.id)
    reloaded.last_run = None
    reloaded.next_run = (T0 + timedelta(hours=1)).isoformat()
    store.update_schedule(reloaded)
    sched.tick(now=T0 + timedelta(hours=1, minutes=2))
    # Same per-fire idempotency keys -> nodes skip, no extra spend.
    assert store.ledger_state().spent_this_month == spent


def test_no_provider_skips_pipeline_with_warning(tmp_path):
    store = SqliteStore(str(tmp_path / "np.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    sched = RecurringScheduler(HwschedConfig.defaults(), store, provider=None)
    sched.add(_pipeline("1h"), now=T0)
    report = sched.tick(now=T0 + timedelta(hours=1, minutes=1))
    assert report.ran == []
    assert any("no provider" in w for w in report.warnings)
    assert store.ledger_state().spent_this_month == 0.0
