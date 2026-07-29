"""FastAPI app for the hwsched monitoring dashboard (read-only).

Serves real data across one or more accounts, choosing the richest source available:

1. **live Modal** — accounts in ``accounts.json`` that carry Modal API credentials
   are read straight from Modal's control plane (month-to-date spend, running apps,
   billing breakdown). This is the primary, real-data path.
2. **live hwsched store** — accounts pointing at a local hwsched SQLite run store
   with data (queue / runs / schedules / ledger).
3. **sample** — a rich built-in dataset, used only when nothing live is available
   (or forced with ``HWSCHED_DASH_SAMPLE=1``), so the dashboard never looks empty.

Everything is strictly read-only and never mutates a store or Modal. The active
source is reported by ``/api/health`` (``mode`` + ``source``).

Run from the repo root:
    python -m dashboard.backend            # uvicorn on http://127.0.0.1:8787
    uvicorn dashboard.backend.app:app --port 8787
"""

from __future__ import annotations

import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

# --- sys.path bootstrap: make ``hwsched`` and ``dashboard.backend`` importable from any CWD.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fastapi import FastAPI, Query  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from dashboard.backend.accounts import resolve_accounts, store_owner_ids  # noqa: E402
from dashboard.backend.data import (  # noqa: E402
    AccountData,
    build_accounts,
    build_budget,
    build_jobs,
    build_runs,
    build_schedules,
    build_spend,
    build_summary,
    load_live_account,
    scope,
)
from dashboard.backend.live import (  # noqa: E402
    Pair,
    any_ok,
    build_live_accounts,
    build_live_budget,
    build_live_job_detail,
    build_live_jobs,
    build_live_runs,
    build_live_schedules,
    build_live_spend,
    build_live_summary,
    load_live_pairs,
    scope_pairs,
)
from dashboard.backend.merge import merge_jobs, merge_runs, merge_summary  # noqa: E402
from dashboard.backend.modal_live import get_snapshots, start_background_refresh  # noqa: E402
from dashboard.backend.models import (  # noqa: E402
    AccountRef,
    AccountSummary,
    BudgetResponse,
    HealthResponse,
    JobDetail,
    JobView,
    RunView,
    SchedulesResponse,
    SpendResponse,
    SummaryResponse,
)
from dashboard.backend.sample_data import build_sample_accounts  # noqa: E402

app = FastAPI(
    title="hwsched dashboard API",
    version="0.2.0",
    summary="Read-only aggregation over live Modal accounts (and hwsched run stores).",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:4173"],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _warm_live_cache() -> None:
    """Prime the live-Modal cache before serving, then keep it warm in the background.

    Priming synchronously means the very first request already sees live data (no brief
    "sample" flash on a cold start), and the background thread ensures later requests
    never block on a multi-account fetch (which would otherwise time out the frontend
    into its offline mock)."""
    if _sample_forced():
        return
    try:
        accts = [a for a in resolve_accounts() if a.has_modal_creds]
        if accts:
            # The first fetch on a freshly-created event loop can fail transiently;
            # retry a few times (bounded) so the first served request is already live.
            for attempt in range(4):
                snaps = get_snapshots(accts, ttl=0.0)  # blocking, bounded by timeouts
                if any(s.ok for s in snaps.values()):
                    break
                if attempt < 3:
                    time.sleep(1.5)
    except Exception:  # noqa: BLE001 -- never let priming break startup
        pass
    start_background_refresh(resolve_accounts, interval=12.0)


# --------------------------------------------------------------------------- #
# mode + source resolution
# --------------------------------------------------------------------------- #
def _sample_forced() -> bool:
    return os.environ.get("HWSCHED_DASH_SAMPLE", "").strip().lower() in {"1", "true", "yes", "on"}


class Dashboard:
    """Resolved data source for one request cycle.

    ``source`` is one of ``"modal"`` | ``"hwsched"`` | ``"sample"``. ``mode`` is
    ``"live"`` for modal/hwsched and ``"sample"`` for sample.

    In ``modal`` mode ``pairs`` and ``data`` are populated **together**: Modal is
    authoritative for spend and live app state, while the hwsched store contributes the
    run history, outcomes and plans that Modal cannot know. They are joined per endpoint
    (see ``dashboard.backend.merge``) rather than one shadowing the other.
    """

    def __init__(self, mode: str, source: str, pairs: list[Pair] | None, data: list[AccountData] | None):
        self.mode = mode
        self.source = source
        self.pairs = pairs or []
        self.data = data or []

    @property
    def is_modal(self) -> bool:
        return self.source == "modal"

    def account_refs(self) -> list[AccountRef]:
        if self.is_modal:
            return [AccountRef(id=a.id, name=a.name, plan=a.plan) for a, _ in self.pairs]
        return [AccountRef(id=a.account.id, name=a.account.name, plan=a.account.plan) for a in self.data]

    def store(self, account_id: str | None) -> list[AccountData]:
        """Store-backed data for the requested scope (empty when there is none)."""
        return scope(self.data, account_id)


def load_dashboard() -> Dashboard:
    """Resolve the richest available data source (see module docstring)."""
    if _sample_forced():
        return Dashboard("sample", "sample", None, build_sample_accounts())

    accounts = resolve_accounts()
    # Read each account's hwsched store once. Only the accounts that actually own a
    # store are read, so a single local run store is not duplicated across every
    # configured workspace.
    owners = store_owner_ids(accounts)
    live = [load_live_account(a, read_store=a.id in owners) for a in accounts]

    # 1) live Modal — preferred whenever any account carries credentials. The store
    #    data rides along so history/outcomes survive even in Modal mode.
    if any(a.has_modal_creds for a in accounts):
        pairs = load_live_pairs(accounts)
        if any_ok(pairs):
            return Dashboard("live", "modal", pairs, live)

    # 2) live hwsched store.
    if any(a.has_data for a in live):
        return Dashboard("live", "hwsched", None, live)

    # 3) sample fallback.
    return Dashboard("sample", "sample", None, build_sample_accounts())


# --------------------------------------------------------------------------- #
# endpoints (all GET, read-only)
# --------------------------------------------------------------------------- #
@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    dash = load_dashboard()
    return HealthResponse(
        mode=dash.mode,
        source=dash.source,
        accounts=dash.account_refs(),
        generated_at=datetime.now(UTC).isoformat(),
    )


@app.get("/api/accounts", response_model=list[AccountSummary])
def accounts() -> list[AccountSummary]:
    dash = load_dashboard()
    if dash.is_modal:
        return build_live_accounts(dash.pairs)
    return build_accounts(dash.data)


def _jobs(
    dash: Dashboard, account: str | None, state: str | None, workload: str | None, limit: int
) -> list[JobView]:
    if dash.is_modal:
        return merge_jobs(
            build_live_jobs(scope_pairs(dash.pairs, account), state=state, workload=workload, limit=limit),
            build_jobs(dash.store(account), state=state, workload=workload, limit=limit),
            limit=limit,
        )
    return build_jobs(scope(dash.data, account), state=state, workload=workload, limit=limit)


def _runs(dash: Dashboard, account: str | None, limit: int) -> list[RunView]:
    if dash.is_modal:
        return merge_runs(
            build_live_runs(scope_pairs(dash.pairs, account), limit=limit),
            build_runs(dash.store(account), limit=limit),
            limit=limit,
        )
    return build_runs(scope(dash.data, account), limit=limit)


@app.get("/api/summary", response_model=SummaryResponse)
def summary(account: str | None = Query(default=None)) -> SummaryResponse:
    dash = load_dashboard()
    if dash.is_modal:
        base = build_live_summary(scope_pairs(dash.pairs, account))
        # Recount jobs/runs off the merged lists so outcomes recorded by hwsched are
        # reflected; budget and spend stay exactly as Modal reported them.
        return merge_summary(
            base,
            _jobs(dash, account, None, None, 1000),
            _runs(dash, account, 1000),
        )
    return build_summary(scope(dash.data, account), data_source=dash.source)


@app.get("/api/jobs", response_model=list[JobView])
def jobs(
    account: str | None = Query(default=None),
    state: str | None = Query(default=None),
    workload: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=1000),
) -> list[JobView]:
    return _jobs(load_dashboard(), account, state, workload, limit)


@app.get("/api/runs", response_model=list[RunView])
def runs(
    account: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[RunView]:
    return _runs(load_dashboard(), account, limit)


@app.get("/api/budget", response_model=BudgetResponse)
def budget(account: str | None = Query(default=None)) -> BudgetResponse:
    dash = load_dashboard()
    if dash.is_modal:
        return build_live_budget(scope_pairs(dash.pairs, account))
    return build_budget(scope(dash.data, account))


@app.get("/api/schedules", response_model=SchedulesResponse)
def schedules(account: str | None = Query(default=None)) -> SchedulesResponse:
    dash = load_dashboard()
    if dash.is_modal:
        # Schedules live in hwsched, not Modal: prefer the store whenever it has any,
        # and fall back to the cap-only view when it does not.
        store = dash.store(account)
        if any(a.schedules for a in store):
            return build_schedules(store)
        return build_live_schedules(scope_pairs(dash.pairs, account))
    return build_schedules(scope(dash.data, account))


@app.get("/api/spend", response_model=SpendResponse)
def spend(account: str | None = Query(default=None)) -> SpendResponse:
    dash = load_dashboard()
    if dash.is_modal:
        return build_live_spend(scope_pairs(dash.pairs, account))
    return build_spend(scope(dash.data, account))


@app.get("/api/job/{account}/{app_id}", response_model=JobDetail)
def job_detail(account: str, app_id: str) -> JobDetail:
    """Deep detail for a single Modal app/job (the detail page)."""
    dash = load_dashboard()
    if dash.is_modal:
        detail = build_live_job_detail(scope_pairs(dash.pairs, account), account, app_id)
        if detail is not None:
            return detail
    return JobDetail(
        found=False,
        id=app_id,
        account_id=account,
        account_name=account,
        workspace=None,
        name=app_id,
        environment="",
        state="unknown",
        raw_state="",
        is_running=False,
        device="cpu",
        gpu_type=None,
        n_running_tasks=0,
        created_at=None,
        stopped_at=None,
        duration_s=None,
        total_cost_usd=0.0,
        cost_by_resource=[],
        cost_by_day=[],
        modal_url=None,
    )
