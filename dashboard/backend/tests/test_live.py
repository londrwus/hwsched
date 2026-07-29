"""Unit tests for the live-Modal builders (dashboard/backend/live.py).

These use synthetic ``ModalSnapshot`` objects only -- no network, no Modal SDK
calls -- so they assert the real mapping logic: spend from the billing report,
GPU detection, per-day/per-resource aggregation, and app -> job mapping.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dashboard.backend.accounts import Account  # noqa: E402
from dashboard.backend.live import (  # noqa: E402
    _device_for_costs,
    _is_gpu_resource,
    build_live_accounts,
    build_live_budget,
    build_live_jobs,
    build_live_runs,
    build_live_spend,
    build_live_summary,
)
from dashboard.backend.modal_live import (  # noqa: E402
    ModalApp,
    ModalReportRow,
    ModalSnapshot,
    _norm_state,
    _to_float,
    _ts,
)


def _acct(id_: str, budget: float) -> Account:
    return Account(id=id_, name=id_, monthly_budget_usd=budget, token_id="ak-x", token_secret="as-x")


def _snapshot() -> tuple[Account, ModalSnapshot]:
    acct = _acct("acme", 7.0)
    day = datetime(2026, 7, 17, tzinfo=UTC)
    day2 = datetime(2026, 7, 18, tzinfo=UTC)
    snap = ModalSnapshot(
        account_id="acme",
        ok=True,
        workspace="acme-ws",
        spent_usd=0.05,
        apps=[
            ModalApp(
                app_id="ap-run",
                name="live-sweep",
                description="live-sweep",
                state="running",
                raw_state="APP_STATE_EPHEMERAL",
                created_at=day.timestamp(),
                stopped_at=None,
                n_running_tasks=3,
            ),
        ],
        report=[
            ModalReportRow("ap-train", "beacon-train", "main", day, 0.030, {"CPU": 0.026, "Memory": 0.004}),
            ModalReportRow("ap-gpu", "hazard-v1", "main", day2, 0.010, {"A10G": 0.009, "CPU": 0.001}),
        ],
    )
    return acct, snap


def test_to_float_and_gpu_detection():
    assert _to_float("0.0515") == 0.0515
    assert _to_float(None) == 0.0
    assert _to_float("garbage") == 0.0
    assert _is_gpu_resource("A10G") is True
    assert _is_gpu_resource("H100") is True
    assert _is_gpu_resource("GPU (T4)") is True
    assert _is_gpu_resource("CPU") is False
    assert _is_gpu_resource("Memory") is False


def test_norm_state_deployed_with_tasks_is_running():
    assert _norm_state("APP_STATE_EPHEMERAL", 1) == "running"
    assert _norm_state("APP_STATE_DEPLOYED", 0) == "deployed"
    assert _norm_state("APP_STATE_DEPLOYED", 2) == "running"
    assert _norm_state("APP_STATE_STOPPED", 0) == "stopped"


def test_device_for_costs_picks_gpu():
    device, gpu = _device_for_costs({"CPU": 0.001, "A10G": 0.009})
    assert device == "gpu"
    assert gpu == "A10G"
    device, gpu = _device_for_costs({"CPU": 0.02, "Memory": 0.003})
    assert device == "cpu"
    assert gpu is None


def test_build_live_accounts_maps_spend_and_budget():
    pairs = [_snapshot()]
    rows = build_live_accounts(pairs)
    assert len(rows) == 1
    r = rows[0]
    assert r.workspace == "acme-ws"
    assert r.monthly_budget_usd == 7.0
    assert r.spent_usd == 0.05
    assert r.remaining_usd == 6.95
    assert r.active_jobs == 1  # one running app
    assert r.running_tasks == 3
    assert 0.007 < r.used_fraction < 0.008


def test_build_live_summary_aggregates():
    pairs = [_snapshot()]
    s = build_live_summary(pairs)
    assert s.data_source == "modal"
    assert s.spent_usd == 0.05
    assert s.monthly_budget_usd == 7.0
    assert s.active_jobs == 1
    assert s.containers_used == 3  # running tasks
    assert s.runs_this_month == 2  # two billed apps in the report
    # spend series has the two days; resources include a GPU key
    assert {p.date for p in s.spend_series} == {"2026-07-17", "2026-07-18"}
    resources = {r.resource for r in s.spend_by_resource}
    assert "A10G" in resources and "CPU" in resources


def test_build_live_jobs_from_running_apps():
    pairs = [_snapshot()]
    jobs = build_live_jobs(pairs, None, None, 50)
    assert len(jobs) == 1
    j = jobs[0]
    assert j.state == "running"
    assert j.name == "live-sweep"
    assert j.app_id == "ap-run"
    assert j.n_tasks == 3
    assert j.environment == "main"


def test_build_live_runs_and_spend_breakdown():
    pairs = [_snapshot()]
    runs = build_live_runs(pairs, 50)
    names = {r.name for r in runs}
    assert names == {"beacon-train", "hazard-v1"}
    gpu_run = next(r for r in runs if r.name == "hazard-v1")
    assert gpu_run.device == "gpu"
    assert gpu_run.gpu_type == "A10G"

    spend = build_live_spend(pairs)
    assert round(spend.total_usd, 3) == 0.040
    top = spend.by_app[0]
    assert top.name == "beacon-train"  # largest spend first
    assert round(top.usd, 3) == 0.030


class _PbTimestamp:
    """Stand-in for the protobuf Timestamp shape older Modal SDKs returned."""

    def __init__(self, seconds: int, nanos: int = 0):
        self.seconds = seconds
        self.nanos = nanos


def test_ts_accepts_float_and_protobuf_timestamps():
    # Current SDKs hand back plain epoch floats. Reading only the protobuf shape made
    # every app's created_at None, so jobs had no real start time.
    assert _ts(1784918215.5) == 1784918215.5
    assert _ts(_PbTimestamp(1784918215)) == 1784918215.0
    # unset means "never" in both encodings
    assert _ts(0.0) is None
    assert _ts(_PbTimestamp(0)) is None
    assert _ts(None) is None


def test_finished_apps_appear_in_history_before_billing_catches_up():
    """A job that stopped today must show in history immediately.

    Modal's billing report lags, so building history from billing alone made a
    completed run vanish from the dashboard entirely until the next day.
    """
    acct = _acct("acme", 30.0)
    started = datetime(2026, 7, 24, 18, 21, 0, tzinfo=UTC)
    stopped = datetime(2026, 7, 24, 18, 22, 30, tzinfo=UTC)
    snap = ModalSnapshot(
        account_id="acme",
        ok=True,
        apps=[
            ModalApp("ap-done", "hwsched-militia-canary", "", "stopped", "APP_STATE_STOPPED",
                     started.timestamp(), stopped.timestamp(), 0),
            ModalApp("ap-up", "hwsched-live", "", "running", "APP_STATE_EPHEMERAL",
                     started.timestamp(), None, 4),
        ],
        report=[],  # billing has not caught up with either app yet
    )
    runs = build_live_runs([(acct, snap)], 50)

    assert [r.id for r in runs] == ["ap-done"], "only the finished app is history"
    row = runs[0]
    assert row.name == "hwsched-militia-canary"
    assert row.duration_s == 90.0
    assert row.finished_at is not None and row.finished_at.startswith("2026-07-24T18:22:30")
    # AppList cannot tell us whether the work succeeded -- don't claim that it did.
    assert row.outcome == "finished"
    assert row.actual_cost_usd is None


def test_running_app_is_not_also_listed_as_history():
    """A live app that has already started billing belongs in jobs, not history."""
    acct = _acct("acme", 30.0)
    started = datetime(2026, 7, 24, 18, 0, tzinfo=UTC)
    snap = ModalSnapshot(
        account_id="acme",
        ok=True,
        apps=[
            ModalApp("ap-up", "hwsched-live", "", "running", "APP_STATE_EPHEMERAL",
                     started.timestamp(), None, 8),
        ],
        report=[ModalReportRow("ap-up", "hwsched-live", "main", started, 0.1, {"CPU": 0.1})],
    )
    assert build_live_runs([(acct, snap)], 50) == []
    assert [j.id for j in build_live_jobs([(acct, snap)], None, None, 50)] == ["ap-up"]


def test_stale_billing_is_surfaced_as_an_alert():
    acct = _acct("acme", 30.0)
    snap = ModalSnapshot(
        account_id="acme",
        ok=True,
        spent_usd=0.3,
        billing_ok=False,
        billing_error="ResourceExhaustedError: Rate limit exceeded",
        report=[],
    )
    s = build_live_summary([(acct, snap)])
    assert any("stale" in a for a in s.alerts), s.alerts


def test_build_live_budget_totals():
    pairs = [_snapshot(), (_acct("beta", 30.0), ModalSnapshot(account_id="beta", ok=True, spent_usd=1.0))]
    b = build_live_budget(pairs)
    assert len(b.ledgers) == 2
    assert b.totals.monthly_budget_usd == 37.0
    assert b.totals.spent_this_month == 1.05
    assert b.totals.remaining == 35.95
