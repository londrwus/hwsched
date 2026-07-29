"""Pydantic response models for the dashboard API.

These are the *stable* JSON shapes the frontend mirrors as TypeScript types. They are
deliberately flat (no nested hwsched objects) so the UI never has to know the internal
``hwsched`` schema. Every field name here is a public contract.
"""

from __future__ import annotations

from pydantic import BaseModel


class AccountRef(BaseModel):
    """Minimal account identity used in ``/api/health``."""

    id: str
    name: str
    plan: str


class HealthResponse(BaseModel):
    mode: str  # "sample" | "live"
    source: str = "sample"  # "modal" | "hwsched" | "sample"
    accounts: list[AccountRef]
    generated_at: str  # UTC ISO-8601


class AccountSummary(BaseModel):
    """One row of ``/api/accounts`` -- identity + budget + live counts."""

    id: str
    name: str
    plan: str
    color: str | None = None
    monthly_budget_usd: float
    spent_usd: float
    committed_usd: float
    remaining_usd: float
    used_fraction: float
    active_jobs: int
    queued_jobs: int
    # Live Modal enrichment (present only in "live" mode; safe defaults otherwise).
    workspace: str | None = None
    running_tasks: int = 0
    ok: bool = True  # False when this account's live fetch failed


class SpendByAccount(BaseModel):
    account_id: str
    account_name: str
    spent_usd: float
    budget_usd: float


class SpendPoint(BaseModel):
    """One point of the daily spend time series (month-to-date)."""

    date: str  # YYYY-MM-DD (UTC)
    usd: float


class ResourceSpend(BaseModel):
    """Spend attributed to one resource kind (CPU, Memory, a GPU type, ...)."""

    resource: str
    usd: float


class AppSpend(BaseModel):
    """One app's total spend this month (a real Modal app / unit of work)."""

    app_id: str
    name: str
    environment: str
    device: str  # "gpu" if any GPU resource billed, else "cpu"
    usd: float


class SpendResponse(BaseModel):
    """Detailed real spend breakdown for ``/api/spend`` (month-to-date)."""

    window: str  # YYYY-MM
    total_usd: float
    series: list[SpendPoint]
    by_resource: list[ResourceSpend]
    by_app: list[AppSpend]


class JobDetail(BaseModel):
    """Deep detail for one Modal app/job (the detail page). Built from live app
    state (``AppList``) + the month-to-date billing report for that app."""

    found: bool
    id: str  # Modal app id (ap-...)
    account_id: str
    account_name: str
    workspace: str | None = None
    name: str
    environment: str
    state: str  # normalized job state: running | submitted | succeeded | stopped ...
    raw_state: str  # APP_STATE_* (empty for report-only history)
    is_running: bool
    device: str  # cpu | gpu
    gpu_type: str | None
    n_running_tasks: int
    created_at: str | None
    stopped_at: str | None
    duration_s: float | None
    total_cost_usd: float
    cost_by_resource: list[ResourceSpend]
    cost_by_day: list[SpendPoint]
    modal_url: str | None  # deep-link into Modal's own dashboard (logs/metrics)


class SummaryResponse(BaseModel):
    """Aggregate KPIs for ``/api/summary`` (optionally scoped to one account)."""

    monthly_budget_usd: float
    spent_usd: float
    committed_usd: float
    remaining_usd: float
    used_fraction: float
    reserve_usd: float
    active_jobs: int
    queued_jobs: int
    succeeded_jobs: int
    failed_jobs: int
    gpu_used: int
    gpu_cap: int
    containers_used: int
    containers_cap: int
    runs_this_month: int
    success_rate: float
    spend_by_account: list[SpendByAccount]
    alerts: list[str]
    # Live enrichment. ``data_source`` tells the UI which backend produced these
    # numbers so it can label them honestly; the spend series/breakdown are real
    # month-to-date figures pulled from Modal's billing report in live mode.
    data_source: str = "sample"  # "modal" | "hwsched" | "sample"
    spend_series: list[SpendPoint] = []
    spend_by_resource: list[ResourceSpend] = []


class JobView(BaseModel):
    """A queue entry flattened with its embedded JobSpec + ResourcePlan."""

    id: str
    account_id: str
    account_name: str
    name: str
    workload: str
    framework: str | None
    entrypoint: str
    module: str
    function: str
    state: str
    device: str
    gpu_type: str | None
    gpu_count: int
    cpu_cores: float
    memory_gib: float
    n_workers: int
    n_tasks: int
    waves: int
    priority: int
    est_cost_usd: float | None
    actual_cost_usd: float | None
    data_size_gb: float
    data_source: str | None
    deadline_s: int | None
    preemptible: bool
    enqueued_at: str
    updated_at: str
    duration_s: float | None
    message: str | None
    rationale: list[str]
    # Live Modal fields (present for real apps; empty/None for hwsched/sample jobs).
    environment: str | None = None
    app_id: str | None = None


class RunView(BaseModel):
    """A completed run (RunRecord) flattened for the runs table."""

    id: str
    account_id: str
    account_name: str
    name: str
    workload: str  # parsed from the run signature, "" if not derivable
    device: str
    gpu_type: str | None
    outcome: str
    actual_cost_usd: float | None
    duration_s: float | None
    n_tasks: int
    n_failed_tasks: int
    peak_mem_mib: float | None
    gpu_util: float | None
    cpu_util: float | None
    finished_at: str | None
    created_at: str
    error_class: str
    error_message: str | None
    # Modal reconciles real cost from billing hours after a run, so ``actual_cost_usd``
    # is None for recent work. The planner's own pre-flight estimate is carried here so
    # the UI can show "~$x (est)" instead of a blank -- the two are never conflated.
    est_cost_usd: float | None = None
    # Provenance + Modal linkage (present when known; None for sample data).
    source: str = "hwsched"  # "hwsched" | "modal"
    environment: str | None = None
    app_id: str | None = None


class BudgetLedger(BaseModel):
    """One account's ledger snapshot for ``/api/budget``."""

    account_id: str
    account_name: str
    window: str
    monthly_budget_usd: float
    reserve_usd: float
    spent_this_month: float
    committed: float
    remaining: float
    used_fraction: float


class BudgetTotals(BaseModel):
    monthly_budget_usd: float
    reserve_usd: float
    spent_this_month: float
    committed: float
    remaining: float
    used_fraction: float


class BudgetResponse(BaseModel):
    ledgers: list[BudgetLedger]
    totals: BudgetTotals


class ScheduleView(BaseModel):
    id: str
    account_id: str
    account_name: str
    name: str
    expr: str
    timezone: str
    next_run: str | None
    last_run: str | None
    catchup: str
    enabled: bool
    is_pipeline: bool
    workload: str  # "" for pipelines


class NativeCronUsage(BaseModel):
    used: int
    cap: int


class SchedulesResponse(BaseModel):
    schedules: list[ScheduleView]
    native_crons: NativeCronUsage
