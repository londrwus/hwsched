"""Signals -- normalized planner input (docs/03 Stage 0).

Merges three sources: ``declared`` (from the JobSpec), ``static`` (cheap code/data
introspection, no execution) and ``history`` (measured stats from past runs). Later
sources refine but never silently override earlier HARD PINS (resource overrides).
"""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.enums import DataLocality, Device, Objective, Precision, WorkloadType
from hwsched.spec.job import ResourceOverrides


class DeclaredSignals(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    workload: WorkloadType
    framework: str | None = None
    precision: Precision = Precision.auto
    data_size_gb: float = 0.0
    data_rows: int | None = None
    data_locality: DataLocality = DataLocality.auto
    n_tasks: int = 1
    has_grid: bool = False
    overrides: ResourceOverrides = Field(default_factory=ResourceOverrides)
    objective: Objective = Objective.balanced
    deadline_s: int | None = None
    timeout_s: int | None = None
    budget_max_usd: float | None = None
    preemptible: bool | None = None
    region: str | None = None
    retries: int = 2


class StaticSignals(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    entrypoint_resolved: bool = False
    gpu_frameworks: list[str] = Field(default_factory=list)
    cpu_frameworks: list[str] = Field(default_factory=list)
    tree_frameworks: list[str] = Field(default_factory=list)
    device_hint: Device | None = None  # inferred purely from imports
    measured_size_gb: float | None = None  # from stat() of local data
    n_tasks_from_grid: int | None = None
    parallel_shape: str | None = None  # e.g. "map", "loop", "single"
    notes: list[str] = Field(default_factory=list)


class HistorySignals(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    n_runs: int = 0
    p95_peak_mem_mib: float | None = None
    mean_cpu_util: float | None = None  # 0..1
    mean_gpu_util: float | None = None  # 0..1
    p95_duration_s: float | None = None
    mean_cost_per_task_usd: float | None = None
    last_outcome: str | None = None

    # Measured PER-TASK runtime (config-independent) -- the estimator re-prices it at the
    # CURRENT plan's rates/multipliers, so reusing history can never hide a more expensive
    # hardware/preemptible/region choice (docs/05). Dispersion drives data-driven confidence
    # and the cost range. All optional so a cold-start / hand-built HistorySignals validates.
    mean_task_time_s: float | None = None
    task_time_cv: float | None = None  # coefficient of variation of per-task runtime
    cost_cv: float | None = None  # coefficient of variation of $/task (fallback dispersion)
    duration_cv: float | None = None  # coefficient of variation of per-run duration

    @property
    def has_data(self) -> bool:
        return self.n_runs > 0

    @property
    def stability(self) -> float:
        """0..1 -- how consistent past runs were (1 = no variance). Prefers duration CV,
        falls back to cost CV; unknown variance is treated as fully stable."""
        cv = self.duration_cv if self.duration_cv is not None else self.cost_cv
        if cv is None:
            return 1.0
        return max(0.0, 1.0 - min(cv, 1.0))


class Signals(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    declared: DeclaredSignals
    static: StaticSignals = Field(default_factory=StaticSignals)
    history: HistorySignals = Field(default_factory=HistorySignals)
    base_confidence: float = 0.5

    @property
    def effective_size_gb(self) -> float:
        """Prefer a measured size over the declared hint."""
        if self.static.measured_size_gb is not None:
            return self.static.measured_size_gb
        return self.declared.data_size_gb

    def digest(self) -> str:
        """Stable hash of the sizing-relevant inputs -> ResourcePlan.signals_digest.

        Same signals => same digest => reproducible plan (docs/03 testing)."""
        payload = {
            "workload": self.declared.workload.value,
            "framework": self.declared.framework,
            "precision": self.declared.precision.value,
            "size_gb": round(self.effective_size_gb, 3),
            "rows": self.declared.data_rows,
            "n_tasks": self.declared.n_tasks,
            "objective": self.declared.objective.value,
            "deadline_s": self.declared.deadline_s,
            "overrides": self.declared.overrides.model_dump(mode="json"),
            "gpu_frameworks": sorted(self.static.gpu_frameworks),
            "device_hint": self.static.device_hint.value if self.static.device_hint else None,
            "history_runs": self.history.n_runs,
            "p95_mem": self.history.p95_peak_mem_mib,
            # measured runtime + dispersion feed the plan (cost/confidence) -> part of the digest
            "hist_task_time": self.history.mean_task_time_s,
            "hist_task_cv": self.history.task_time_cv,
            "hist_duration_cv": self.history.duration_cv,
            "hist_cost_cv": self.history.cost_cv,
        }
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]
