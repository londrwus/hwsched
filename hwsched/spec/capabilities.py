"""Capabilities -- what a provider offers (docs/04).

This is the ONLY thing the core (planner/cost/budget) reads about a provider -- never
the Modal SDK. GPU catalog + prices, concurrency caps, per-function limits, regions and
the cost multipliers all live here so a Modal price change is a one-line update.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class GpuSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    mem_gb: float
    usd_per_s: float
    max_per_container: int = 8

    @property
    def usd_per_hour(self) -> float:
        return self.usd_per_s * 3600


class Violation(BaseModel):
    """A capability breach surfaced by ``Provider.validate`` BEFORE any network call."""

    model_config = ConfigDict(frozen=True)

    code: str
    message: str
    field: str | None = None
    severity: str = "error"  # "error" | "warn"

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


class Capabilities(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    provider: str = "modal"

    # Pricing (base, per-second).
    gpus: list[GpuSpec] = Field(default_factory=list)
    cpu_usd_per_core_s: float = 0.0
    mem_usd_per_gib_s: float = 0.0
    min_cpu_cores: float = 0.125
    memory_granularity_mib: int = 1  # round memory requests up to this

    # Concurrency caps (workspace-wide for Modal).
    max_container_concurrency: int = 100
    max_gpu_concurrency: int = 10

    # Per-function limits.
    map_max_concurrent: int = 1000
    max_pending_inputs: int = 2000
    max_pending_spawn: int = 1_000_000
    max_total_inputs: int = 25_000
    max_timeout_s: int = 86_400
    cron_limit: int = 5

    # Regions & cost multipliers (default = base rate; conditional).
    regions: list[str] = Field(default_factory=list)
    preemptible_multiplier: float = 1.0  # base rate when preemptible (default)
    non_preemptible_multiplier: float = 3.0  # applied only on opt-in to guaranteed exec
    region_multiplier: dict[str, float] = Field(default_factory=dict)
    default_region_multiplier: float = 1.75  # used when a region is pinned but unlisted

    # Feature flags.
    supports_cron: bool = True
    supports_spawn: bool = True
    supports_batched: bool = True
    supports_preemptible: bool = True
    supports_region_pin: bool = True

    # Overhead defaults (used by the cost estimator).
    cpu_cold_start_s: float = 3.0
    gpu_cold_start_s: float = 25.0

    # ------------------------------------------------------------------ #
    def gpu_by_name(self, name: str) -> GpuSpec | None:
        target = name.upper()
        for g in self.gpus:
            if g.name.upper() == target:
                return g
        return None

    def gpu_ladder(self) -> list[GpuSpec]:
        """GPUs ordered cheapest-first by $/s (the $/perf selection ladder)."""
        return sorted(self.gpus, key=lambda g: g.usd_per_s)

    def smallest_gpu_fitting(self, mem_gb_needed: float) -> GpuSpec | None:
        """Cheapest GPU whose memory covers the requirement, else None."""
        for g in self.gpu_ladder():
            if g.mem_gb >= mem_gb_needed:
                return g
        return None

    def cheaper_gpu_than(self, name: str, mem_gb_needed: float = 0.0) -> GpuSpec | None:
        """Next cheaper GPU than *name* that still fits *mem_gb_needed* (downgrade)."""
        current = self.gpu_by_name(name)
        if current is None:
            return None
        candidates = [
            g
            for g in self.gpu_ladder()
            if g.usd_per_s < current.usd_per_s and g.mem_gb >= mem_gb_needed
        ]
        return candidates[-1] if candidates else None

    def cost_multiplier(self, preemptible: bool, region: str | None) -> float:
        """Combined conditional multiplier (docs/05 1.3). Multipliers stack.

        Default execution (preemptible, no region pin) = 1.0 (base rate)."""
        mult = self.preemptible_multiplier if preemptible else self.non_preemptible_multiplier
        if region:
            mult *= self.region_multiplier.get(region, self.default_region_multiplier)
        return mult
