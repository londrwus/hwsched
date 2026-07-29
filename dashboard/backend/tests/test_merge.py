"""Tests for joining the hwsched store with live Modal data (dashboard/backend/merge.py).

The regression these guard: in live-Modal mode the dashboard used to serve Modal data
*instead of* the hwsched store, so a job that finished showed up nowhere -- gone from
current jobs (its app stopped) and absent from history (Modal's billing report lags a
day). History must be the join of both sources.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dashboard.backend.merge import (  # noqa: E402
    job_key,
    merge_runs,
    merge_summary,
)
from dashboard.backend.models import RunView, SummaryResponse  # noqa: E402


def _run(
    id_: str,
    name: str,
    created: str,
    *,
    outcome: str = "succeeded",
    actual: float | None = None,
    est: float | None = None,
    source: str = "hwsched",
    app_id: str | None = None,
    duration: float | None = None,
) -> RunView:
    return RunView(
        id=id_,
        account_id="acme",
        account_name="acme",
        name=name,
        workload="etl" if source == "hwsched" else "modal-app",
        device="cpu",
        gpu_type=None,
        outcome=outcome,
        actual_cost_usd=actual,
        duration_s=duration,
        n_tasks=1,
        n_failed_tasks=0,
        peak_mem_mib=None,
        gpu_util=None,
        cpu_util=None,
        finished_at=created,
        created_at=created,
        error_class="none",
        error_message=None,
        est_cost_usd=est,
        source=source,
        app_id=app_id,
    )


def test_job_key_strips_app_prefix():
    assert job_key("hwsched-militia-canary") == "militia-canary"
    assert job_key("some-other-app") == "some-other-app"


def test_merge_pairs_hwsched_run_with_its_modal_app():
    store = [_run("r1", "militia-canary", "2026-07-24T18:21:23+00:00", est=0.0036)]
    modal = [
        _run(
            "ap-1",
            "hwsched-militia-canary",
            "2026-07-24T18:21:20+00:00",
            outcome="finished",
            actual=0.0023,
            source="modal",
            app_id="ap-1",
            duration=41.0,
        )
    ]
    merged = merge_runs(modal, store, 50)

    assert len(merged) == 1, "the same work must not be listed twice"
    row = merged[0]
    assert row.source == "hwsched"
    assert row.outcome == "succeeded"  # outcome only hwsched knows
    assert row.actual_cost_usd == 0.0023  # real cost only Modal knows
    assert row.est_cost_usd == 0.0036  # estimate preserved alongside
    assert row.duration_s == 41.0
    assert row.app_id == "ap-1"  # deep-link into Modal survives the join


def test_merge_keeps_unmatched_rows_from_both_sides():
    store = [_run("r1", "local-only", "2026-07-24T10:00:00+00:00")]
    modal = [
        _run("ap-9", "someone-elses-app", "2026-07-24T11:00:00+00:00",
             outcome="finished", actual=0.5, source="modal", app_id="ap-9")
    ]
    merged = merge_runs(modal, store, 50)
    assert {r.name for r in merged} == {"local-only", "someone-elses-app"}
    # newest first
    assert merged[0].name == "someone-elses-app"


def test_repeated_runs_of_one_job_match_nearest_in_time():
    """Five runs of the same job in one evening must not all collapse onto one app."""
    store = [
        _run("r1", "japan-census", "2026-07-24T18:29:31+00:00"),
        _run("r2", "japan-census", "2026-07-24T18:31:47+00:00"),
    ]
    modal = [
        _run("ap-a", "hwsched-japan-census", "2026-07-24T18:29:28+00:00",
             outcome="finished", actual=0.0008, source="modal", app_id="ap-a"),
        _run("ap-b", "hwsched-japan-census", "2026-07-24T18:31:44+00:00",
             outcome="finished", actual=0.0004, source="modal", app_id="ap-b"),
    ]
    merged = merge_runs(modal, store, 50)
    assert len(merged) == 2
    by_id = {r.id: r for r in merged}
    assert by_id["r1"].app_id == "ap-a"
    assert by_id["r2"].app_id == "ap-b"


def test_far_apart_runs_do_not_match():
    store = [_run("r1", "nightly", "2026-07-24T02:00:00+00:00")]
    modal = [_run("ap-x", "hwsched-nightly", "2026-07-24T20:00:00+00:00",
                  outcome="finished", actual=0.01, source="modal", app_id="ap-x")]
    merged = merge_runs(modal, store, 50)
    assert len(merged) == 2, "18h apart is a different run, not the same one"


def _summary() -> SummaryResponse:
    return SummaryResponse(
        monthly_budget_usd=30.0,
        spent_usd=0.3,
        committed_usd=0.0,
        remaining_usd=29.7,
        used_fraction=0.01,
        reserve_usd=0.0,
        active_jobs=0,
        queued_jobs=0,
        succeeded_jobs=0,
        failed_jobs=0,
        gpu_used=0,
        gpu_cap=10,
        containers_used=0,
        containers_cap=100,
        runs_this_month=0,
        success_rate=0.0,
        spend_by_account=[],
        alerts=[],
        data_source="modal",
    )


def test_merge_summary_recounts_outcomes_but_keeps_modal_spend():
    runs = [
        _run("r1", "a", "2026-07-24T10:00:00+00:00", outcome="succeeded"),
        _run("r2", "b", "2026-07-24T11:00:00+00:00", outcome="failed"),
        _run("ap-1", "c", "2026-07-24T12:00:00+00:00", outcome="finished", source="modal"),
    ]
    s = merge_summary(_summary(), [], runs)
    assert s.succeeded_jobs == 1
    assert s.failed_jobs == 1
    assert s.runs_this_month == 3
    # "finished" is an unknown outcome and must not inflate the success rate
    assert s.success_rate == 0.5
    # budget figures come from Modal and must survive untouched
    assert s.spent_usd == 0.3
    assert s.remaining_usd == 29.7
