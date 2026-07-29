"""End-to-end API tests for the dashboard in live-Modal mode.

Uses FastAPI's TestClient and monkeypatches the account resolution + snapshot
fetch, so the whole request path (routing, dispatch, response models) is
exercised against synthetic real-shaped Modal data -- no network, no SDK.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dashboard.backend import app as app_module  # noqa: E402
from dashboard.backend import live as live_module  # noqa: E402
from dashboard.backend.accounts import Account  # noqa: E402
from dashboard.backend.modal_live import ModalApp, ModalReportRow, ModalSnapshot  # noqa: E402


@pytest.fixture()
def client(monkeypatch):
    accts = [
        Account(id="acme", name="acme", monthly_budget_usd=7.0, token_id="ak-a", token_secret="as-a"),
        Account(id="beta", name="beta", monthly_budget_usd=30.0, token_id="ak-b", token_secret="as-b"),
    ]
    day = datetime(2026, 7, 17, tzinfo=UTC)
    snaps = {
        "acme": ModalSnapshot(
            account_id="acme",
            ok=True,
            workspace="acme-ws",
            spent_usd=0.05,
            apps=[
                ModalApp("ap-run", "live-sweep", "live-sweep", "running", "APP_STATE_EPHEMERAL",
                         day.timestamp(), None, 2),
            ],
            report=[ModalReportRow("ap-train", "beacon-train", "main", day, 0.05, {"CPU": 0.05})],
        ),
        "beta": ModalSnapshot(
            account_id="beta",
            ok=True,
            workspace="beta-ws",
            spent_usd=0.0,
            apps=[],
            report=[ModalReportRow("ap-g", "hazard", "main", day, 0.01, {"A10G": 0.01})],
        ),
    }

    monkeypatch.setattr(app_module, "resolve_accounts", lambda: accts)
    monkeypatch.setattr(live_module, "get_snapshots", lambda accounts, ttl=20.0: snaps)
    monkeypatch.delenv("HWSCHED_DASH_SAMPLE", raising=False)  # ensure not sample-forced
    return TestClient(app_module.app)


def test_health_reports_modal_source(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "live"
    assert body["source"] == "modal"
    assert {a["id"] for a in body["accounts"]} == {"acme", "beta"}


def test_accounts_have_real_spend(client):
    rows = client.get("/api/accounts").json()
    by_id = {a["id"]: a for a in rows}
    assert by_id["acme"]["spent_usd"] == 0.05
    assert by_id["acme"]["monthly_budget_usd"] == 7.0
    assert by_id["acme"]["workspace"] == "acme-ws"
    assert by_id["acme"]["active_jobs"] == 1
    assert by_id["beta"]["remaining_usd"] == 30.0


def test_summary_aggregates_and_is_modal(client):
    s = client.get("/api/summary").json()
    assert s["data_source"] == "modal"
    assert s["monthly_budget_usd"] == 37.0
    assert round(s["spent_usd"], 4) == 0.05
    assert s["active_jobs"] == 1
    assert s["containers_used"] == 2
    assert s["runs_this_month"] == 2


def test_jobs_shows_running_app(client):
    jobs = client.get("/api/jobs").json()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "running"
    assert jobs[0]["name"] == "live-sweep"
    assert jobs[0]["app_id"] == "ap-run"


def test_jobs_scoped_to_account(client):
    jobs = client.get("/api/jobs", params={"account": "beta"}).json()
    assert jobs == []  # beta has no running apps


def test_spend_endpoint_breakdown(client):
    sp = client.get("/api/spend").json()
    assert sp["window"].startswith("2026-")
    resources = {r["resource"] for r in sp["by_resource"]}
    assert "CPU" in resources and "A10G" in resources
    assert round(sp["total_usd"], 3) == 0.060
    # GPU app is flagged as a gpu device
    gpu_apps = [a for a in sp["by_app"] if a["device"] == "gpu"]
    assert any(a["name"] == "hazard" for a in gpu_apps)


def test_budget_totals(client):
    b = client.get("/api/budget").json()
    assert b["totals"]["monthly_budget_usd"] == 37.0
    assert round(b["totals"]["spent_this_month"], 3) == 0.05
