"""Telemetry-driven (dynamic) scoring: confidence tracks how much + how consistent the
history is, and the cost range comes from the empirical p10/p90 of measured $/task once
enough runs exist. The rule-engine floor + SAFETY_MULT stay fixed."""

from __future__ import annotations

import pytest

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost
from hwsched.profiler import build_signals
from hwsched.spec import HistorySignals, JobSpec, ResourcePlan
from hwsched.spec.enums import Device, Outcome
from hwsched.spec.telemetry import RunRecord
from hwsched.store.sqlite import SqliteStore


class _StubHistory:
    def __init__(self, hist: HistorySignals) -> None:
        self.hist = hist

    def lookup_history(self, signature: str) -> HistorySignals:
        return self.hist


@pytest.fixture
def caps():
    return modal_capabilities()


@pytest.fixture
def config():
    return HwschedConfig.defaults()


def _spec():
    return JobSpec(name="x", entrypoint="missing:fn", workload="param_sweep", framework="vectorbt")


# --------------------------------------------------------------------------- #
# HistorySignals.stability
# --------------------------------------------------------------------------- #
def test_stability_from_cv():
    assert HistorySignals().stability == 1.0  # unknown variance -> treated as stable
    assert HistorySignals(n_runs=5, duration_cv=0.0).stability == 1.0
    assert HistorySignals(n_runs=5, duration_cv=1.0).stability == 0.0
    assert HistorySignals(n_runs=5, duration_cv=0.25).stability == pytest.approx(0.75)
    # duration CV preferred over cost CV
    assert HistorySignals(n_runs=5, duration_cv=0.1, cost_cv=0.9).stability == pytest.approx(0.9)


# --------------------------------------------------------------------------- #
# dynamic confidence
# --------------------------------------------------------------------------- #
def test_confidence_rises_with_more_runs(config, tmp_path):
    one = build_signals(_spec(), config, history=_StubHistory(HistorySignals(n_runs=1)),
                        project_root=tmp_path)
    many = build_signals(_spec(), config, history=_StubHistory(HistorySignals(n_runs=30)),
                         project_root=tmp_path)
    assert many.base_confidence > one.base_confidence


def test_confidence_rises_with_lower_variance(config, tmp_path):
    noisy = build_signals(
        _spec(), config,
        history=_StubHistory(HistorySignals(n_runs=10, duration_cv=0.9)), project_root=tmp_path,
    )
    tight = build_signals(
        _spec(), config,
        history=_StubHistory(HistorySignals(n_runs=10, duration_cv=0.05)), project_root=tmp_path,
    )
    assert tight.base_confidence > noisy.base_confidence


def test_one_noisy_run_barely_moves_confidence(config, tmp_path):
    without = build_signals(_spec(), config, project_root=tmp_path)
    one_noisy = build_signals(
        _spec(), config,
        history=_StubHistory(HistorySignals(n_runs=1, duration_cv=1.0)), project_root=tmp_path,
    )
    # n=1 (run_factor 0.25), cv=1 (stability 0) -> +0.30*0.25*0.5 = +0.0375
    assert one_noisy.base_confidence == pytest.approx(without.base_confidence + 0.0375)


# --------------------------------------------------------------------------- #
# empirical cost range
# --------------------------------------------------------------------------- #
def _plan(n_tasks=100, confidence=0.8):
    return ResourcePlan(device=Device.cpu, cpu_cores=2, memory_mib=4096, n_tasks=n_tasks,
                        chunk_size=10, n_workers=10, est_task_time_s=30.0, confidence=confidence)


def test_range_from_measured_cv(caps):
    # measured per-task runtime with dispersion -> range widens by the CV, scaled to the
    # CURRENT expected (never a stale absolute dollar amount)
    hist = HistorySignals(n_runs=5, mean_task_time_s=30.0, task_time_cv=0.4)
    est = estimate_cost(_plan(), caps, safety_multiplier=1.2, history=hist)
    assert est.from_history is True
    # spread = min(1, 0.4) = 0.4 -> high = expected*(1.2+0.4), low = expected*(1-0.2)
    assert est.high == pytest.approx(est.expected * 1.6)
    assert est.low == pytest.approx(est.expected * 0.8)
    assert any("cv=0.40" in a for a in est.assumptions)


def test_safety_multiplier_is_a_floor_on_high(caps):
    # zero measured dispersion -> `high` still floored to expected * safety_multiplier
    hist = HistorySignals(n_runs=8, mean_task_time_s=30.0, task_time_cv=0.0)
    est = estimate_cost(_plan(), caps, safety_multiplier=1.2, history=hist)
    assert est.high == pytest.approx(est.expected * 1.2)
    assert est.low <= est.expected <= est.high


def test_below_threshold_uses_analytic_range(caps):
    # only 2 runs -> not enough measured dispersion; analytic confidence range instead
    hist = HistorySignals(n_runs=2, mean_task_time_s=30.0, task_time_cv=0.4)
    est = estimate_cost(_plan(confidence=0.8), caps, safety_multiplier=1.2, history=hist)
    # analytic: uncertainty = 0.5*(1-0.8)=0.1 -> high = expected*(1.2+0.1)
    assert est.high == pytest.approx(est.expected * 1.3)
    assert not any("cv=" in a for a in est.assumptions)


# --------------------------------------------------------------------------- #
# store computes the runtime + dispersion the scoring consumes
# --------------------------------------------------------------------------- #
def test_store_computes_runtime_dispersion():
    store = SqliteStore(":memory:")
    samples = zip([0.1, 0.2, 0.3, 0.4, 0.5], [10, 20, 30, 40, 50], [1, 2, 3, 4, 5], strict=True)
    for i, (cost, dur, tt) in enumerate(samples):
        store.record_run(
            RunRecord(id=f"r{i}", name="job", signature="sig", n_tasks=1,
                      actual_cost_usd=cost, duration_s=dur, task_time_s=tt, peak_mem_mib=1000.0,
                      outcome=Outcome.succeeded)
        )
    h = store.lookup_history("sig")
    assert h.n_runs == 5
    assert h.mean_task_time_s == pytest.approx(3.0)  # mean of 1..5
    assert h.task_time_cv and h.task_time_cv > 0
    assert h.cost_cv and h.cost_cv > 0
    assert h.duration_cv and h.duration_cv > 0
    # empty history -> all dispersion fields None, stability defaults to 1.0
    empty = store.lookup_history("nope")
    assert empty.n_runs == 0 and empty.task_time_cv is None and empty.stability == 1.0
