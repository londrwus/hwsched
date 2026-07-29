"""Rich, realistic sample data so the dashboard never looks empty.

Builds three accounts of authentic quant/trading content -- ``Starter`` (personal),
``Research Fund`` and ``Prod Signals`` -- as *real* hwsched model instances (JobSpec,
ResourcePlan, QueueEntry, RunRecord, Schedule, LedgerState). Because these are the same
objects the live store returns, the flatten/aggregate helpers in ``data.py`` treat
sample and live data identically.

Selected when ``HWSCHED_DASH_SAMPLE=1`` or when every resolved live store is empty.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from dashboard.backend.accounts import Account
from dashboard.backend.data import AccountData
from hwsched.spec.enums import (
    CatchupPolicy,
    Device,
    ErrorClass,
    JobState,
    Outcome,
    Precision,
    WorkloadType,
)
from hwsched.spec.job import DataHints, JobSpec, PipelineSpec
from hwsched.spec.plan import ResourcePlan
from hwsched.spec.queue import QueueEntry
from hwsched.spec.schedule import Schedule
from hwsched.spec.telemetry import RunRecord
from hwsched.store import LedgerState, current_billing_window

_NOW = datetime.now(UTC)


def _ago(**kw: float) -> str:
    return (_NOW - timedelta(**kw)).isoformat()


def _ahead(**kw: float) -> str:
    return (_NOW + timedelta(**kw)).isoformat()


# --------------------------------------------------------------------------- #
# tiny builders
# --------------------------------------------------------------------------- #
def _job(
    name: str,
    entrypoint: str,
    workload: str,
    framework: str | None,
    *,
    params: dict | None = None,
    n_tasks: int | None = None,
    data_gb: float = 0.0,
    data_source: str | None = None,
    priority: int = 0,
    deadline: int | None = None,
    precision: str = "auto",
) -> JobSpec:
    fields: dict = {
        "name": name,
        "entrypoint": entrypoint,
        "workload": WorkloadType(workload),
        "framework": framework,
        "priority": priority,
        "precision": Precision(precision),
    }
    if params:
        fields["params"] = params
    if n_tasks is not None:
        fields["n_tasks"] = n_tasks
    if deadline is not None:
        fields["deadline"] = deadline
    data: dict = {}
    if data_gb:
        data["size_gb"] = data_gb
    if data_source:
        data["source"] = data_source
    if data:
        fields["data"] = DataHints(**data)
    return JobSpec(**fields)


def _plan(
    *,
    device: str = "cpu",
    gpu_type: str | None = None,
    gpu_count: int = 0,
    cpu_cores: float = 1.0,
    memory_mib: int = 2048,
    n_workers: int = 1,
    chunk_size: int = 1,
    max_containers: int = 1,
    n_tasks: int = 1,
    waves: int = 1,
    timeout_s: int = 300,
    est_cost: float | None = None,
    est_dur: float | None = None,
    confidence: float = 0.7,
    rationale: list[str] | None = None,
    preemptible: bool = True,
) -> ResourcePlan:
    return ResourcePlan(
        device=Device(device),
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        cpu_cores=cpu_cores,
        memory_mib=memory_mib,
        n_workers=n_workers,
        chunk_size=chunk_size,
        max_containers=max_containers,
        n_tasks=n_tasks,
        waves=waves,
        timeout_s=timeout_s,
        est_cost_usd=est_cost,
        est_duration_s=est_dur,
        confidence=confidence,
        rationale=rationale or [],
        preemptible=preemptible,
    )


def _entry(
    spec: JobSpec,
    plan: ResourcePlan | None,
    state: str,
    *,
    enqueued: str,
    updated: str,
    priority: int | None = None,
    deadline_s: int | None = None,
    run_id: str | None = None,
    est_high: float | None = None,
    message: str | None = None,
    last_error: str | None = None,
    attempts: int = 0,
) -> QueueEntry:
    return QueueEntry(
        spec=spec,
        state=JobState(state),
        priority=priority if priority is not None else spec.priority,
        deadline_s=deadline_s if deadline_s is not None else spec.deadline,
        enqueued_at=enqueued,
        updated_at=updated,
        attempts=attempts,
        plan=plan,
        run_id=run_id,
        est_cost_high=est_high,
        message=message,
        last_error=last_error,
    )


def _run(
    run_id: str,
    name: str,
    signature: str,
    plan: ResourcePlan | None,
    *,
    outcome: str = "succeeded",
    actual_cost: float | None = None,
    duration: float | None = None,
    peak_mem: float | None = None,
    cpu_util: float | None = 0.6,
    gpu_util: float | None = None,
    n_tasks: int = 1,
    n_failed: int = 0,
    error_class: str = "none",
    error_message: str | None = None,
    created: str | None = None,
    finished: str | None = None,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        name=name,
        signature=signature,
        provider="modal",
        plan=plan,
        peak_mem_mib=peak_mem,
        cpu_util=cpu_util,
        gpu_util=gpu_util,
        duration_s=duration,
        actual_cost_usd=actual_cost,
        n_tasks=n_tasks,
        n_failed_tasks=n_failed,
        outcome=Outcome(outcome),
        error_class=ErrorClass(error_class),
        error_message=error_message,
        created_at=created or _ago(hours=1),
        finished_at=finished,
    )


def _schedule(
    spec: JobSpec | PipelineSpec,
    expr: str,
    *,
    next_run: str,
    last_run: str | None = None,
    catchup: str = "skip",
    timezone: str = "UTC",
    enabled: bool = True,
    runs_count: int = 0,
) -> Schedule:
    return Schedule(
        spec=spec,
        expr=expr,
        timezone=timezone,
        catchup=CatchupPolicy(catchup),
        enabled=enabled,
        last_run=last_run,
        next_run=next_run,
        runs_count=runs_count,
    )


# --------------------------------------------------------------------------- #
# account: Starter (personal)
# --------------------------------------------------------------------------- #
def _starter() -> AccountData:
    account = Account(
        id="starter", name="Starter", plan="Starter $30",
        monthly_budget_usd=30.0, color="#22d3ee",
    )
    ledger = LedgerState(
        window=current_billing_window(), monthly_budget_usd=30.0, reserve_usd=3.0,
        spent_this_month=12.40, committed=1.10,
    )

    sma = _job(
        "sma-sweep", "strategies.sma:run", "param_sweep", "vectorbt",
        params={"fast": [5, 10, 20], "slow": [50, 100, 200], "symbol": ["ES", "NQ"]},
        data_gb=0.8, data_source="s3://mkt-data/ohlcv", priority=5, deadline=3600,
    )
    sma_plan = _plan(
        device="cpu", cpu_cores=2.0, memory_mib=4096, n_workers=8, chunk_size=3,
        max_containers=8, n_tasks=18, timeout_s=240, est_cost=0.42, est_dur=180,
        confidence=0.82,
        rationale=[
            "param_sweep over vectorbt fans out cleanly on CPU; no GPU framework detected",
            "8 workers keep each container near the 60s target (18 tasks / chunk 3)",
        ],
    )
    mc = _job(
        "mc-var", "sims.montecarlo:run", "monte_carlo", "numpy",
        n_tasks=500, priority=3,
    )
    mc_plan = _plan(
        device="cpu", cpu_cores=4.0, memory_mib=2048, n_workers=10, chunk_size=50,
        max_containers=10, n_tasks=500, timeout_s=300, est_cost=0.28, est_dur=220,
        confidence=0.74,
        rationale=["monte_carlo is embarrassingly parallel; capped at the 10-worker free-tier GPU-free pool"],
    )
    report = _job("eod-report", "reports.summary:build", "generic", "pandas", priority=2)
    report_plan = _plan(
        device="cpu", cpu_cores=1.0, memory_mib=2048, n_tasks=1, timeout_s=120,
        est_cost=0.03, est_dur=40, confidence=0.6,
        rationale=["generic single-task report -> smallest CPU container"],
    )
    etl = _job(
        "ingest-ohlcv", "data.fetch:pull", "etl", "polars",
        n_tasks=12, data_gb=2.5, data_source="s3://mkt-data/raw",
    )
    etl_plan = _plan(
        device="cpu", cpu_cores=2.0, memory_mib=8192, n_workers=6, chunk_size=2,
        max_containers=6, n_tasks=12, timeout_s=300, est_cost=0.11, est_dur=90,
        confidence=0.7,
        rationale=["etl on 2.5GB -> 8GiB CPU containers; polars streams within memory"],
    )

    queue = [
        _entry(sma, sma_plan, "running", enqueued=_ago(minutes=14), updated=_ago(minutes=3),
               est_high=0.55),
        _entry(etl, etl_plan, "running", enqueued=_ago(minutes=9), updated=_ago(minutes=1),
               est_high=0.15),
        _entry(mc, mc_plan, "queued", enqueued=_ago(minutes=6), updated=_ago(minutes=6),
               est_high=0.36),
        _entry(report, report_plan, "succeeded", enqueued=_ago(hours=2),
               updated=_ago(hours=1, minutes=58), run_id="run-starter-report-1", est_high=0.05),
    ]

    runs = [
        _run("run-starter-report-1", "eod-report", "eod-report|generic|pandas|0.0",
             report_plan, outcome="succeeded", actual_cost=0.028, duration=38,
             peak_mem=1400, cpu_util=0.55, n_tasks=1,
             created=_ago(hours=2), finished=_ago(hours=1, minutes=58)),
        _run("run-starter-sma-1", "sma-sweep", "sma-sweep|param_sweep|vectorbt|0.8",
             sma_plan, outcome="succeeded", actual_cost=0.39, duration=172,
             peak_mem=3600, cpu_util=0.72, n_tasks=18,
             created=_ago(hours=5), finished=_ago(hours=4, minutes=57)),
        _run("run-starter-mc-1", "mc-var", "mc-var|monte_carlo|numpy|0.0",
             mc_plan, outcome="partial", actual_cost=0.26, duration=210,
             cpu_util=0.68, n_tasks=500, n_failed=3,
             created=_ago(hours=8), finished=_ago(hours=7, minutes=56)),
        _run("run-starter-etl-1", "ingest-ohlcv", "ingest-ohlcv|etl|polars|2.5",
             etl_plan, outcome="succeeded", actual_cost=0.10, duration=84,
             peak_mem=6800, cpu_util=0.61, n_tasks=12,
             created=_ago(hours=9), finished=_ago(hours=8, minutes=58)),
        _run("run-starter-sma-oom", "sma-sweep", "sma-sweep|param_sweep|vectorbt|0.8",
             sma_plan, outcome="failed", actual_cost=0.05, duration=21,
             peak_mem=4210, cpu_util=0.4, n_tasks=18, n_failed=18,
             error_class="oom",
             error_message="worker exceeded 4096 MiB (peak 4210 MiB); escalate memory",
             created=_ago(days=1, hours=2), finished=_ago(days=1, hours=1, minutes=59)),
    ]

    morning = PipelineSpec(
        name="morning-refresh", schedule="0 6 * * *",
        jobs=[
            _job("ingest-ohlcv", "data.fetch:pull", "etl", "polars", n_tasks=12,
                 data_gb=2.5, data_source="s3://mkt-data/raw"),
            _job("sma-sweep", "strategies.sma:run", "param_sweep", "vectorbt",
                 params={"fast": [5, 10, 20], "slow": [50, 100, 200], "symbol": ["ES", "NQ"]}),
        ],
    )
    schedules = [
        _schedule(morning, "0 6 * * *", next_run=_ahead(hours=8),
                  last_run=_ago(hours=16), runs_count=42),
        _schedule(sma, "6h", next_run=_ahead(hours=3), last_run=_ago(hours=3),
                  runs_count=120),
    ]

    return AccountData(
        account=account, ledger=ledger, queue=queue, runs=runs, schedules=schedules,
        native_crons_used=1,
    )


# --------------------------------------------------------------------------- #
# account: Research Fund
# --------------------------------------------------------------------------- #
def _research() -> AccountData:
    account = Account(
        id="research", name="Research Fund", plan="Starter $30",
        monthly_budget_usd=30.0, color="#a78bfa",
    )
    ledger = LedgerState(
        window=current_billing_window(), monthly_budget_usd=30.0, reserve_usd=3.0,
        spent_this_month=22.90, committed=1.80,
    )

    ob = _job(
        "ob-transformer", "models.ob_transformer:train", "ml_train_dnn", "pytorch",
        n_tasks=1, data_gb=6.0, data_source="volume://datasets/ob", priority=8,
        deadline=7200, precision="bf16",
    )
    ob_plan = _plan(
        device="gpu", gpu_type="L4", gpu_count=1, cpu_cores=4.0, memory_mib=16384,
        n_workers=1, n_tasks=1, timeout_s=5400, est_cost=2.10, est_dur=4200,
        confidence=0.68, preemptible=False,
        rationale=[
            "pytorch + ml_train_dnn -> GPU device",
            "bf16 order-book transformer fits L4 24GB: cheapest GPU that holds model+batch",
            "single-GPU: multi-GPU sync overhead not worth 2x L4 at this model size",
        ],
    )
    feat = _job(
        "feature-matrix", "features.build:make", "feature_eng", "polars",
        n_tasks=24, data_gb=12.0, data_source="s3://research/features", priority=4,
    )
    feat_plan = _plan(
        device="cpu", cpu_cores=8.0, memory_mib=32768, n_workers=4, chunk_size=6,
        max_containers=4, n_tasks=24, timeout_s=900, est_cost=0.66, est_dur=540,
        confidence=0.72,
        rationale=[
            "feature_eng over 12GB -> big-memory CPU (32GiB); polars is CPU-first",
            "4 wide workers keep peak memory under the container limit",
        ],
    )
    stress = _job("stress-mc", "sims.montecarlo:run", "monte_carlo", "numpy", n_tasks=1000)
    stress_plan = _plan(
        device="cpu", cpu_cores=4.0, memory_mib=4096, n_workers=10, chunk_size=100,
        max_containers=10, n_tasks=1000, timeout_s=600, est_cost=0.90, est_dur=480,
        confidence=0.65,
        rationale=["1000-path stress test capped at 10 workers (free-tier); chunked x100"],
    )
    alpha = _job(
        "alpha-lstm", "models.alpha_lstm:train", "ml_train_dnn", "pytorch",
        n_tasks=1, data_gb=3.0, precision="fp16", priority=6,
    )
    alpha_plan = _plan(
        device="gpu", gpu_type="T4", gpu_count=1, cpu_cores=4.0, memory_mib=12288,
        n_workers=1, n_tasks=1, timeout_s=3600, est_cost=0.85, est_dur=2600,
        confidence=0.6,
        rationale=["small LSTM fits T4 16GB at fp16: cheapest GPU on the ladder"],
    )

    queue = [
        _entry(ob, ob_plan, "running", enqueued=_ago(hours=1, minutes=10),
               updated=_ago(minutes=4), est_high=2.60),
        _entry(alpha, alpha_plan, "retrying", enqueued=_ago(minutes=40),
               updated=_ago(minutes=2), attempts=1, est_high=1.10,
               last_error="instance preempted mid-epoch; re-queued (transient/preemption)"),
        _entry(feat, feat_plan, "queued", enqueued=_ago(minutes=18),
               updated=_ago(minutes=18), est_high=0.85),
        _entry(stress, stress_plan, "failed", enqueued=_ago(hours=3),
               updated=_ago(hours=2, minutes=40), run_id="run-research-mc-fail",
               est_high=1.15, message="3 of 1000 tasks failed after per-task retries"),
    ]

    runs = [
        _run("run-research-ob-1", "ob-transformer", "ob-transformer|ml_train_dnn|pytorch|6.0",
             ob_plan, outcome="succeeded", actual_cost=1.98, duration=4050,
             peak_mem=15200, cpu_util=0.40, gpu_util=0.82, n_tasks=1,
             created=_ago(days=1, hours=6), finished=_ago(days=1, hours=4, minutes=52)),
        _run("run-research-mc-fail", "stress-mc", "stress-mc|monte_carlo|numpy|0.0",
             stress_plan, outcome="partial", actual_cost=0.88, duration=470,
             cpu_util=0.70, n_tasks=1000, n_failed=3, error_class="none",
             created=_ago(hours=3), finished=_ago(hours=2, minutes=40)),
        _run("run-research-alpha-1", "alpha-lstm", "alpha-lstm|ml_train_dnn|pytorch|3.0",
             alpha_plan, outcome="failed", actual_cost=0.12, duration=300,
             peak_mem=9800, cpu_util=0.45, gpu_util=0.60, n_tasks=1, n_failed=1,
             error_class="preemption",
             error_message="spot instance preempted at epoch 4/20",
             created=_ago(hours=6), finished=_ago(hours=5, minutes=55)),
        _run("run-research-feat-1", "feature-matrix", "feature-matrix|feature_eng|polars|12.0",
             feat_plan, outcome="succeeded", actual_cost=0.63, duration=520,
             peak_mem=30800, cpu_util=0.85, n_tasks=24,
             created=_ago(hours=10), finished=_ago(hours=9, minutes=51)),
    ]

    nightly = PipelineSpec(
        name="nightly-train", schedule="0 2 * * *",
        jobs=[
            _job("feature-matrix", "features.build:make", "feature_eng", "polars",
                 n_tasks=24, data_gb=12.0, data_source="s3://research/features"),
            _job("ob-transformer", "models.ob_transformer:train", "ml_train_dnn",
                 "pytorch", n_tasks=1, data_gb=6.0, data_source="volume://datasets/ob",
                 precision="bf16"),
        ],
    )
    schedules = [
        _schedule(nightly, "0 2 * * *", next_run=_ahead(hours=13),
                  last_run=_ago(hours=11), catchup="run_once", runs_count=30),
    ]

    return AccountData(
        account=account, ledger=ledger, queue=queue, runs=runs, schedules=schedules,
        native_crons_used=0,
    )


# --------------------------------------------------------------------------- #
# account: Prod Signals (near cap -> conservative-mode alerts)
# --------------------------------------------------------------------------- #
def _prod() -> AccountData:
    account = Account(
        id="prod", name="Prod Signals", plan="Starter $30",
        monthly_budget_usd=30.0, color="#f472b6",
    )
    ledger = LedgerState(
        window=current_billing_window(), monthly_budget_usd=30.0, reserve_usd=3.0,
        spent_this_month=27.60, committed=1.20,
    )

    ingest = _job(
        "signals-ingest", "data.fetch:pull", "etl", "polars",
        n_tasks=20, data_gb=4.0, data_source="s3://prod/marketdata", priority=7,
    )
    ingest_plan = _plan(
        device="cpu", cpu_cores=2.0, memory_mib=8192, n_workers=8, chunk_size=3,
        max_containers=8, n_tasks=20, timeout_s=300, est_cost=0.18, est_dur=120,
        confidence=0.75,
        rationale=["prod etl on 4GB -> 8 CPU workers x 8GiB; polars streaming"],
    )
    momentum = _job(
        "momentum-sweep", "strategies.momentum:run", "param_sweep", "vectorbt",
        params={"lookback": [10, 20, 40, 60], "vol_target": [0.1, 0.15, 0.2]},
        priority=6,
    )
    momentum_plan = _plan(
        device="cpu", cpu_cores=2.0, memory_mib=4096, n_workers=6, chunk_size=2,
        max_containers=6, n_tasks=12, timeout_s=240, est_cost=0.31, est_dur=150,
        confidence=0.80,
        rationale=["12-cell momentum grid on CPU; 6 workers hit the 60s container target"],
    )
    obp = _job(
        "ob-transformer-prod", "models.ob_transformer:train", "ml_train_dnn", "pytorch",
        n_tasks=1, data_gb=8.0, data_source="volume://prod/ob", priority=9,
        deadline=5400, precision="bf16",
    )
    obp_plan = _plan(
        device="gpu", gpu_type="A10", gpu_count=1, cpu_cores=6.0, memory_mib=24576,
        n_workers=1, n_tasks=1, timeout_s=5400, est_cost=3.10, est_dur=3600,
        confidence=0.66, preemptible=False,
        rationale=[
            "A10 24GB: L4 too slow for the 90-min deadline; A100 exceeds the cost-delta cap",
            "guaranteed (non-preemptible) execution -> 3x base rate, still under per-job max",
        ],
    )
    prod_report = _job("prod-eod", "reports.summary:build", "generic", "pandas", priority=2)
    prod_report_plan = _plan(
        device="cpu", cpu_cores=1.0, memory_mib=2048, n_tasks=1, timeout_s=120,
        est_cost=0.03, est_dur=42, confidence=0.6,
        rationale=["generic single-task report -> smallest CPU container"],
    )

    queue = [
        _entry(obp, obp_plan, "running", enqueued=_ago(minutes=52),
               updated=_ago(minutes=5), est_high=3.80),
        _entry(ingest, ingest_plan, "running", enqueued=_ago(minutes=7),
               updated=_ago(minutes=1), est_high=0.24),
        _entry(momentum, momentum_plan, "deferred", enqueued=_ago(minutes=20),
               updated=_ago(minutes=4), est_high=0.40,
               message="held: workspace at 96% of budget -> conservative mode (defer low-priority)"),
        _entry(prod_report, prod_report_plan, "succeeded", enqueued=_ago(hours=3),
               updated=_ago(hours=2, minutes=57), run_id="run-prod-report-1", est_high=0.05),
    ]

    runs = [
        _run("run-prod-report-1", "prod-eod", "prod-eod|generic|pandas|0.0",
             prod_report_plan, outcome="succeeded", actual_cost=0.031, duration=42,
             peak_mem=1500, cpu_util=0.5, n_tasks=1,
             created=_ago(hours=3), finished=_ago(hours=2, minutes=57)),
        _run("run-prod-ob-1", "ob-transformer-prod", "ob-transformer-prod|ml_train_dnn|pytorch|8.0",
             obp_plan, outcome="succeeded", actual_cost=2.95, duration=3520,
             peak_mem=22800, cpu_util=0.45, gpu_util=0.88, n_tasks=1,
             created=_ago(days=1, hours=3), finished=_ago(days=1, hours=2, minutes=1)),
        _run("run-prod-ob-a100", "ob-transformer-prod", "ob-transformer-prod|ml_train_dnn|pytorch|8.0",
             _plan(device="gpu", gpu_type="A100-40GB", gpu_count=1, cpu_cores=6.0,
                   memory_mib=40960, n_tasks=1, timeout_s=5400, est_cost=4.60,
                   est_dur=1900, confidence=0.7, preemptible=False),
             outcome="succeeded", actual_cost=4.60, duration=1900,
             peak_mem=36400, cpu_util=0.5, gpu_util=0.90, n_tasks=1,
             created=_ago(days=2, hours=5), finished=_ago(days=2, hours=4, minutes=28)),
        _run("run-prod-etl-1", "signals-ingest", "signals-ingest|etl|polars|4.0",
             ingest_plan, outcome="succeeded", actual_cost=0.17, duration=115,
             peak_mem=7200, cpu_util=0.63, n_tasks=20,
             created=_ago(hours=4), finished=_ago(hours=3, minutes=58)),
        _run("run-prod-momentum-fail", "momentum-sweep", "momentum-sweep|param_sweep|vectorbt|0.0",
             momentum_plan, outcome="failed", actual_cost=0.02, duration=15,
             cpu_util=0.3, n_tasks=12, n_failed=12, error_class="deterministic",
             error_message="KeyError: 'close' in strategies.momentum:run (line 88)",
             created=_ago(hours=7), finished=_ago(hours=6, minutes=59)),
    ]

    schedules = [
        _schedule(ingest, "0 * * * *", next_run=_ahead(minutes=48),
                  last_run=_ago(minutes=12), runs_count=512),
        _schedule(prod_report, "30 21 * * 1-5", next_run=_ahead(hours=6),
                  last_run=_ago(hours=18), runs_count=64),
    ]

    return AccountData(
        account=account, ledger=ledger, queue=queue, runs=runs, schedules=schedules,
        native_crons_used=2,
    )


def build_sample_accounts() -> list[AccountData]:
    """The three sample accounts, most-active first."""
    return [_starter(), _research(), _prod()]
