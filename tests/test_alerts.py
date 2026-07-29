"""B1: proactive budget alerts + conservative-mode automation (docs/08 B1, docs/05).

Covers the pure alert helpers, the runner's one-time crossing alerts, the conservative
clamp on planning (force min_cost, suppress the LLM), and the dispatcher's low-priority
deferral near the ceiling.
"""

from __future__ import annotations

from datetime import UTC, datetime

from hwsched.budget import (
    alerts_for_transition,
    crossed_thresholds,
    is_conservative,
    standing_alerts,
)
from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import Dispatcher, OnDemandRunner
from hwsched.spec import JobSpec, RunRecord
from hwsched.spec.enums import JobState, Outcome
from hwsched.store.base import LedgerState
from hwsched.store.sqlite import SqliteStore

THRESHOLDS = [0.5, 0.8, 0.95]
MONTHLY = 30.0


def _ledger(spent: float, *, monthly: float = MONTHLY, committed: float = 0.0) -> LedgerState:
    return LedgerState(
        window="2026-07", monthly_budget_usd=monthly, reserve_usd=0.0,
        spent_this_month=spent, committed=committed,
    )


def _spec(name: str = "job", priority: int = 0) -> JobSpec:
    return JobSpec.model_validate(
        {"name": name, "entrypoint": "m:f", "workload": "param_sweep", "priority": priority}
    )


def _expected_cost(spec: JobSpec) -> float:
    """The FakeProvider records ``plan.est_cost_usd`` (the expected estimate) as actual
    spend, so a spec's realized spend is exactly its expected cost off an empty ledger."""
    store = SqliteStore(":memory:", monthly_budget_usd=MONTHLY, reserve_usd=0.0)
    return OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store).plan(spec).cost.expected


def _store(tmp_path, name: str) -> SqliteStore:
    return SqliteStore(str(tmp_path / name), monthly_budget_usd=MONTHLY, reserve_usd=0.0)


def _seed_spend(store: SqliteStore, amount: float, *, key: str = "seed") -> None:
    """File a synthetic succeeded run so the ledger reflects prior spend this window."""
    store.record_run(RunRecord(
        id=key, name="seed", signature="seed", actual_cost_usd=amount,
        outcome=Outcome.succeeded, finished_at=datetime.now(UTC).isoformat(),
    ))


def _seed_to_straddle(store: SqliteStore, threshold: float, cost: float) -> None:
    """Seed spend so that running one job of *cost* crosses *threshold* exactly once:
    before-fraction just under it, after-fraction just over it."""
    _seed_spend(store, threshold * MONTHLY - 0.5 * cost)


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #
def test_crossed_thresholds_reports_only_newly_passed():
    assert crossed_thresholds(0.4, 0.85, THRESHOLDS) == [0.5, 0.8]
    assert crossed_thresholds(0.81, 0.9, THRESHOLDS) == []  # already past 0.8, not yet 0.95
    assert crossed_thresholds(0.9, 0.99, THRESHOLDS) == [0.95]


def test_alerts_for_transition_marks_conservative_band():
    alerts = alerts_for_transition(_ledger(28.0), _ledger(29.0), THRESHOLDS)
    assert [a.threshold for a in alerts] == [0.95]
    assert alerts[0].conservative is True
    assert "conservative mode" in alerts[0].message


def test_standing_alerts_lists_all_exceeded():
    alerts = standing_alerts(_ledger(24.5), THRESHOLDS)  # 81.7%
    assert [a.threshold for a in alerts] == [0.5, 0.8]


def test_is_conservative_at_threshold():
    assert is_conservative(_ledger(28.5)) is True  # exactly 95%
    assert is_conservative(_ledger(28.4)) is False


# --------------------------------------------------------------------------- #
# runner: one-time crossing alert on the next run
# --------------------------------------------------------------------------- #
def test_run_surfaces_one_time_threshold_alert(tmp_path):
    spec = _spec("crosser")
    cost = _expected_cost(spec)
    store = _store(tmp_path, "a.db")
    _seed_to_straddle(store, 0.8, cost)  # one job crosses exactly 80%
    runner = OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store)

    result = runner.run(spec)
    assert result.status is JobState.succeeded
    assert len(result.alerts) == 1
    assert "80%" in result.alerts[0]


def test_run_below_threshold_emits_no_alert(tmp_path):
    store = _store(tmp_path, "a.db")
    runner = OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store)
    result = runner.run(_spec("cheap"))
    assert result.alerts == []  # nowhere near 50%


# --------------------------------------------------------------------------- #
# conservative-mode automation
# --------------------------------------------------------------------------- #
def test_conservative_mode_clamps_planning(tmp_path):
    store = _store(tmp_path, "c.db")
    _seed_spend(store, 28.6)  # 95.3% -> conservative band
    runner = OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store)

    report = runner.plan(_spec("late"))
    text = " ".join(report.plan.rationale)
    assert "Conservative mode" in text
    assert report.outcome.conservative_mode is True


def test_conservative_mode_suppresses_forced_llm(tmp_path):
    from tests.test_llm import _base_plan, _FakeLLM, _signals
    from tests.test_llm import _spec as _llm_spec

    store = _store(tmp_path, "c.db")
    _seed_spend(store, 29.0)  # deep in the conservative band
    fake = _FakeLLM('{"device":"gpu","gpu_type":"L4","gpu_count":1,"reason":"upgrade"}')
    runner = OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store, llm_client=fake)

    # Even with force_llm, conservative mode keeps the deterministic rule plan.
    result = runner._maybe_llm_refine(
        _signals(), _base_plan(confidence=0.1), _llm_spec(), None, True, conservative=True
    )
    assert fake.calls == 0
    assert result.used is False
    assert any("conservative mode" in r for r in result.plan.rationale)


def test_dispatcher_defers_low_priority_in_conservative_mode(tmp_path):
    store = _store(tmp_path, "d.db")
    _seed_spend(store, 28.7)  # 95.7% -> conservative
    disp = Dispatcher(HwschedConfig.defaults(), FakeProvider(), store)
    low = disp.enqueue(_spec("low", priority=0))
    high = disp.enqueue(_spec("high", priority=5))

    disp.tick()
    assert store.get_queue_entry(low.id).state is JobState.deferred
    # The urgent job is exempt from conservative deferral: it still runs (budget permitting).
    assert store.get_queue_entry(high.id).state is JobState.succeeded


def test_dispatcher_tick_reports_alerts(tmp_path):
    spec = _spec("j", priority=5)  # urgent so conservative deferral never applies here
    cost = _expected_cost(spec)
    store = _store(tmp_path, "e.db")
    _seed_to_straddle(store, 0.5, cost)
    disp = Dispatcher(HwschedConfig.defaults(), FakeProvider(), store)
    disp.enqueue(spec)
    report = disp.tick()
    assert any("50%" in a for a in report.alerts)
