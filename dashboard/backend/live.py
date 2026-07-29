"""Build dashboard responses from *live* Modal snapshots.

Mirrors the shape of ``data.py``'s builders, but the source of truth is real
Modal data (``modal_live.ModalSnapshot``) rather than a local hwsched store:

* budget spend  -> Modal metered cost (month-to-date)
* jobs          -> Modal apps that are running/deployed right now
* runs / spend  -> Modal billing report (per app / day / resource)

Everything is honest about provenance: ``SummaryResponse.data_source == "modal"``
and the spend series/breakdown are the real billing figures.
"""

from __future__ import annotations

from datetime import UTC, datetime

from dashboard.backend.accounts import Account
from dashboard.backend.modal_live import ModalApp, ModalSnapshot, get_snapshots
from dashboard.backend.models import (
    AccountSummary,
    AppSpend,
    BudgetLedger,
    BudgetResponse,
    BudgetTotals,
    JobDetail,
    JobView,
    NativeCronUsage,
    ResourceSpend,
    RunView,
    SchedulesResponse,
    SpendByAccount,
    SpendPoint,
    SpendResponse,
    SummaryResponse,
)

MODAL_DASHBOARD_BASE = "https://modal.com/apps"

# Modal free-tier per-workspace caps (Starter). GPU concurrency is not observable
# from AppList, so gpu_used stays 0 in live mode; containers_used ~= running tasks.
_GPU_CAP = 10
_CONTAINER_CAP = 100
_CRON_CAP = 5
_DEFAULT_BUDGET = 30.0

Pair = tuple[Account, ModalSnapshot]


# --------------------------------------------------------------------------- #
# fetch
# --------------------------------------------------------------------------- #
def load_live_pairs(accounts: list[Account]) -> list[Pair]:
    """Fetch snapshots for accounts that carry Modal creds; pair them up."""
    modal_accounts = [a for a in accounts if a.has_modal_creds]
    snaps = get_snapshots(modal_accounts)
    return [(a, snaps[a.id]) for a in modal_accounts if a.id in snaps]


def any_ok(pairs: list[Pair]) -> bool:
    return any(s.ok for _, s in pairs)


def scope_pairs(pairs: list[Pair], account_id: str | None) -> list[Pair]:
    if account_id is None:
        return pairs
    return [(a, s) for (a, s) in pairs if a.id == account_id]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
_GPU_KEYS = {"a10g", "a100", "a100-80gb", "t4", "l4", "l40s", "h100", "h200", "b200"}


def _is_gpu_resource(key: str) -> bool:
    k = key.strip().lower()
    if k in {"cpu", "memory", "mem", "ram", "disk", "storage", "network"}:
        return False
    # Anything that isn't plain compute/memory and matches a known GPU token.
    return any(g in k for g in _GPU_KEYS) or "gpu" in k


def _budget_for(account: Account) -> float:
    return account.monthly_budget_usd if account.monthly_budget_usd is not None else _DEFAULT_BUDGET


def _window() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _app_costs(snap: ModalSnapshot) -> dict[str, dict]:
    """Aggregate the billing report per object_id -> {cost, by_resource, name, env, last}."""
    agg: dict[str, dict] = {}
    for row in snap.report:
        cur = agg.setdefault(
            row.object_id,
            {"cost": 0.0, "by_resource": {}, "name": row.description, "env": row.environment, "last": None},
        )
        cur["cost"] += row.cost
        if row.description and not cur["name"]:
            cur["name"] = row.description
        for k, v in row.by_resource.items():
            cur["by_resource"][k] = cur["by_resource"].get(k, 0.0) + v
        if row.interval_start is not None and (
            cur["last"] is None or row.interval_start > cur["last"]
        ):
            cur["last"] = row.interval_start
    return agg


def _device_for_costs(by_resource: dict[str, float]) -> tuple[str, str | None]:
    """Return (device, gpu_type) for a resource cost map."""
    gpu_keys = [k for k, v in by_resource.items() if _is_gpu_resource(k)]
    if gpu_keys:
        # Pick the GPU key with the most spend (fallback: first).
        gpu_keys.sort(key=lambda k: by_resource[k], reverse=True)
        return "gpu", gpu_keys[0]
    return "cpu", None


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #
def build_live_accounts(pairs: list[Pair]) -> list[AccountSummary]:
    out: list[AccountSummary] = []
    for acct, snap in pairs:
        budget = _budget_for(acct)
        spent = round(snap.spent_usd, 4)
        remaining = round(budget - spent, 4)
        out.append(
            AccountSummary(
                id=acct.id,
                name=acct.name,
                plan=acct.plan,
                color=acct.color,
                monthly_budget_usd=budget,
                spent_usd=spent,
                committed_usd=0.0,
                remaining_usd=remaining,
                used_fraction=round(spent / budget, 4) if budget > 0 else 0.0,
                active_jobs=snap.active_apps,
                queued_jobs=snap.deployed_apps,
                workspace=snap.workspace,
                running_tasks=snap.running_tasks,
                ok=snap.ok,
            )
        )
    return out


# --------------------------------------------------------------------------- #
# jobs (currently running / deployed apps)
# --------------------------------------------------------------------------- #
_APP_STATE_TO_JOB = {
    "running": "running",
    "deployed": "submitted",
    "stopping": "running",
    "stopped": "succeeded",
    "unknown": "queued",
}


def _app_to_jobview(app: ModalApp, acct: Account, costs: dict[str, dict]) -> JobView:
    info = costs.get(app.app_id, {})
    by_resource = info.get("by_resource", {})
    device, gpu_type = _device_for_costs(by_resource)
    created = (
        datetime.fromtimestamp(app.created_at, UTC).isoformat()
        if app.created_at
        else datetime.now(UTC).isoformat()
    )
    updated = (
        datetime.fromtimestamp(app.stopped_at, UTC).isoformat()
        if app.stopped_at
        else created
    )
    state = _APP_STATE_TO_JOB.get(app.state, "running")
    return JobView(
        id=app.app_id,
        account_id=acct.id,
        account_name=acct.name,
        name=app.name,
        workload="modal-app",
        framework=None,
        entrypoint=app.name,
        module="",
        function="",
        state=state,
        device=device,
        gpu_type=gpu_type,
        gpu_count=1 if device == "gpu" else 0,
        cpu_cores=0.0,
        memory_gib=0.0,
        n_workers=max(1, app.n_running_tasks),
        n_tasks=app.n_running_tasks,
        waves=1,
        priority=0,
        est_cost_usd=None,
        actual_cost_usd=round(info["cost"], 6) if "cost" in info else None,
        data_size_gb=0.0,
        data_source=None,
        deadline_s=None,
        preemptible=False,
        enqueued_at=created,
        updated_at=updated,
        duration_s=None,
        message=f"{app.n_running_tasks} task(s) · {app.raw_state.replace('APP_STATE_', '').lower()}",
        rationale=[],
        environment=info.get("env") or "main",
        app_id=app.app_id,
    )


# App states that represent live, current work (vs. terminal history, which lives
# in the runs / spend views built from the billing report).
_LIVE_APP_STATES = {"running", "deployed", "stopping"}


def build_live_jobs(
    pairs: list[Pair], state: str | None, workload: str | None, limit: int
) -> list[JobView]:
    views: list[JobView] = []
    for acct, snap in pairs:
        costs = _app_costs(snap)
        for app in snap.apps:
            # "Current jobs" = only apps that are still live; stopped apps are
            # represented as runs / spend, not as current work.
            if app.state not in _LIVE_APP_STATES:
                continue
            jv = _app_to_jobview(app, acct, costs)
            if state is not None and jv.state != state:
                continue
            if workload is not None and jv.workload != workload:
                continue
            views.append(jv)
    views.sort(key=lambda v: v.enqueued_at, reverse=True)
    # Running first.
    views.sort(key=lambda v: 0 if v.state == "running" else 1)
    return views[:limit]


# --------------------------------------------------------------------------- #
# runs (history: finished apps + everything billed this month)
# --------------------------------------------------------------------------- #
# Apps that have finished. AppList does not say whether the work succeeded, only
# that the app is no longer up, so these are reported as "finished" rather than
# claiming an outcome we cannot observe.
_FINISHED_APP_STATES = {"stopped"}


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).isoformat() if epoch else None


def build_live_runs(pairs: list[Pair], limit: int) -> list[RunView]:
    """History for the live-Modal path.

    Built from two sources so a finished job shows up immediately: the apps Modal
    still lists (which turn terminal the moment the job stops) and the billing report
    (which lags, and is the only record of apps aged out of AppList). Cost is attached
    from the report when it has caught up with the app, and is None until then.
    """
    views: list[RunView] = []
    for acct, snap in pairs:
        costs = _app_costs(snap)
        # Apps still up are current work, not history: they are already billing this
        # month, so skip their report rows here or a running job shows in both tabs.
        seen: set[str] = {a.app_id for a in snap.apps if a.state in _LIVE_APP_STATES}

        for app in snap.apps:
            if app.state not in _FINISHED_APP_STATES:
                continue
            seen.add(app.app_id)
            info = costs.get(app.app_id, {})
            device, gpu_type = _device_for_costs(info.get("by_resource", {}))
            created = _iso(app.created_at)
            finished = _iso(app.stopped_at)
            duration = (
                max(0.0, app.stopped_at - app.created_at)
                if app.created_at and app.stopped_at
                else None
            )
            views.append(
                RunView(
                    id=app.app_id,
                    account_id=acct.id,
                    account_name=acct.name,
                    name=app.name,
                    workload="modal-app",
                    device=device,
                    gpu_type=gpu_type,
                    outcome="finished",
                    actual_cost_usd=round(info["cost"], 6) if "cost" in info else None,
                    duration_s=duration,
                    n_tasks=0,
                    n_failed_tasks=0,
                    peak_mem_mib=None,
                    gpu_util=None,
                    cpu_util=None,
                    finished_at=finished,
                    created_at=created or finished or datetime.now(UTC).isoformat(),
                    error_class="none",
                    error_message=None,
                    environment=info.get("env") or None,
                    app_id=app.app_id,
                    source="modal",
                )
            )

        for object_id, info in costs.items():
            if object_id in seen:
                continue  # already reported above, with richer app state
            device, gpu_type = _device_for_costs(info["by_resource"])
            last = info.get("last")
            finished = last.isoformat() if last else None
            views.append(
                RunView(
                    id=object_id,
                    account_id=acct.id,
                    account_name=acct.name,
                    name=info.get("name") or object_id,
                    workload="modal-app",
                    device=device,
                    gpu_type=gpu_type,
                    outcome="finished",
                    actual_cost_usd=round(info["cost"], 6),
                    duration_s=None,
                    n_tasks=0,
                    n_failed_tasks=0,
                    peak_mem_mib=None,
                    gpu_util=None,
                    cpu_util=None,
                    finished_at=finished,
                    created_at=finished or datetime.now(UTC).isoformat(),
                    error_class="none",
                    error_message=None,
                    environment=info.get("env") or None,
                    app_id=object_id,
                    source="modal",
                )
            )
    views.sort(key=lambda v: (v.finished_at or v.created_at or ""), reverse=True)
    return views[:limit]


# --------------------------------------------------------------------------- #
# job detail (one app: live state + full billing breakdown + Modal deep-link)
# --------------------------------------------------------------------------- #
def build_live_job_detail(pairs: list[Pair], account_id: str, app_id: str) -> JobDetail | None:
    """Rich detail for one app. Returns None if the account isn't in scope."""
    for acct, snap in pairs:
        if acct.id != account_id:
            continue

        app = next((a for a in snap.apps if a.app_id == app_id), None)
        rows = [r for r in snap.report if r.object_id == app_id]

        if app is None and not rows:
            return JobDetail(
                found=False,
                id=app_id,
                account_id=acct.id,
                account_name=acct.name,
                workspace=snap.workspace,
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

        by_resource: dict[str, float] = {}
        by_day: dict[str, float] = {}
        total = 0.0
        name = ""
        environment = ""
        first_dt: datetime | None = None
        last_dt: datetime | None = None
        for r in rows:
            total += r.cost
            for k, v in r.by_resource.items():
                by_resource[k] = by_resource.get(k, 0.0) + v
            if r.interval_start is not None:
                day = r.interval_start.strftime("%Y-%m-%d")
                by_day[day] = by_day.get(day, 0.0) + r.cost
                if first_dt is None or r.interval_start < first_dt:
                    first_dt = r.interval_start
                if last_dt is None or r.interval_start > last_dt:
                    last_dt = r.interval_start
            if r.description and not name:
                name = r.description
            if r.environment and not environment:
                environment = r.environment

        device, gpu_type = _device_for_costs(by_resource)

        if app is not None:
            name = app.name or name or app_id
            state = _APP_STATE_TO_JOB.get(app.state, "running")
            raw_state = app.raw_state
            is_running = app.state == "running"
            n_tasks = app.n_running_tasks
            created = (
                datetime.fromtimestamp(app.created_at, UTC).isoformat()
                if app.created_at
                else (first_dt.isoformat() if first_dt else None)
            )
            stopped = (
                datetime.fromtimestamp(app.stopped_at, UTC).isoformat() if app.stopped_at else None
            )
            if app.created_at:
                end = app.stopped_at or datetime.now(UTC).timestamp()
                duration = max(0.0, end - app.created_at)
            else:
                duration = None
        else:
            name = name or app_id
            state = "succeeded"
            raw_state = ""
            is_running = False
            n_tasks = 0
            created = first_dt.isoformat() if first_dt else None
            stopped = last_dt.isoformat() if last_dt else None
            duration = None

        environment = environment or "main"
        workspace = snap.workspace
        modal_url = (
            f"{MODAL_DASHBOARD_BASE}/{workspace}/{environment}/{app_id}" if workspace else None
        )

        return JobDetail(
            found=True,
            id=app_id,
            account_id=acct.id,
            account_name=acct.name,
            workspace=workspace,
            name=name,
            environment=environment,
            state=state,
            raw_state=raw_state,
            is_running=is_running,
            device=device,
            gpu_type=gpu_type,
            n_running_tasks=n_tasks,
            created_at=created,
            stopped_at=stopped,
            duration_s=duration,
            total_cost_usd=round(total, 6),
            cost_by_resource=sorted(
                (ResourceSpend(resource=k, usd=round(v, 6)) for k, v in by_resource.items()),
                key=lambda r: r.usd,
                reverse=True,
            ),
            cost_by_day=[SpendPoint(date=d, usd=round(v, 6)) for d, v in sorted(by_day.items())],
            modal_url=modal_url,
        )

    return None


# --------------------------------------------------------------------------- #
# budget
# --------------------------------------------------------------------------- #
def build_live_budget(pairs: list[Pair]) -> BudgetResponse:
    ledgers: list[BudgetLedger] = []
    tot_budget = tot_spent = 0.0
    window = _window()
    for acct, snap in pairs:
        budget = _budget_for(acct)
        spent = round(snap.spent_usd, 4)
        remaining = round(budget - spent, 4)
        ledgers.append(
            BudgetLedger(
                account_id=acct.id,
                account_name=acct.name,
                window=window,
                monthly_budget_usd=budget,
                reserve_usd=0.0,
                spent_this_month=spent,
                committed=0.0,
                remaining=remaining,
                used_fraction=round(spent / budget, 4) if budget > 0 else 0.0,
            )
        )
        tot_budget += budget
        tot_spent += spent
    tot_remaining = round(tot_budget - tot_spent, 4)
    totals = BudgetTotals(
        monthly_budget_usd=round(tot_budget, 4),
        reserve_usd=0.0,
        spent_this_month=round(tot_spent, 4),
        committed=0.0,
        remaining=tot_remaining,
        used_fraction=round(tot_spent / tot_budget, 4) if tot_budget > 0 else 0.0,
    )
    return BudgetResponse(ledgers=ledgers, totals=totals)


# --------------------------------------------------------------------------- #
# schedules (Modal has no hwsched schedules; report caps + any native crons)
# --------------------------------------------------------------------------- #
def build_live_schedules(pairs: list[Pair]) -> SchedulesResponse:
    cap = _CRON_CAP * len(pairs)
    return SchedulesResponse(schedules=[], native_crons=NativeCronUsage(used=0, cap=cap))


# --------------------------------------------------------------------------- #
# spend detail
# --------------------------------------------------------------------------- #
def build_live_spend(pairs: list[Pair]) -> SpendResponse:
    series: dict[str, float] = {}
    by_resource: dict[str, float] = {}
    apps: list[AppSpend] = []
    total = 0.0
    for _acct, snap in pairs:
        for row in snap.report:
            total += row.cost
            if row.interval_start is not None:
                day = row.interval_start.strftime("%Y-%m-%d")
                series[day] = series.get(day, 0.0) + row.cost
            for k, v in row.by_resource.items():
                by_resource[k] = by_resource.get(k, 0.0) + v
        for object_id, info in _app_costs(snap).items():
            device, _ = _device_for_costs(info["by_resource"])
            apps.append(
                AppSpend(
                    app_id=object_id,
                    name=info.get("name") or object_id,
                    environment=info.get("env") or "",
                    device=device,
                    usd=round(info["cost"], 6),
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
        window=_window(),
        total_usd=round(total, 6),
        series=series_points,
        by_resource=resource_points,
        by_app=apps[:20],
    )


# --------------------------------------------------------------------------- #
# summary (aggregate KPIs)
# --------------------------------------------------------------------------- #
def _alerts(pairs: list[Pair]) -> list[str]:
    out: list[str] = []
    for acct, snap in pairs:
        budget = _budget_for(acct)
        if budget <= 0:
            continue
        frac = snap.spent_usd / budget
        if frac >= 0.95:
            out.append(f"[{acct.name}] BUDGET ALERT — {frac * 100:.0f}% of ${budget:.0f} used")
        elif frac >= 0.8:
            out.append(f"[{acct.name}] {frac * 100:.0f}% of ${budget:.0f} budget used")
        if not snap.ok:
            out.append(f"[{acct.name}] live data unavailable — {snap.error or 'fetch failed'}")
        elif not snap.billing_ok:
            # Spend/history are being served from the last good billing fetch. Say so
            # rather than letting a stale figure read as current against a hard budget.
            out.append(f"[{acct.name}] spend data is stale — {snap.billing_error or 'billing fetch failed'}")
    return out


def build_live_summary(pairs: list[Pair]) -> SummaryResponse:
    monthly = spent = 0.0
    active = queued = containers_used = 0
    spend_by_account: list[SpendByAccount] = []
    app_ids: set[str] = set()

    spend = build_live_spend(pairs)

    for acct, snap in pairs:
        budget = _budget_for(acct)
        monthly += budget
        spent += snap.spent_usd
        active += snap.active_apps
        queued += snap.deployed_apps
        containers_used += snap.running_tasks
        for object_id in _app_costs(snap):
            app_ids.add(f"{acct.id}:{object_id}")
        spend_by_account.append(
            SpendByAccount(
                account_id=acct.id,
                account_name=acct.name,
                spent_usd=round(snap.spent_usd, 4),
                budget_usd=budget,
            )
        )

    runs_this_month = len(app_ids)
    used_fraction = spent / monthly if monthly > 0 else 0.0
    return SummaryResponse(
        monthly_budget_usd=round(monthly, 4),
        spent_usd=round(spent, 4),
        committed_usd=0.0,
        remaining_usd=round(monthly - spent, 4),
        used_fraction=round(used_fraction, 4),
        reserve_usd=0.0,
        active_jobs=active,
        queued_jobs=queued,
        succeeded_jobs=runs_this_month,
        failed_jobs=0,
        gpu_used=0,
        gpu_cap=_GPU_CAP * len(pairs),
        containers_used=containers_used,
        containers_cap=_CONTAINER_CAP * len(pairs),
        runs_this_month=runs_this_month,
        success_rate=1.0 if runs_this_month else 0.0,
        spend_by_account=spend_by_account,
        alerts=_alerts(pairs),
        data_source="modal",
        spend_series=spend.series,
        spend_by_resource=spend.by_resource,
    )
