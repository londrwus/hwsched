"""Telemetry & result objects: JobStatus, RunRecord, RunResult.

``RunRecord`` is the unit of history + the ledger row (plan vs actual). ``RunResult``
is what ``hwsched.run()`` returns. Both are provider-agnostic; the provider's
``collect_telemetry`` must produce a RunRecord so history/budget work identically
across clouds (docs/04 rule 4).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.cost import CostEstimate
from hwsched.spec.enums import ErrorClass, JobState, Outcome
from hwsched.spec.plan import ResourcePlan


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


class Handle(BaseModel):
    """Opaque reference to a submitted job. ``native_ref`` is provider-specific."""

    model_config = ConfigDict(validate_assignment=True)

    id: str
    provider: str
    native_ref: str | None = None
    submitted_at: str = Field(default_factory=_utcnow_iso)
    n_workers: int = 1
    gpu_count: int = 0


class JobStatus(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    state: JobState = JobState.queued
    running_workers: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    total_tasks: int = 1
    # Which task indices failed (D5 per-task retry). Empty when unknown -- the retry then
    # falls back to "the first ``failed_tasks`` indices".
    failed_task_indices: list[int] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    running_cost_usd: float | None = None
    message: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.state in {JobState.succeeded, JobState.failed, JobState.canceled}


class RunRecord(BaseModel):
    """One run's plan + measured actuals. Feeds history refinement and the ledger."""

    model_config = ConfigDict(validate_assignment=True)

    id: str
    name: str
    signature: str
    provider: str = "modal"
    handle_id: str | None = None
    plan: ResourcePlan | None = None

    # Measured actuals.
    peak_mem_mib: float | None = None
    cpu_util: float | None = None  # 0..1
    gpu_util: float | None = None  # 0..1
    duration_s: float | None = None  # whole-run wall clock
    task_time_s: float | None = None  # measured mean per-task runtime (config-independent)
    actual_cost_usd: float | None = None

    # Fan-out outcome.
    n_tasks: int = 1
    n_failed_tasks: int = 0
    # Indices of the failed fan-out tasks (D5). Empty when the provider can't attribute
    # failures per task; the per-task retry then re-runs the first ``n_failed_tasks``.
    failed_task_indices: list[int] = Field(default_factory=list)

    outcome: Outcome = Outcome.succeeded
    error_class: ErrorClass = ErrorClass.none
    error_message: str | None = None  # provider failure text; feeds classify_failure

    # Reproducibility & audit.
    image: str | None = None
    seeds: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, str] = Field(default_factory=dict)
    idempotency_key: str | None = None
    llm_prompt: str | None = None
    llm_response: str | None = None

    created_at: str = Field(default_factory=_utcnow_iso)
    finished_at: str | None = None

    @property
    def cost_per_task_usd(self) -> float | None:
        if self.actual_cost_usd is None or self.n_tasks <= 0:
            return None
        return self.actual_cost_usd / self.n_tasks


class RunResult(BaseModel):
    """Return value of ``hwsched.run()``."""

    model_config = ConfigDict(validate_assignment=True)

    spec_name: str
    plan: ResourcePlan
    cost: CostEstimate
    handle: Handle | None = None
    run_id: str | None = None  # set once committed/submitted; None on pre-submit returns
    status: JobState = JobState.queued
    actual_cost_usd: float | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    run_record: RunRecord | None = None
    submitted: bool = False
    dry_run: bool = False
    budget_decision: str | None = None
    message: str | None = None
    # Per-task RETURN VALUES of the fan-out, in task order, when the run was launched with
    # ``collect_results=True`` and finished terminally. ``None`` means results were not
    # collected (the default -- avoids the ``fc.get()`` round-trip and any large payload);
    # an empty list means collection was attempted but nothing came back. See
    # ``Provider.results`` (docs/04) -- this is how a research fan-out gets its outputs back
    # without persisting them to a Volume by hand.
    results: list[Any] | None = None
    # One-time budget-threshold alerts crossed by this run's spend (docs/08 B1).
    alerts: list[str] = Field(default_factory=list)
    # Non-fatal notices (e.g. approaching the native-cron cap, docs/08 C4).
    warnings: list[str] = Field(default_factory=list)
