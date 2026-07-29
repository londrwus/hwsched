"""Data access + aggregation.

``AccountData`` is the per-account bundle the endpoints read from -- it holds the
account, its ledger snapshot, queue entries, run records, schedules and native-cron
usage, plus the provider concurrency caps. Both the live loader (open the real store)
and the sample-data builder produce the same ``AccountData`` shape, so the flatten /
aggregate helpers below work identically for live and sample modes.

All store access is defensive: a broken or missing store for one account degrades to
an empty (but present) ``AccountData`` rather than 500-ing the whole endpoint.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from dashboard.backend.accounts import Account
from dashboard.backend.models import (
    AccountSummary,
    AppSpend,
    BudgetLedger,
    BudgetResponse,
    BudgetTotals,
    JobView,
    NativeCronUsage,
    ResourceSpend,
    RunView,
    SchedulesResponse,
    ScheduleView,
    SpendByAccount,
    SpendPoint,
    SpendResponse,
    SummaryResponse,
)
from hwsched.budget import standing_alerts
from hwsched.config import load_config
from hwsched.spec.enums import Outcome
from hwsched.spec.queue import ACTIVE_STATES, PENDING_STATES, TERMINAL_STATES
from hwsched.spec.schedule import Schedule
from hwsched.spec.telemetry import RunRecord
from hwsched.store import LedgerState, current_billing_window, open_store

# Provider concurrency caps. Sourced from hwsched's Modal capabilities (SDK-free) with a
# hard fallback so reading caps never depends on the optional Modal SDK being installed.
# Modal Starter free tier = 10 concurrent GPUs / 100 containers / 5 deployed crons.
_DEFAULT_GPU_CAP = 10
_DEFAULT_CONTAINER_CAP = 100
_DEFAULT_CRON_CAP = 5


def _provider_caps() -> tuple[int, int, int]:
    """(gpu_cap, container_cap, cron_cap) for one workspace, without importing a SDK."""
    try:
        from hwsched.constants import modal_capabilities

        caps = modal_capabilities()
        return (
            caps.max_gpu_concurrency,
            caps.max_container_concurrency,
            caps.cron_limit,
        )
    except Exception:  # noqa: BLE001 -- caps are advisory; never fail the request
        # TODO: per-provider caps once non-Modal providers exist.
        return (_DEFAULT_GPU_CAP, _DEFAULT_CONTAINER_CAP, _DEFAULT_CRON_CAP)


@dataclass
class AccountData:
    """Everything one account contributes to the dashboard."""

    account: Account
    ledger: LedgerState
    queue: list = field(default_factory=list)  # list[QueueEntry]
    runs: list[RunRecord] = field(default_factory=list)
    schedules: list[Schedule] = field(default_factory=list)
    native_crons_used: int = 0
    gpu_cap: int = _DEFAULT_GPU_CAP
    container_cap: int = _DEFAULT_CONTAINER_CAP
    cron_cap: int = _DEFAULT_CRON_CAP
    ok: bool = True  # False if the store could not be read
    error: str | None = None

    @property
    def has_data(self) -> bool:
        return bool(self.queue) or bool(self.runs)


# --------------------------------------------------------------------------- #
# live loading
# --------------------------------------------------------------------------- #
def load_live_account(account: Account, read_store: bool = True) -> AccountData:
    """Open the account's real hwsched store and read its dashboard data.

    ``read_store=False`` returns the account with an empty (but valid) ledger without
    touching any store -- used for accounts that do not own the repo-default store, so
    one local store's runs are not attributed to every account (see
    ``accounts.store_owner_ids``).

    Never raises: on any failure returns an ``AccountData`` with ``ok=False`` and an
    empty (but valid) ledger so the account still appears, just without data.
    """
    gpu_cap, container_cap, cron_cap = _provider_caps()
    budget = account.monthly_budget_usd
    try:
        cfg = load_config(account.config_path)
        if not read_store:
            return AccountData(
                account=account,
                ledger=LedgerState(
                    window=current_billing_window(),
                    monthly_budget_usd=budget if budget is not None else cfg.budget.monthly_usd,
                    reserve_usd=cfg.budget.reserve_usd,
                ),
                gpu_cap=gpu_cap,
                container_cap=container_cap,
                cron_cap=cron_cap,
                ok=True,
            )
        if account.store_path:
            cfg.store.path = account.store_path
        if budget is not None:
            cfg.budget.monthly_usd = budget
        # Read-only: never *create* a store just to look at it. If the sqlite file does
        # not exist yet (or is in-memory), treat the account as empty so mode selection
        # can fall back to sample without leaving a stray db behind (mirrors hwsched's
        # own ``_resolve_store(create=False)`` guard).
        store_path = cfg.store.path
        if cfg.store.backend in {"sqlite", "jsonl"} and (
            store_path == ":memory:" or not Path(store_path).exists()
        ):
            return AccountData(
                account=account,
                ledger=LedgerState(
                    window=current_billing_window(),
                    monthly_budget_usd=budget if budget is not None else cfg.budget.monthly_usd,
                    reserve_usd=cfg.budget.reserve_usd,
                ),
                gpu_cap=gpu_cap,
                container_cap=container_cap,
                cron_cap=cron_cap,
                ok=True,
            )
        store = open_store(cfg)
        ledger = store.ledger_state()
        if budget is not None:
            ledger.monthly_budget_usd = budget
        queue = list(store.list_queue(limit=500))
        runs = list(store.list_runs(limit=100))
        schedules = list(store.list_schedules())
        try:
            native_used = len(store.list_native_crons())
        except Exception:  # noqa: BLE001
            native_used = 0
        return AccountData(
            account=account,
            ledger=ledger,
            queue=queue,
            runs=runs,
            schedules=schedules,
            native_crons_used=native_used,
            gpu_cap=gpu_cap,
            container_cap=container_cap,
            cron_cap=cron_cap,
            ok=True,
        )
    except Exception as exc:  # noqa: BLE001 -- one bad store must not 500 the endpoint
        ledger = LedgerState(
            window=current_billing_window(),
            monthly_budget_usd=budget if budget is not None else 30.0,
        )
        return AccountData(
            account=account,
            ledger=ledger,
            gpu_cap=gpu_cap,
            container_cap=container_cap,
            cron_cap=cron_cap,
            ok=False,
            error=str(exc),
        )


# --------------------------------------------------------------------------- #
# flattening helpers (shared by live + sample)
# --------------------------------------------------------------------------- #
def _actual_cost_for_entry(entry, runs_by_id: dict[str, RunRecord]) -> float | None:
    if entry.run_id and entry.run_id in runs_by_id:
        return runs_by_id[entry.run_id].actual_cost_usd
    return None


def _duration_for_entry(entry, runs_by_id: dict[str, RunRecord]) -> float | None:
    if entry.run_id and entry.run_id in runs_by_id:
        return runs_by_id[entry.run_id].duration_s
    return None


def entry_to_jobview(entry, data: AccountData, runs_by_id: dict[str, RunRecord]) -> JobView:
    """Flatten one QueueEntry (+ embedded JobSpec + ResourcePlan) into a JobView."""
    spec = entry.spec
    plan = entry.plan
    if plan is not None:
        device = plan.device.value
        gpu_type = plan.gpu_type_primary
        gpu_count = plan.gpu_count
        cpu_cores = plan.cpu_cores
        memory_gib = round(plan.memory_gib, 3)
        n_workers = plan.n_workers
        n_tasks = plan.n_tasks
        waves = plan.waves
        preemptible = plan.preemptible
        rationale = list(plan.rationale)
        est_cost = entry.est_cost_high if entry.est_cost_high is not None else plan.est_cost_usd
    else:
        device = spec.resources.device.value if spec.resources.device else "cpu"
        gpu_type = None
        gpu_count = 0
        cpu_cores = 1.0
        memory_gib = 0.0
        n_workers = 1
        n_tasks = spec.resolved_n_tasks
        waves = 1
        preemptible = bool(spec.preemptible)
        rationale = []
        est_cost = entry.est_cost_high

    return JobView(
        id=entry.id,
        account_id=data.account.id,
        account_name=data.account.name,
        name=spec.name,
        workload=spec.workload.value,
        framework=spec.framework,
        entrypoint=spec.entrypoint,
        module=spec.module,
        function=spec.function,
        state=entry.state.value,
        device=device,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        cpu_cores=cpu_cores,
        memory_gib=memory_gib,
        n_workers=n_workers,
        n_tasks=n_tasks,
        waves=waves,
        priority=entry.priority,
        est_cost_usd=est_cost,
        actual_cost_usd=_actual_cost_for_entry(entry, runs_by_id),
        data_size_gb=spec.data.size_gb,
        data_source=spec.data.source,
        deadline_s=entry.deadline_s,
        preemptible=preemptible,
        enqueued_at=entry.enqueued_at,
        updated_at=entry.updated_at,
        duration_s=_duration_for_entry(entry, runs_by_id),
        message=entry.message or entry.last_error,
        rationale=rationale,
    )


def _workload_from_signature(signature: str) -> str:
    """Signature is ``name|workload|framework|size``; return the workload token."""
    parts = signature.split("|")
    return parts[1] if len(parts) >= 2 and parts[1] else ""


def run_to_runview(record: RunRecord, data: AccountData) -> RunView:
    plan = record.plan
    device = plan.device.value if plan else ""
    gpu_type = plan.gpu_type_primary if plan else None
    return RunView(
        id=record.id,
        account_id=data.account.id,
        account_name=data.account.name,
        name=record.name,
        workload=_workload_from_signature(record.signature),
        device=device,
        gpu_type=gpu_type,
        outcome=record.outcome.value,
        actual_cost_usd=record.actual_cost_usd,
        duration_s=record.duration_s,
        n_tasks=record.n_tasks,
        n_failed_tasks=record.n_failed_tasks,
        peak_mem_mib=record.peak_mem_mib,
        gpu_util=record.gpu_util,
        cpu_util=record.cpu_util,
        finished_at=record.finished_at,
        created_at=record.created_at,
        error_class=record.error_class.value,
        error_message=record.error_message,
        est_cost_usd=plan.est_cost_usd if plan else None,
        source="hwsched",
    )


def schedule_to_view(sched: Schedule, data: AccountData) -> ScheduleView:
    workload = "" if sched.is_pipeline else sched.spec.workload.value
    return ScheduleView(
        id=sched.id,
        account_id=data.account.id,
        account_name=data.account.name,
        name=sched.spec.name,
        expr=sched.expr,
        timezone=sched.timezone,
        next_run=sched.next_run,
        last_run=sched.last_run,
        catchup=sched.catchup.value,
        enabled=sched.enabled,
        is_pipeline=sched.is_pipeline,
        workload=workload,
    )


# --------------------------------------------------------------------------- #
# scope filtering
# --------------------------------------------------------------------------- #
def scope(accounts: list[AccountData], account_id: str | None) -> list[AccountData]:
    """Filter loaded accounts to a single id, or return all when id is None."""
    if account_id is None:
        return accounts
    return [a for a in accounts if a.account.id == account_id]


# --------------------------------------------------------------------------- #
# endpoint builders
# --------------------------------------------------------------------------- #
def build_accounts(accounts: list[AccountData]) -> list[AccountSummary]:
    out: list[AccountSummary] = []
    for a in accounts:
        active = sum(1 for e in a.queue if e.state in ACTIVE_STATES)
        queued = sum(1 for e in a.queue if e.state in PENDING_STATES)
        out.append(
            AccountSummary(
                id=a.account.id,
                name=a.account.name,
                plan=a.account.plan,
                color=a.account.color,
                monthly_budget_usd=a.ledger.monthly_budget_usd,
                spent_usd=round(a.ledger.spent_this_month, 4),
                committed_usd=round(a.ledger.committed, 4),
                remaining_usd=round(a.ledger.remaining, 4),
                used_fraction=round(a.ledger.used_fraction, 4),
                active_jobs=active,
                queued_jobs=queued,
            )
        )
    return out


def build_jobs(
    accounts: list[AccountData], state: str | None, workload: str | None, limit: int
) -> list[JobView]:
    views: list[JobView] = []
    for a in accounts:
        runs_by_id = {r.id: r for r in a.runs}
        for entry in a.queue:
            if state is not None and entry.state.value != state:
                continue
            if workload is not None and entry.spec.workload.value != workload:
                continue
            views.append(entry_to_jobview(entry, a, runs_by_id))
    # Most-recent first; keep all non-terminal jobs ahead of terminal ones before limiting.
    views.sort(key=lambda v: v.updated_at, reverse=True)
    views.sort(key=lambda v: v.state in {s.value for s in TERMINAL_STATES})
    return views[:limit]


def build_runs(accounts: list[AccountData], limit: int) -> list[RunView]:
    views: list[RunView] = []
    for a in accounts:
        for record in a.runs:
            views.append(run_to_runview(record, a))
    views.sort(key=lambda v: (v.finished_at or v.created_at), reverse=True)
    return views[:limit]


def build_schedules(accounts: list[AccountData]) -> SchedulesResponse:
    views: list[ScheduleView] = []
    used = 0
    cap = 0
    for a in accounts:
        for sched in a.schedules:
            views.append(schedule_to_view(sched, a))
        used += a.native_crons_used
        cap += a.cron_cap
    views.sort(key=lambda v: v.name)
    return SchedulesResponse(schedules=views, native_crons=NativeCronUsage(used=used, cap=cap))


def build_budget(accounts: list[AccountData]) -> BudgetResponse:
    ledgers: list[BudgetLedger] = []
    tot_budget = tot_reserve = tot_spent = tot_committed = 0.0
    for a in accounts:
        led = a.ledger
        ledgers.append(
            BudgetLedger(
                account_id=a.account.id,
                account_name=a.account.name,
                window=led.window,
                monthly_budget_usd=led.monthly_budget_usd,
                reserve_usd=led.reserve_usd,
                spent_this_month=round(led.spent_this_month, 4),
                committed=round(led.committed, 4),
                remaining=round(led.remaining, 4),
                used_fraction=round(led.used_fraction, 4),
            )
        )
        tot_budget += led.monthly_budget_usd
        tot_reserve += led.reserve_usd
        tot_spent += led.spent_this_month
        tot_committed += led.committed
    tot_remaining = tot_budget - tot_spent - tot_committed - tot_reserve
    tot_used_frac = (tot_spent + tot_committed) / tot_budget if tot_budget > 0 else 1.0
    totals = BudgetTotals(
        monthly_budget_usd=round(tot_budget, 4),
        reserve_usd=round(tot_reserve, 4),
        spent_this_month=round(tot_spent, 4),
        committed=round(tot_committed, 4),
        remaining=round(tot_remaining, 4),
        used_fraction=round(tot_used_frac, 4),
    )
    return BudgetResponse(ledgers=ledgers, totals=totals)


def build_spend(accounts: list[AccountData]) -> SpendResponse:
    """Derive a spend breakdown from run records (hwsched/sample path).

    Real Modal spend is built in ``live.build_live_spend``; this keeps ``/api/spend``
    populated for the store-backed and sample fallbacks using each run's actual cost.
    """
    series: dict[str, float] = {}
    by_resource: dict[str, float] = {}
    apps: list[AppSpend] = []
    total = 0.0
    for a in accounts:
        for record in a.runs:
            cost = record.actual_cost_usd
            if cost is None:
                continue
            total += cost
            day = (record.finished_at or record.created_at or "")[:10]
            if day:
                series[day] = series.get(day, 0.0) + cost
            plan = record.plan
            if plan is not None and plan.device.value == "gpu":
                res = plan.gpu_type_primary or "GPU"
                device = "gpu"
            else:
                res = "CPU"
                device = "cpu"
            by_resource[res] = by_resource.get(res, 0.0) + cost
            apps.append(
                AppSpend(
                    app_id=record.id,
                    name=record.name,
                    environment="",
                    device=device,
                    usd=round(cost, 6),
                )
            )
    series_points = [SpendPoint(date=d, usd=round(v, 6)) for d, v in sorted(series.items())]
    resource_points = sorted(
        (ResourceSpend(resource=k, usd=round(v, 6)) for k, v in by_resource.items()),
        key=lambda r: r.usd,
        reverse=True,
    )
    apps.sort(key=lambda a: a.usd, reverse=True)
    return SpendResponse(
        window=current_billing_window(),
        total_usd=round(total, 6),
        series=series_points,
        by_resource=resource_points,
        by_app=apps[:20],
    )


def build_summary(accounts: list[AccountData], data_source: str = "sample") -> SummaryResponse:
    monthly = spent = committed = remaining = reserve = 0.0
    active = queued = succeeded = failed = runs_total = 0
    gpu_used = gpu_cap = containers_used = containers_cap = 0
    spend_by_account: list[SpendByAccount] = []
    alerts: list[str] = []

    for a in accounts:
        led = a.ledger
        monthly += led.monthly_budget_usd
        spent += led.spent_this_month
        committed += led.committed
        remaining += led.remaining
        reserve += led.reserve_usd
        gpu_cap += a.gpu_cap
        containers_cap += a.container_cap

        for entry in a.queue:
            if entry.state in ACTIVE_STATES:
                active += 1
                if entry.plan is not None:
                    gpu_used += entry.plan.concurrent_gpus
                    containers_used += entry.plan.concurrent_containers
            elif entry.state in PENDING_STATES:
                queued += 1

        for record in a.runs:
            runs_total += 1
            if record.outcome is Outcome.succeeded:
                succeeded += 1
            elif record.outcome in {Outcome.failed, Outcome.partial}:
                failed += 1

        spend_by_account.append(
            SpendByAccount(
                account_id=a.account.id,
                account_name=a.account.name,
                spent_usd=round(led.spent_this_month, 4),
                budget_usd=led.monthly_budget_usd,
            )
        )
        for alert in standing_alerts(led, [0.5, 0.8, 0.95], conservative_fraction=0.95):
            alerts.append(f"[{a.account.name}] {alert.message}")

    used_fraction = (spent + committed) / monthly if monthly > 0 else 1.0
    success_rate = succeeded / runs_total if runs_total > 0 else 0.0

    spend = build_spend(accounts)
    return SummaryResponse(
        monthly_budget_usd=round(monthly, 4),
        spent_usd=round(spent, 4),
        committed_usd=round(committed, 4),
        remaining_usd=round(remaining, 4),
        used_fraction=round(used_fraction, 4),
        reserve_usd=round(reserve, 4),
        active_jobs=active,
        queued_jobs=queued,
        succeeded_jobs=succeeded,
        failed_jobs=failed,
        gpu_used=gpu_used,
        gpu_cap=gpu_cap,
        containers_used=containers_used,
        containers_cap=containers_cap,
        runs_this_month=runs_total,
        success_rate=round(success_rate, 4),
        spend_by_account=spend_by_account,
        alerts=alerts,
        data_source=data_source,
        spend_series=spend.series,
        spend_by_resource=spend.by_resource,
    )
