"""Configuration: ``hwsched.toml`` + environment, with precedence handled by callers.

Precedence (highest first): CLI flags > JobSpec fields > hwsched.toml > built-in
defaults. Secrets/credentials come from the environment or ``modal token`` -- never
from committed config.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.enums import Objective

DEFAULT_CONFIG_FILENAMES = ("hwsched.toml",)


class GeneralConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str = "modal"
    objective: Objective = Objective.balanced


class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    monthly_usd: float = 30.0
    reserve_usd: float = 3.0
    per_job_max_usd: float = 5.0
    # >= 1.0 so the estimate's `high` is always conservative (never below `expected`).
    safety_multiplier: float = Field(default=1.2, ge=1.0)
    allow_overage: bool = False
    alert_thresholds: list[float] = Field(default_factory=lambda: [0.5, 0.8, 0.95])
    # At/above this fraction of the monthly budget the system enters conservative mode
    # (force min_cost, no GPU/LLM upgrades, defer low-priority queued jobs -- docs/08 B1).
    conservative_fraction: float = Field(default=0.95, gt=0.0, le=1.0)


class PlannerConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target_container_seconds: float = 60.0
    min_container_seconds: float = 30.0
    max_container_seconds: float = 120.0
    use_history: bool = True
    # LLM-assisted planner (Stage 3, docs/03). Off by default; runs only on low-confidence
    # plans (< threshold) or when forced, and is always clamped to rule+cap+budget bounds.
    use_llm: bool = False
    llm_provider: str = "deepseek"
    llm_model: str = "deepseek-chat"
    llm_base_url: str = "https://api.deepseek.com"
    llm_confidence_threshold: float = 0.5  # only call the LLM below this confidence
    llm_cost_delta_max_usd: float = 1.0  # a GPU/upgrade may add at most this over the rule plan
    llm_max_tokens: int = 400
    llm_timeout_s: float = 30.0


class ModalConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    region: str | None = None
    # Default execution is preemptible (base rate). None => planner default (True for batch).
    preemptible: bool | None = None
    reserved_gpu: int = 0  # headroom for out-of-band Modal usage (docs/06 §2)
    reserved_containers: int = 0
    # Pin cpu=(n, n) (request == limit). Unpinned containers burst and bill the burst
    # (field: real spend ~3-4x the estimate). Turn off only if you WANT bursting.
    pin_cpu: bool = True
    # A call still not back after timeout_s x waves + this grace is cancelled and
    # reported as a timeout (retried by the ladder) instead of hanging the run.
    stall_grace_s: float = 300.0
    # Upper bound for fetching one chunk's result once the run is terminal.
    results_timeout_s: float = 300.0
    # Size fan-out to this process's fair share of the workspace container cap when
    # several hwsched/other clients play at once (hwsched/scheduler/share.py).
    fair_share: bool = False


class StoreConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    backend: str = "sqlite"  # sqlite | jsonl | modal
    path: str = ".hwsched_runs/runs.db"


class SchedulerConfig(BaseModel):
    """Priority queue + dispatcher knobs (docs/06 section 2)."""

    model_config = ConfigDict(extra="ignore")

    # Headroom left free in the shared workspace pool for out-of-band usage. Falls back
    # to ``modal.reserved_*`` when zero (that knob predates this section).
    reserved_gpu: int = 0
    reserved_containers: int = 0
    # Starvation guard: a pending job's effective priority gains +1 per this many
    # seconds waited. 0 disables aging (pure priority + EDF ordering).
    aging_period_s: float = 0.0
    # Safety bound on dispatch passes so a pathological loop can't spin forever.
    max_passes: int = 1000
    # OOM memory-escalation ladder (docs/08 A1): multipliers of the ORIGINAL plan memory
    # applied on successive OOM retries, then the job fails. Length bounds OOM retries.
    oom_memory_ladder: list[float] = Field(default_factory=lambda: [1.5, 2.5])
    # Partial-sweep per-task retry (docs/08 D5): how many follow-up runs of just the failed
    # tasks to spawn before accepting a partial outcome. 0 disables per-task retry.
    max_partial_retries: int = 1


class HwschedConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    general: GeneralConfig = Field(default_factory=GeneralConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    modal: ModalConfig = Field(default_factory=ModalConfig)
    store: StoreConfig = Field(default_factory=StoreConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)

    # ------------------------------------------------------------------ #
    @classmethod
    def defaults(cls) -> HwschedConfig:
        return cls()


def _find_config(explicit: str | Path | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    for name in DEFAULT_CONFIG_FILENAMES:
        p = Path.cwd() / name
        if p.exists():
            return p
    return None


def _apply_env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    """Environment overrides for a handful of high-value knobs.

    ``HWSCHED_MONTHLY_USD``, ``HWSCHED_PROVIDER``, ``HWSCHED_OBJECTIVE``,
    ``HWSCHED_SAFETY_MULTIPLIER``, ``HWSCHED_STORE_PATH``, ``HWSCHED_ALLOW_OVERAGE``.
    """
    env = os.environ
    general = data.setdefault("general", {})
    budget = data.setdefault("budget", {})
    store = data.setdefault("store", {})

    if v := env.get("HWSCHED_PROVIDER"):
        general["provider"] = v
    if v := env.get("HWSCHED_OBJECTIVE"):
        general["objective"] = v
    if v := env.get("HWSCHED_MONTHLY_USD"):
        budget["monthly_usd"] = float(v)
    if v := env.get("HWSCHED_SAFETY_MULTIPLIER"):
        budget["safety_multiplier"] = float(v)
    if v := env.get("HWSCHED_ALLOW_OVERAGE"):
        budget["allow_overage"] = v.strip().lower() in {"1", "true", "yes", "on"}
    if v := env.get("HWSCHED_STORE_PATH"):
        store["path"] = v
    return data


def load_config(path: str | Path | None = None) -> HwschedConfig:
    """Load config from ``hwsched.toml`` (if present) + environment, else defaults."""
    data: dict[str, Any] = {}
    cfg_path = _find_config(path)
    if cfg_path is not None:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    data = _apply_env_overrides(data)
    return HwschedConfig.model_validate(data)
