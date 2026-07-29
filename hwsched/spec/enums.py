"""Enumerations shared across the whole system.

These are part of the frozen contract: the planner, cost, budget, providers and
store all speak in these terms. Adding a WorkloadType means adding a rule branch
in ``planner/`` and a row in ``docs/07-workload-hardware-map.md`` (kept in lockstep).
"""

from __future__ import annotations

from enum import Enum


class WorkloadType(str, Enum):
    """The primary sizing signal. See docs/07-workload-hardware-map.md."""

    vectorized_backtest = "vectorized_backtest"
    event_backtest = "event_backtest"
    param_sweep = "param_sweep"
    walk_forward = "walk_forward"
    monte_carlo = "monte_carlo"
    portfolio_opt = "portfolio_opt"
    ml_train_trees = "ml_train_trees"
    ml_train_dnn = "ml_train_dnn"
    ml_train_rl = "ml_train_rl"
    feature_eng = "feature_eng"
    etl = "etl"
    inference = "inference"
    generic = "generic"


class Device(str, Enum):
    cpu = "cpu"
    gpu = "gpu"


class Objective(str, Enum):
    """Optimization target. ``balanced`` is the default."""

    balanced = "balanced"
    min_cost = "min_cost"
    min_time = "min_time"
    max_throughput = "max_throughput"


class Precision(str, Enum):
    auto = "auto"
    fp32 = "fp32"
    fp16 = "fp16"
    bf16 = "bf16"


class DataLocality(str, Enum):
    auto = "auto"
    remote = "remote"
    volume = "volume"
    upload = "upload"


class Outcome(str, Enum):
    """Terminal state of a run, recorded in the RunRecord/ledger."""

    succeeded = "succeeded"
    failed = "failed"
    canceled = "canceled"
    partial = "partial"  # some fan-out tasks failed


class ErrorClass(str, Enum):
    """Failure classification -- drives retry policy (docs/08 D2)."""

    none = "none"
    oom = "oom"
    timeout = "timeout"
    transient = "transient"  # capacity / preemption / network -> retry
    capacity = "capacity"
    preemption = "preemption"
    deterministic = "deterministic"  # bug / repeatable -> do NOT burn budget retrying
    budget = "budget"


class BudgetDecision(str, Enum):
    approve = "approve"
    downgrade = "downgrade"
    refuse = "refuse"


class OnFailure(str, Enum):
    """Per-node DAG failure policy (docs/06 Phase 4, docs/08 E2)."""

    retry = "retry"
    skip_descendants = "skip_descendants"
    fail_fast = "fail_fast"


class CatchupPolicy(str, Enum):
    """Missed-tick policy for recurring schedules (docs/06 section 3, docs/08 E1)."""

    skip = "skip"  # don't backfill; run only the most recent due tick (default)
    run_once = "run_once"  # collapse all missed ticks into a single catch-up run
    backfill = "backfill"  # one run per missed tick


class JobState(str, Enum):
    """Scheduler/provider job state machine (docs/06)."""

    queued = "queued"
    admitted = "admitted"
    submitted = "submitted"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    canceled = "canceled"
    retrying = "retrying"
    deferred = "deferred"


# Frameworks that imply a GPU device when imported by the entrypoint.
GPU_FRAMEWORKS: frozenset[str] = frozenset(
    {
        "torch",
        "pytorch",
        "tensorflow",
        "keras",
        "jax",
        "flax",
        "cupy",
        "cudf",
        "cuml",
        "cugraph",
        "tensorrt",
        "triton",
        "deepspeed",
        "transformers",
        "accelerate",
        "vllm",
    }
)

# CPU-first frameworks (their presence supports a CPU plan / sharpens memory factor).
CPU_FRAMEWORKS: frozenset[str] = frozenset(
    {
        "pandas",
        "numpy",
        "polars",
        "vectorbt",
        "backtrader",
        "nautilus_trader",
        "cvxpy",
        "scipy",
        "numba",
        "pyarrow",
        "sklearn",
        "scikit_learn",
        "statsmodels",
        "mosek",
        "osqp",
    }
)

# Tree-boosting libraries: CPU-first (multithreaded), GPU only on explicit opt-in.
TREE_FRAMEWORKS: frozenset[str] = frozenset(
    {"xgboost", "lightgbm", "catboost"}
)
