"""Public Python API: ``plan()`` / ``run()`` + the ``@schedule`` decorator (docs/10).

Three ways in (CLI, Python object, decorator) all parse into one JobSpec and go
through the same profile -> plan -> cost -> guard -> submit path. ``plan`` and ``run``
differ only in whether they submit. ``plan()`` is side-effect-light (safe to call from
an LLM agent as a tool); ``run()`` persists telemetry and reconciles the ledger.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from hwsched.config import HwschedConfig, load_config
from hwsched.providers import get_provider
from hwsched.providers.base import Provider
from hwsched.scheduler import (
    DagPlan,
    DagResult,
    DagRunner,
    Dispatcher,
    DispatchReport,
    OnDemandRunner,
    PlanReport,
    RecurringReport,
    RecurringScheduler,
)
from hwsched.spec import (
    CatchupPolicy,
    JobSpec,
    NativeCron,
    PipelineSpec,
    QueueEntry,
    ResourcePlan,
    RunResult,
    Schedule,
)
from hwsched.spec.enums import JobState, Objective
from hwsched.store import open_store
from hwsched.store.base import RunStore

__all__ = [
    "plan",
    "plan_report",
    "run",
    "submit",
    "dispatch",
    "queue_entries",
    "cancel",
    "schedule_add",
    "schedule_list",
    "schedule_tick",
    "schedule_remove",
    "native_crons",
    "native_cron_usage",
    "plan_pipeline",
    "run_pipeline",
    "schedule",
]

SpecLike = JobSpec | dict[str, Any]


# --------------------------------------------------------------------------- #
# resolution helpers
# --------------------------------------------------------------------------- #
def _resolve_config(config: HwschedConfig | str | Path | None) -> HwschedConfig:
    if isinstance(config, HwschedConfig):
        return config
    return load_config(config)


def _resolve_provider(
    provider: Provider | str | None,
    config: HwschedConfig,
    *,
    spec_provider: str | None = None,
) -> Provider:
    # Precedence: explicit (CLI) provider > JobSpec.provider > config default (docs/10).
    if provider is None:
        return get_provider(spec_provider or config.general.provider, config)
    if isinstance(provider, str):
        return get_provider(provider, config)
    return provider  # already a Provider instance


def _resolve_store(config: HwschedConfig, *, create: bool) -> RunStore | None:
    """Store for run() (create=True) or history-only read for plan() (create=False)."""
    if config.store.backend == "modal":  # not wired in Phase 1
        return None
    path = config.store.path
    if create:
        return open_store(config)
    if path != ":memory:" and Path(path).exists():
        return open_store(config)
    return None


def _coerce_spec(spec: SpecLike) -> JobSpec:
    if isinstance(spec, JobSpec):
        return spec
    if isinstance(spec, dict):
        return JobSpec.model_validate(spec)
    raise TypeError(f"expected JobSpec or dict, got {type(spec).__name__}")


def _coerce_objective(objective: Objective | str | None) -> Objective | None:
    if objective is None or isinstance(objective, Objective):
        return objective
    return Objective(objective)


def _runner(config: HwschedConfig, provider: Provider, *, create_store: bool) -> OnDemandRunner:
    store = _resolve_store(config, create=create_store)
    return OnDemandRunner(config, provider, store=store)


def _dispatcher(config: HwschedConfig, provider: Provider) -> Dispatcher:
    store = _resolve_store(config, create=True)
    if store is None:
        raise RuntimeError(
            "the priority queue needs a persistent store; set [store] backend/path in "
            "hwsched.toml (the default sqlite backend works)"
        )
    return Dispatcher(config, provider, store)


def _recurring(
    config: HwschedConfig, provider: Provider | None = None
) -> RecurringScheduler:
    store = _resolve_store(config, create=True)
    if store is None:
        raise RuntimeError(
            "the recurring scheduler needs a persistent store; set [store] in hwsched.toml"
        )
    return RecurringScheduler(config, store, provider=provider)


def _coerce_spec_like(spec: SpecLike | PipelineSpec) -> JobSpec | PipelineSpec:
    """Coerce a job or pipeline (object or dict) -- a dict with ``jobs`` is a pipeline."""
    if isinstance(spec, (JobSpec, PipelineSpec)):
        return spec
    if isinstance(spec, dict):
        return PipelineSpec.model_validate(spec) if "jobs" in spec else JobSpec.model_validate(spec)
    raise TypeError(f"expected JobSpec/PipelineSpec or dict, got {type(spec).__name__}")


# --------------------------------------------------------------------------- #
# public entrypoints
# --------------------------------------------------------------------------- #
def plan_report(
    spec: SpecLike,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
    objective: Objective | str | None = None,
    max_spend: float | None = None,
    project_root: str | Path | None = None,
    force_llm: bool = False,
) -> PlanReport:
    """Full dry-run report (plan + cost range + budget decision + violations)."""
    cfg = _resolve_config(config)
    job = _coerce_spec(spec)
    prov = _resolve_provider(provider, cfg, spec_provider=job.provider)
    runner = _runner(cfg, prov, create_store=False)
    return runner.plan(
        job,
        objective=_coerce_objective(objective),
        max_spend=max_spend,
        project_root=project_root,
        force_llm=force_llm,
    )


def plan(
    spec: SpecLike,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
    objective: Objective | str | None = None,
    max_spend: float | None = None,
    project_root: str | Path | None = None,
    force_llm: bool = False,
) -> ResourcePlan:
    """Size + cost a spec without spending. Returns the ResourcePlan (docs/10)."""
    return plan_report(
        spec,
        config=config,
        provider=provider,
        objective=objective,
        max_spend=max_spend,
        project_root=project_root,
        force_llm=force_llm,
    ).plan


def run(
    spec: SpecLike,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
    objective: Objective | str | None = None,
    dry_run: bool = False,
    max_spend: float | None = None,
    force: bool = False,
    project_root: str | Path | None = None,
    allow_scope_cut: bool = False,
    force_llm: bool = False,
    collect_results: bool = False,
) -> RunResult:
    """Plan + budget-guard + submit. Returns a RunResult (docs/10).

    ``collect_results=True`` pulls the fan-out's per-task return values back onto
    ``RunResult.results`` once the run finishes (off by default -- see ``runner.run``).
    """
    cfg = _resolve_config(config)
    job = _coerce_spec(spec)
    prov = _resolve_provider(provider, cfg, spec_provider=job.provider)
    runner = _runner(cfg, prov, create_store=not dry_run)
    return runner.run(
        job,
        objective=_coerce_objective(objective),
        dry_run=dry_run,
        max_spend=max_spend,
        force=force,
        project_root=project_root,
        allow_scope_cut=allow_scope_cut,
        force_llm=force_llm,
        collect_results=collect_results,
    )


# --------------------------------------------------------------------------- #
# priority queue (Phase 2)
# --------------------------------------------------------------------------- #
def submit(
    spec: SpecLike,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
) -> QueueEntry:
    """Enqueue a spec on the persisted priority queue (does not run it). Returns the
    stored ``QueueEntry``. Drive execution with :func:`dispatch`."""
    cfg = _resolve_config(config)
    job = _coerce_spec(spec)
    prov = _resolve_provider(provider, cfg, spec_provider=job.provider)
    return _dispatcher(cfg, prov).enqueue(job)


def dispatch(
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
    once: bool = False,
    max_passes: int | None = None,
) -> DispatchReport:
    """Run the dispatcher: admit queued jobs under caps + budget. ``once`` does a single
    pass; otherwise ticks until no further progress."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    disp = _dispatcher(cfg, prov)
    return disp.tick() if once else disp.run_until_idle(max_passes=max_passes)


def queue_entries(
    *,
    config: HwschedConfig | str | Path | None = None,
    states: Iterable[JobState] | None = None,
) -> list[QueueEntry]:
    """List queue entries (optionally filtered by state). Empty if no store exists yet."""
    cfg = _resolve_config(config)
    store = _resolve_store(cfg, create=False)
    if store is None:
        return []
    return store.list_queue(states=states)


def cancel(
    entry_id: str,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
) -> bool:
    """Cancel a queued or in-flight entry; release its budget commitment. True if canceled."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    return _dispatcher(cfg, prov).cancel(entry_id)


# --------------------------------------------------------------------------- #
# recurring schedules (Phase 3)
# --------------------------------------------------------------------------- #
def schedule_add(
    spec: SpecLike | PipelineSpec,
    *,
    config: HwschedConfig | str | Path | None = None,
    catchup: CatchupPolicy | str | None = None,
    timezone: str | None = None,
) -> Schedule:
    """Register a recurring single job or pipeline (needs ``.schedule``). Returns the Schedule."""
    cfg = _resolve_config(config)
    target = _coerce_spec_like(spec)
    policy = CatchupPolicy(catchup) if isinstance(catchup, str) else catchup
    return _recurring(cfg).add(target, catchup=policy, timezone=timezone)


def schedule_list(
    *, config: HwschedConfig | str | Path | None = None
) -> list[Schedule]:
    """List registered recurring schedules (empty if none / no store yet)."""
    cfg = _resolve_config(config)
    store = _resolve_store(cfg, create=False)
    return store.list_schedules() if store is not None else []


def schedule_tick(
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
) -> RecurringReport:
    """Fire every due schedule: single jobs are enqueued (run ``dispatch`` afterwards);
    pipeline schedules run inline through the whole-DAG budget guard (B5)."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    return _recurring(cfg, prov).tick()


def schedule_remove(
    schedule_id: str, *, config: HwschedConfig | str | Path | None = None
) -> bool:
    """Remove a recurring schedule by id. True if one was removed."""
    cfg = _resolve_config(config)
    return _recurring(cfg).remove(schedule_id)


def native_crons(
    *, config: HwschedConfig | str | Path | None = None
) -> list[NativeCron]:
    """List provider-native crons hwsched has deployed (empty if none / no store yet)."""
    cfg = _resolve_config(config)
    store = _resolve_store(cfg, create=False)
    return store.list_native_crons() if store is not None else []


def native_cron_usage(
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
) -> tuple[int, int]:
    """``(deployed, cap)`` native crons -- the Starter deployed-cron cap tracking (C4)."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    cap = prov.capabilities().cron_limit
    return len(native_crons(config=cfg)), cap


# --------------------------------------------------------------------------- #
# pipelines / DAGs (Phase 4)
# --------------------------------------------------------------------------- #
def plan_pipeline(
    pipeline: PipelineSpec,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
) -> DagPlan:
    """Plan every stage of a DAG (no spend) and the whole-DAG cost/budget verdict."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    store = _resolve_store(cfg, create=False)
    return DagRunner(cfg, prov, store).plan_dag(pipeline)


def run_pipeline(
    pipeline: PipelineSpec,
    *,
    config: HwschedConfig | str | Path | None = None,
    provider: Provider | str | None = None,
    dry_run: bool = False,
) -> DagResult:
    """Whole-DAG budget guard, then run stages in dependency order (Phase 4)."""
    cfg = _resolve_config(config)
    prov = _resolve_provider(provider, cfg)
    store = _resolve_store(cfg, create=not dry_run)
    return DagRunner(cfg, prov, store).run_dag(pipeline, dry_run=dry_run)


# --------------------------------------------------------------------------- #
# decorator sugar
# --------------------------------------------------------------------------- #
class ScheduledFunction:
    """Wraps a Python function as an entrypoint + JobSpec factory (docs/10)."""

    def __init__(self, fn: Any, defaults: dict[str, Any]) -> None:
        self.fn = fn
        self.defaults = defaults
        self.__name__ = getattr(fn, "__name__", "job")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.fn(*args, **kwargs)  # still callable locally

    def _spec(
        self,
        *,
        params: dict[str, list[Any]] | None = None,
        tasks: list[Any] | None = None,
        **overrides: Any,
    ) -> JobSpec:
        d = dict(self.defaults)
        d.update(overrides)
        data_gb = d.pop("data_gb", 0.0)
        module = getattr(self.fn, "__module__", "__main__")
        fields: dict[str, Any] = {
            "name": d.pop("name", self.__name__),
            "entrypoint": d.pop("entrypoint", f"{module}:{self.__name__}"),
            "workload": d.pop("workload"),
            "data": {"size_gb": data_gb},
        }
        if params:
            fields["params"] = params
        if tasks is not None:
            fields["tasks"] = tasks
        fields.update(d)  # remaining passthrough (deadline, framework, budget, ...)
        return JobSpec.model_validate(fields)

    def plan(self, **kwargs: Any) -> ResourcePlan:
        return plan(self._spec(**kwargs))

    def run(self, **kwargs: Any) -> RunResult:
        return run(self._spec(**kwargs))

    def sweep(self, **grid: Any) -> RunResult:
        return run(self._spec(params=grid))


def schedule(**defaults: Any) -> Any:
    """Decorator: ``@hw.schedule(workload="param_sweep", data_gb=2.0, deadline="1h")``.

    ``workload`` is required; other JobSpec fields may be passed as keywords. The
    wrapped object exposes ``.plan()``, ``.run()`` and ``.sweep(**grid)``.
    """
    if "workload" not in defaults:
        raise TypeError("schedule() requires a 'workload' keyword")

    def deco(fn: Any) -> ScheduledFunction:
        return ScheduledFunction(fn, defaults)

    return deco
