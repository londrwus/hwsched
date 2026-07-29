"""Cost estimator: ResourcePlan -> CostEstimate (docs/05).

Pure pricing math over the provider ``Capabilities``. Returns a *range*
``(low, expected, high)``; the budget guard compares against ``high``. The
``SAFETY_MULT`` folds into ``high`` (conservative against cold-start/duration error)
and is separate from the provider's region/preemptible multipliers (which default
to 1.0 for batch work).

History is used as a measured **per-task runtime** (config-independent), which is then
re-priced at the CURRENT plan's rates + region/preemptible multipliers. This is critical:
a plan's ``signature`` deliberately excludes hardware/preemptible/region, so a rolled-up
runtime must NOT carry a stale price -- otherwise opting into non-preemptible (3x) or a
region pin would be estimated at the old cheap rate and the guard could approve an
overspend (docs/08 invariant 1). The empirical range comes from the measured runtime's
*relative* dispersion (a coefficient of variation), never a stale absolute dollar amount.
"""

from __future__ import annotations

import math

from hwsched.spec import Capabilities, CostBreakdown, CostEstimate, HistorySignals, ResourcePlan
from hwsched.spec.enums import Device

DEFAULT_TASK_TIME_S = 60.0
# Below this many past runs, measured dispersion is too noisy -> analytic (confidence) range.
MIN_HISTORY_FOR_EMPIRICAL_RANGE = 3


def _per_container_component_rates(
    plan: ResourcePlan, caps: Capabilities
) -> tuple[float, float, float]:
    """Base (pre-multiplier) $/s for gpu, cpu, mem of a single container."""
    gpu_rate = 0.0
    if plan.device is Device.gpu and plan.gpu_type_primary:
        g = caps.gpu_by_name(plan.gpu_type_primary)
        if g is not None:
            gpu_rate = g.usd_per_s * max(1, plan.gpu_count)
    cpu_rate = caps.cpu_usd_per_core_s * plan.cpu_cores
    mem_rate = caps.mem_usd_per_gib_s * plan.memory_gib
    return gpu_rate, cpu_rate, mem_rate


def estimate_cost(
    plan: ResourcePlan,
    caps: Capabilities,
    *,
    safety_multiplier: float = 1.2,
    history: HistorySignals | None = None,
    default_task_time_s: float = DEFAULT_TASK_TIME_S,
) -> CostEstimate:
    """Estimate the cost + wall-clock duration of executing *plan* on *caps*."""
    n_tasks = max(1, plan.n_tasks)
    chunk = max(1, plan.chunk_size)
    invocations = math.ceil(n_tasks / chunk)

    # Per-container rate with the conditional provider multipliers (no safety yet).
    gpu_rate, cpu_rate, mem_rate = _per_container_component_rates(plan, caps)
    multiplier = caps.cost_multiplier(plan.preemptible, plan.region)
    eff_gpu = gpu_rate * multiplier
    eff_cpu = cpu_rate * multiplier
    eff_mem = mem_rate * multiplier
    eff_container_rate = eff_gpu + eff_cpu + eff_mem

    # Per-task runtime: prefer the MEASURED runtime from history (re-priced at the current
    # rates above), else the planner's estimate, else a default. Using measured *runtime*
    # (not a stale $ total) means the current plan's multipliers are always applied.
    from_history = False
    if history is not None and history.has_data and history.mean_task_time_s:
        task_time = history.mean_task_time_s
        from_history = True
    elif plan.est_task_time_s is not None:
        task_time = plan.est_task_time_s
    else:
        task_time = default_task_time_s

    # Cold start is billed per distinct CONTAINER, not per chunk (docs/05: `... n_workers`).
    cold_start = caps.gpu_cold_start_s if plan.device is Device.gpu else caps.cpu_cold_start_s
    containers = max(1, min(plan.n_workers, invocations))
    compute_seconds = n_tasks * task_time
    coldstart_seconds = containers * cold_start
    billed_seconds = compute_seconds + coldstart_seconds

    # Breakdown: compute split by resource, cold-start into overhead (all at current rates).
    breakdown = CostBreakdown(
        gpu=eff_gpu * compute_seconds,
        cpu=eff_cpu * compute_seconds,
        mem=eff_mem * compute_seconds,
        overhead=eff_container_rate * coldstart_seconds,
    )
    expected = eff_container_rate * billed_seconds

    # Wall-clock: sequential waves of concurrent workers.
    per_container_runtime = chunk * task_time + cold_start
    effective_workers = max(1, min(plan.n_workers, invocations))
    waves = plan.waves if plan.waves and plan.waves > 0 else math.ceil(invocations / effective_workers)
    duration_s = waves * per_container_runtime

    # Range. When we have enough runs, widen by the measured *relative* dispersion (CV of
    # per-task runtime, else $/task) scaled to the CURRENT expected -- dynamic but never a
    # stale absolute dollar amount. Otherwise widen by planner confidence. SAFETY_MULT is a
    # floor on `high` either way (never approve a job that might blow the budget).
    measured_cv: float | None = None
    if history is not None and history.n_runs >= MIN_HISTORY_FOR_EMPIRICAL_RANGE:
        measured_cv = history.task_time_cv if history.task_time_cv is not None else history.cost_cv

    if measured_cv is not None:
        spread = min(1.0, measured_cv)
        high = expected * (safety_multiplier + spread)
        low = expected * max(0.5, 1.0 - 0.5 * spread)
    else:
        uncertainty = 0.5 * (1.0 - plan.confidence)
        high = expected * (safety_multiplier + uncertainty)
        low = expected * max(0.5, 0.98 - 0.5 * uncertainty)

    assumptions = [
        f"per-task runtime ~{task_time:g}s x {n_tasks} tasks in {containers} container(s)",
        f"cold start {cold_start:g}s x {containers} = {coldstart_seconds:g}s overhead",
        f"provider multiplier {multiplier:g}x "
        f"(preemptible={plan.preemptible}, region={plan.region or 'none'})",
        f"safety multiplier {safety_multiplier:g}x as a floor on high",
    ]
    if from_history:
        assumptions.append(
            "runtime from history re-priced at current rates (multipliers always applied)"
        )
    if measured_cv is not None:
        assumptions.append(
            f"range from measured dispersion cv={measured_cv:.2f} over {history.n_runs} runs"
        )

    # Keep full precision here; the CLI/output layer rounds for display.
    return CostEstimate(
        low=low,
        expected=expected,
        high=high,
        breakdown=breakdown,
        duration_s=duration_s,
        assumptions=assumptions,
        from_history=from_history,
    )
