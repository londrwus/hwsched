"""ResourcePlan -- the planner's decision (docs/03-resource-planner.md).

Abstract, provider-agnostic: it names a device, GPU type/count, cores, memory,
fan-out shape, and carries a human-readable ``rationale`` plus a ``confidence``.
The provider adapter translates this to native config; nothing here knows Modal.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.durations import format_duration
from hwsched.spec.enums import Device


class ResourcePlan(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    provider: str = "modal"
    device: Device = Device.cpu

    # GPU selection (None for CPU). ``gpu_type`` may be a single name or an
    # ordered fallback list (e.g. ["L4", "A10"]).
    gpu_type: str | list[str] | None = None
    gpu_count: int = 0
    # VRAM the workload needs (set by the planner) so the downgrade ladder only steps
    # to a cheaper GPU that still fits; ``cpu_fallback`` marks a GPU plan that could run
    # on CPU (guard/planner may switch it under budget pressure).
    gpu_mem_gb_needed: float | None = None
    cpu_fallback: bool = False

    # Per-container resources.
    cpu_cores: float = 1.0
    memory_mib: int = 1024
    ephemeral_disk_mib: int = 0

    # Fan-out shape.
    n_workers: int = 1
    chunk_size: int = 1
    max_containers: int = 1
    n_tasks: int = 1
    waves: int = 1  # how many sequential batches when n_workers exceeds a cap

    # Execution policy.
    timeout_s: int = 300
    retries: int = 2
    region: str | None = None
    preemptible: bool = True

    # Estimates. ``est_task_time_s`` is the planner's per-task runtime estimate (the
    # cost estimator turns it into billed container-seconds); ``est_duration_s`` is
    # the wall-clock estimate and ``est_cost_usd`` the dollar estimate (both filled by
    # the cost estimator, None until estimated).
    est_task_time_s: float | None = None
    est_cost_usd: float | None = None
    est_duration_s: float | None = None

    # Explanation & provenance.
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    rationale: list[str] = Field(default_factory=list)
    signals_digest: str = ""
    downgraded: bool = False  # set by the budget guard when the ladder was applied

    # ------------------------------------------------------------------ #
    @property
    def gpu_type_primary(self) -> str | None:
        if self.gpu_type is None:
            return None
        if isinstance(self.gpu_type, list):
            return self.gpu_type[0] if self.gpu_type else None
        return self.gpu_type

    @property
    def memory_gib(self) -> float:
        return self.memory_mib / 1024.0

    @property
    def concurrent_containers(self) -> int:
        """Containers this plan runs at once (a single wave). The dispatcher counts
        this against the workspace container cap (docs/06 section 2). ``waves`` bound
        sequential batches, so only one wave occupies capacity at a time."""
        if self.max_containers > 0:
            return max(1, min(self.n_workers, self.max_containers))
        return max(1, self.n_workers)

    @property
    def concurrent_gpus(self) -> int:
        """GPUs this plan holds at once = per-container GPUs x concurrent containers.
        Zero for a CPU plan. Counted against the workspace GPU cap on admission."""
        if self.device is not Device.gpu:
            return 0
        return self.gpu_count * self.concurrent_containers

    def add_reason(self, reason: str) -> None:
        self.rationale.append(reason)

    def rationale_text(self, sep: str = " ") -> str:
        return sep.join(self.rationale)

    def with_changes(self, **changes: object) -> ResourcePlan:
        """Return a copy with fields updated (used by the downgrade ladder)."""
        return self.model_copy(update=changes, deep=True)

    def one_line(self) -> str:
        """Compact single-line summary for CLI/logging."""
        if self.device is Device.gpu:
            g = self.gpu_type_primary or "gpu"
            hw = f"{g}x{self.gpu_count}" if self.gpu_count > 1 else g
        else:
            hw = f"{self.cpu_cores:g} core"
        mem = f"{self.memory_gib:g}GiB"
        fan = f"{self.n_workers}w x {self.chunk_size}t" if self.n_tasks > 1 else "single"
        wave = f" ({self.waves} waves)" if self.waves > 1 else ""
        cost = f"~${self.est_cost_usd:.2f}" if self.est_cost_usd is not None else "$?"
        dur = format_duration(self.est_duration_s) if self.est_duration_s is not None else "?"
        return f"{self.device.value}:{hw} {mem} {fan}{wave} {cost} ~{dur} (conf {self.confidence:.2f})"
