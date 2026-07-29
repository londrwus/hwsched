"""The rule engine: Signals -> ResourcePlan (docs/03 Stage 1, docs/07 heuristics).

Deterministic and transparent -- the *floor* of the planner. It must produce a sane,
safe, budget-respecting, explainable plan on its own (history/LLM only refine within
its bounds). Pure: no I/O. Same Signals => same ResourcePlan (reproducible).

Every decision appends a human-readable line to ``plan.rationale``. Fan-out is sized to
respect provider caps here (chunk + wave); the budget guard clamps cost afterwards.
"""

from __future__ import annotations

import math

from hwsched.config import HwschedConfig
from hwsched.spec import Capabilities, ResourcePlan, Signals
from hwsched.spec.enums import Device, Objective, Precision, WorkloadType

# --- memory factors: peak RAM ~ data_size x factor (docs/07 rule 5) ---
FRAMEWORK_MEM_FACTOR: dict[str, float] = {
    "pandas": 5.0,
    "vectorbt": 4.0,
    "numpy": 3.0,
    "polars": 2.0,
    "pyarrow": 2.0,
    "backtrader": 2.0,
    "nautilus_trader": 2.0,
    "cvxpy": 2.0,
    "scipy": 2.0,
    "numba": 2.0,
    "statsmodels": 3.0,
    "sklearn": 2.0,
    "scikit_learn": 2.0,
    "xgboost": 1.5,
    "lightgbm": 1.5,
    "catboost": 1.5,
}
DEFAULT_MEM_FACTOR = 3.0
STREAMING_FACTOR = 1.0

# --- per-task runtime baselines (seconds), refined by data size + history ---
CPU_TASK_TIME: dict[WorkloadType, float] = {
    WorkloadType.vectorized_backtest: 8.0,
    WorkloadType.event_backtest: 20.0,
    WorkloadType.param_sweep: 10.0,
    WorkloadType.walk_forward: 15.0,
    WorkloadType.monte_carlo: 10.0,
    WorkloadType.portfolio_opt: 8.0,
    WorkloadType.feature_eng: 60.0,
    WorkloadType.etl: 60.0,
    WorkloadType.inference: 2.0,
    WorkloadType.ml_train_trees: 300.0,
    WorkloadType.generic: 30.0,
}
GPU_TASK_TIME: dict[WorkloadType, float] = {
    WorkloadType.ml_train_dnn: 1800.0,
    WorkloadType.ml_train_rl: 3600.0,
    WorkloadType.inference: 2.0,
}

CPU_WORKLOADS = {
    WorkloadType.vectorized_backtest,
    WorkloadType.event_backtest,
    WorkloadType.param_sweep,
    WorkloadType.walk_forward,
    WorkloadType.monte_carlo,
    WorkloadType.portfolio_opt,
}
PARALLEL_WORKLOADS = CPU_WORKLOADS | {WorkloadType.feature_eng, WorkloadType.etl}

MIN_MEMORY_MIB = 512
GPU_CONTAINER_CORES = 4.0
HUGE_RAM_GB = 64.0  # above this, recommend shard/stream instead of one giant box


def _round_mib(gib: float, caps: Capabilities) -> int:
    mib = max(MIN_MEMORY_MIB, int(math.ceil(gib * 1024)))
    gran = max(1, caps.memory_granularity_mib)
    return int(math.ceil(mib / gran) * gran)


def _mem_factor(framework: str | None, workload: WorkloadType) -> float:
    factor = FRAMEWORK_MEM_FACTOR.get((framework or "").lower(), DEFAULT_MEM_FACTOR)
    if workload in (WorkloadType.feature_eng, WorkloadType.etl):
        factor = max(factor, 5.0)  # peak dataframe dominates
    return factor


# --------------------------------------------------------------------------- #
# device
# --------------------------------------------------------------------------- #
def _decide_device(signals: Signals) -> tuple[Device, str]:
    d = signals.declared
    ov = d.overrides
    if ov.device is not None:
        return ov.device, f"device={ov.device.value} pinned by resources override"
    if d.workload in (WorkloadType.ml_train_dnn, WorkloadType.ml_train_rl):
        return Device.gpu, f"{d.workload.value} is GPU-bound"
    if signals.static.gpu_frameworks:
        return Device.gpu, (
            f"GPU framework imported ({', '.join(sorted(signals.static.gpu_frameworks))})"
        )
    if d.workload == WorkloadType.inference and signals.static.device_hint is Device.gpu:
        return Device.gpu, "inference with a GPU framework imported"
    if d.workload == WorkloadType.ml_train_trees:
        return Device.cpu, "tree models are multithreaded on CPU (GPU only on explicit opt-in)"
    if d.workload in PARALLEL_WORKLOADS:
        return Device.cpu, f"{d.workload.value}: CPU, no GPU framework imported"
    return Device.cpu, "CPU default (no GPU signal)"


# --------------------------------------------------------------------------- #
# gpu sizing
# --------------------------------------------------------------------------- #
def _size_gpu(signals: Signals, caps: Capabilities) -> tuple[dict, list[str]]:
    d = signals.declared
    ov = d.overrides
    notes: list[str] = []
    precision = d.precision

    if ov.gpu_type is not None:
        gpu_type = ov.gpu_type
        primary = gpu_type[0] if isinstance(gpu_type, list) else gpu_type
        gspec = caps.gpu_by_name(primary)
        mem_needed = gspec.mem_gb if gspec else 16.0
        notes.append(f"GPU type {gpu_type} pinned by override")
    else:
        mem_needed = 8.0
        if precision in (Precision.fp32, Precision.auto):
            mem_needed *= 1.5 if precision is Precision.fp32 else 1.0
        if d.workload is WorkloadType.ml_train_rl:
            mem_needed = max(mem_needed, 12.0)
        size = signals.effective_size_gb
        if size > 10:
            mem_needed += min(24.0, size * 0.5)
        gspec = caps.smallest_gpu_fitting(mem_needed)
        if gspec is None:
            gspec = caps.gpu_ladder()[-1]
            notes.append(
                f"no GPU covers ~{mem_needed:.0f} GB; using largest ({gspec.name}); "
                "consider gradient checkpointing / smaller batch / multi-GPU"
            )
        gpu_type = gspec.name
        if precision in (Precision.fp16, Precision.bf16):
            notes.append(f"{precision.value} halves memory -> a cheaper GPU fits")
        notes.append(
            f"smallest GPU covering ~{mem_needed:.0f} GB: {gpu_type} ({gspec.mem_gb:.0f} GB)"
        )

    gpu_count = ov.gpu_count or 1
    if gpu_count > 2:
        notes.append(f">2 GPUs ({gpu_count}): expect longer scheduling waits + multiplied cost")

    cores = ov.cpu if isinstance(ov.cpu, (int, float)) else GPU_CONTAINER_CORES
    mem_mib = _round_mib(max(16.0, signals.effective_size_gb), caps)
    task_time = GPU_TASK_TIME.get(d.workload, 1800.0)
    cpu_fallback = d.workload not in (WorkloadType.ml_train_dnn, WorkloadType.ml_train_rl)

    return (
        {
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "gpu_mem_gb_needed": float(mem_needed),
            "cpu_cores": float(cores),
            "memory_mib": mem_mib,
            "est_task_time_s": float(task_time),
            "cpu_fallback": cpu_fallback,
        },
        notes,
    )


# --------------------------------------------------------------------------- #
# cpu sizing
# --------------------------------------------------------------------------- #
def _cpu_cores_for(workload: WorkloadType, ov_cpu: float | list[float] | None) -> float:
    if isinstance(ov_cpu, (int, float)):
        return float(ov_cpu)
    if isinstance(ov_cpu, list) and ov_cpu:
        return float(ov_cpu[0])
    if workload == WorkloadType.ml_train_trees:
        return 8.0
    if workload in (WorkloadType.feature_eng, WorkloadType.etl):
        return 4.0
    if workload == WorkloadType.event_backtest:
        return 1.0
    if workload == WorkloadType.generic:
        return 1.0
    return 2.0


def _size_cpu(signals: Signals, caps: Capabilities) -> tuple[dict, list[str]]:
    d = signals.declared
    ov = d.overrides
    notes: list[str] = []
    size = signals.effective_size_gb

    factor = _mem_factor(d.framework, d.workload)
    if ov.memory_gb is not None:
        mem_gb = ov.memory_gb
        notes.append(f"memory {mem_gb:g} GB pinned by override")
    else:
        mem_gb = max(0.5, size * factor) + 0.5  # headroom to avoid OOM (#1 crash cause)
        notes.append(
            f"memory ~ data {size:g} GB x {factor:g} ({d.framework or 'generic'}) + headroom"
        )
        if mem_gb > HUGE_RAM_GB:
            mem_gb = HUGE_RAM_GB
            notes.append(
                f"peak dataframe > {HUGE_RAM_GB:.0f} GB: capping RAM and recommending "
                "shard-by-symbol/date or a polars-lazy streaming path"
            )

    cores = _cpu_cores_for(d.workload, ov.cpu)
    cores = max(cores, caps.min_cpu_cores)

    task_time = CPU_TASK_TIME.get(d.workload, 30.0)
    if d.workload in (WorkloadType.param_sweep, WorkloadType.vectorized_backtest,
                      WorkloadType.walk_forward):
        task_time += size * 3.0  # bigger data -> longer per task
    if d.workload == WorkloadType.ml_train_trees and d.data_rows:
        task_time = max(task_time, d.data_rows / 20000.0)

    return (
        {
            "cpu_cores": float(cores),
            "memory_mib": _round_mib(mem_gb, caps),
            "est_task_time_s": float(task_time),
            "cpu_fallback": False,
        },
        notes,
    )


# --------------------------------------------------------------------------- #
# fan-out
# --------------------------------------------------------------------------- #
def _fanout(
    signals: Signals,
    caps: Capabilities,
    config: HwschedConfig,
    objective: Objective,
    est_task_time: float,
    gpu_count: int,
    device: Device,
    chunk_override: int | None,
    max_parallel_override: int | None,
) -> tuple[dict, list[str]]:
    n_tasks = max(1, signals.declared.n_tasks)
    notes: list[str] = []

    if n_tasks <= 1:
        return (
            {"chunk_size": 1, "n_workers": 1, "waves": 1, "max_containers": 1},
            ["single invocation (not a fan-out workload)"],
        )

    target = config.planner.target_container_seconds
    if chunk_override is not None:
        chunk = max(1, min(n_tasks, chunk_override))
        notes.append(f"chunk_size={chunk} from JobSpec")
    else:
        chunk = max(1, round(target / max(1.0, est_task_time)))
        if objective in (Objective.min_cost, Objective.max_throughput):
            chunk = min(n_tasks, chunk * 2)  # bigger chunks -> fewer cold starts
        elif objective is Objective.min_time:
            chunk = max(1, chunk // 2)  # smaller chunks -> more parallelism
        chunk = max(1, min(n_tasks, chunk))
        per_container = chunk * est_task_time
        notes.append(
            f"chunk_size={chunk} targets ~{per_container:.0f}s/container "
            f"(objective {objective.value})"
        )

    num_chunks = math.ceil(n_tasks / chunk)

    worker_cap = min(caps.max_container_concurrency, caps.map_max_concurrent)
    if max_parallel_override is not None:
        worker_cap = min(worker_cap, max_parallel_override)
    if device is Device.gpu:
        worker_cap = min(worker_cap, caps.max_gpu_concurrency // max(1, gpu_count))
    worker_cap = max(1, worker_cap)

    desired = num_chunks
    if objective in (Objective.min_cost, Objective.max_throughput):
        desired = min(num_chunks, max(1, worker_cap // 2))
    n_workers = max(1, min(desired, worker_cap))
    waves = math.ceil(num_chunks / n_workers)

    if num_chunks > caps.map_max_concurrent:
        notes.append(
            f"{num_chunks} chunks > .map cap {caps.map_max_concurrent}: run in "
            f"{waves} waves (or .spawn) to avoid ResourceExhausted"
        )
    if n_tasks > caps.max_total_inputs:
        notes.append(
            f"{n_tasks} tasks > per-function ceiling {caps.max_total_inputs}: "
            "split across function invocations"
        )

    return (
        {"chunk_size": chunk, "n_workers": n_workers, "waves": waves, "max_containers": n_workers},
        notes,
    )


# --------------------------------------------------------------------------- #
# history refinement (Stage 2)
# --------------------------------------------------------------------------- #
def _history_refine(plan: ResourcePlan, signals: Signals, caps: Capabilities) -> list[str]:
    """Right-size the plan from measured history -- but NEVER override a hard pin
    (``resources.*`` overrides and an explicit ``timeout`` are the user's word, docs/02)."""
    h = signals.history
    ov = signals.declared.overrides
    notes: list[str] = []
    if not h.has_data:
        return notes

    # Memory: set from measured p95 (+15% headroom) unless the user pinned memory.
    if h.p95_peak_mem_mib and ov.memory_gb is None:
        target = int(math.ceil(h.p95_peak_mem_mib * 1.15))
        target = max(MIN_MEMORY_MIB, target)
        if target != plan.memory_mib:
            notes.append(
                f"memory set to p95 {h.p95_peak_mem_mib:.0f} MiB x1.15 = {target} MiB "
                f"(was {plan.memory_mib}) from {h.n_runs} past runs"
            )
            plan.memory_mib = target

    # Idle-GPU -> CPU downgrade, unless the user pinned ANY GPU hardware (device, gpu_type
    # or gpu_count are all hard pins -- pinning gpu_type without device must still win).
    gpu_pinned = ov.device is not None or ov.gpu_type is not None or ov.gpu_count is not None
    if (
        plan.device is Device.gpu
        and not gpu_pinned
        and h.mean_gpu_util is not None
        and h.mean_gpu_util < 0.15
    ):
        notes.append(
            f"past GPU util {h.mean_gpu_util:.0%} < 15%: downgrading to CPU "
            "(CPU would be far cheaper)"
        )
        plan.device = Device.cpu
        plan.gpu_type = None
        plan.gpu_count = 0
        plan.cpu_cores = max(plan.cpu_cores, 4.0)

    # Timeout from measured p95 wall clock x1.5 -- only when the user did not pin a timeout,
    # and only to RAISE it (never shrink an explicit or generous timeout into a premature kill).
    if h.p95_duration_s and signals.declared.timeout_s is None:
        new_timeout = min(caps.max_timeout_s, int(math.ceil(h.p95_duration_s * 1.5)))
        if new_timeout > plan.timeout_s:
            notes.append(f"timeout raised to p95 duration {h.p95_duration_s:.0f}s x1.5")
            plan.timeout_s = new_timeout

    return notes


# --------------------------------------------------------------------------- #
# main entry
# --------------------------------------------------------------------------- #
def plan_resources(
    signals: Signals,
    caps: Capabilities,
    config: HwschedConfig,
    *,
    objective: Objective | None = None,
    budget_max_usd: float | None = None,
    chunk_size: int | None = None,
    max_parallel: int | None = None,
) -> ResourcePlan:
    """Produce a base ResourcePlan for *signals* under *objective* (pure, deterministic)."""
    d = signals.declared
    obj = objective or d.objective or config.general.objective

    device, device_reason = _decide_device(signals)

    if device is Device.gpu:
        sizing, size_notes = _size_gpu(signals, caps)
        gpu_count = sizing["gpu_count"]
    else:
        sizing, size_notes = _size_cpu(signals, caps)
        gpu_count = 0

    fan, fan_notes = _fanout(
        signals, caps, config, obj, sizing["est_task_time_s"], max(1, gpu_count), device,
        chunk_size, max_parallel,
    )

    preemptible = d.preemptible if d.preemptible is not None else True
    per_container = fan["chunk_size"] * sizing["est_task_time_s"]
    cold = caps.gpu_cold_start_s if device is Device.gpu else caps.cpu_cold_start_s
    timeout = d.timeout_s or int(max(300, (per_container + cold) * 1.5))
    timeout = min(timeout, caps.max_timeout_s)

    plan = ResourcePlan(
        provider=caps.provider,
        device=device,
        gpu_type=sizing.get("gpu_type"),
        gpu_count=gpu_count,
        gpu_mem_gb_needed=sizing.get("gpu_mem_gb_needed"),
        cpu_fallback=sizing.get("cpu_fallback", False),
        cpu_cores=sizing["cpu_cores"],
        memory_mib=sizing["memory_mib"],
        n_tasks=max(1, d.n_tasks),
        chunk_size=fan["chunk_size"],
        n_workers=fan["n_workers"],
        max_containers=fan["max_containers"],
        waves=fan["waves"],
        timeout_s=timeout,
        retries=d.retries,
        region=d.region,
        preemptible=preemptible,
        est_task_time_s=sizing["est_task_time_s"],
        signals_digest=signals.digest(),
    )

    # rationale
    plan.add_reason(device_reason + ".")
    for n in size_notes:
        plan.add_reason(n + ".")
    for n in fan_notes:
        plan.add_reason(n + ".")
    plan.add_reason(
        f"preemptible={preemptible} (base rate for batch work), region={d.region or 'none'}."
    )

    # tiny-job hint (docs/07 rule 9)
    if plan.n_tasks == 1 and sizing["est_task_time_s"] < cold:
        plan.add_reason(
            "tiny job: cloud cold-start may exceed the work -- consider running locally."
        )

    # Stage 2: history refinement
    if config.planner.use_history:
        for n in _history_refine(plan, signals, caps):
            plan.add_reason("History: " + n + ".")

    # confidence: start from the profiler's signal-quality score (which already folds in
    # the data-driven history term -- do NOT re-add it here, that was a double count), then
    # apply only plan-specific adjustments.
    conf = signals.base_confidence
    if not d.overrides.is_empty:
        conf = min(1.0, conf + 0.10)  # hard pins remove hardware uncertainty
    if d.workload is WorkloadType.generic:
        conf = min(conf, 0.4)
        plan.add_reason("generic workload -> low confidence; dry-run recommended.")
    plan.confidence = max(0.05, min(0.98, conf))

    return plan
