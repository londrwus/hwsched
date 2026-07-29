/**
 * Standalone sample data — the offline fallback used when the backend can't be
 * reached. It mirrors the backend's own sample dataset (3 Modal workspaces of
 * quant workloads) so the dashboard looks identical whether or not the API is up.
 */
import type {
  AccountSummary,
  Health,
  JobView,
  RunView,
  SchedulesResponse,
  Summary,
} from "./types";

const now = Date.now();
const iso = (msAgo: number) => new Date(now - msAgo).toISOString();
const isoIn = (msAhead: number) => new Date(now + msAhead).toISOString();
const MIN = 60_000;
const HR = 3_600_000;
const DAY = 86_400_000;

export const MOCK_HEALTH: Health = {
  mode: "sample",
  accounts: [
    { id: "starter", name: "Starter", plan: "Starter $30" },
    { id: "research", name: "Research Fund", plan: "Starter $30" },
    { id: "prod", name: "Prod Signals", plan: "Starter $30" },
  ],
  generated_at: new Date(now).toISOString(),
};

export const MOCK_ACCOUNTS: AccountSummary[] = [
  {
    id: "starter", name: "Starter", plan: "Starter $30", color: "#7C8695",
    monthly_budget_usd: 30, spent_usd: 12.4, committed_usd: 0.7, remaining_usd: 13.9,
    used_fraction: 0.437, active_jobs: 2, queued_jobs: 2,
  },
  {
    id: "research", name: "Research Fund", plan: "Starter $30", color: "#2E7D57",
    monthly_budget_usd: 30, spent_usd: 22.9, committed_usd: 2.4, remaining_usd: 1.7,
    used_fraction: 0.843, active_jobs: 2, queued_jobs: 1,
  },
  {
    id: "prod", name: "Prod Signals", plan: "Starter $30", color: "#D98A15",
    monthly_budget_usd: 30, spent_usd: 27.6, committed_usd: 1.0, remaining_usd: -1.6,
    used_fraction: 0.953, active_jobs: 1, queued_jobs: 1,
  },
];

export const MOCK_SUMMARY: Summary = {
  monthly_budget_usd: 90, spent_usd: 62.9, committed_usd: 4.1, remaining_usd: 14.0,
  used_fraction: 0.7444, reserve_usd: 9, active_jobs: 5, queued_jobs: 4,
  succeeded_jobs: 9, failed_jobs: 5, gpu_used: 2, gpu_cap: 30,
  containers_used: 24, containers_cap: 300, runs_this_month: 14, success_rate: 0.6429,
  spend_by_account: [
    { account_id: "starter", account_name: "Starter", spent_usd: 12.4, budget_usd: 30 },
    { account_id: "research", account_name: "Research Fund", spent_usd: 22.9, budget_usd: 30 },
    { account_id: "prod", account_name: "Prod Signals", spent_usd: 27.6, budget_usd: 30 },
  ],
  alerts: [
    "[Research Fund] BUDGET ALERT: past 80% of the monthly budget (84% used, $1.70 left)",
    "[Prod Signals] BUDGET ALERT: past 95% of the monthly budget (96% used, $-1.60 left) -- conservative mode (min_cost, no GPU/LLM upgrades)",
  ],
};

function job(p: Partial<JobView> & Pick<JobView, "id" | "name" | "state">): JobView {
  return {
    account_id: "starter", account_name: "Starter", workload: "generic",
    framework: null, entrypoint: "app:main", module: "app", function: "main",
    device: "cpu", gpu_type: null, gpu_count: 0, cpu_cores: 2, memory_gib: 4,
    n_workers: 1, n_tasks: 1, waves: 1, priority: 0, est_cost_usd: null,
    actual_cost_usd: null, data_size_gb: 0, data_source: null, deadline_s: null,
    preemptible: true, enqueued_at: iso(20 * MIN), updated_at: iso(2 * MIN),
    duration_s: null, message: null, rationale: [], ...p,
  };
}

export const MOCK_JOBS: JobView[] = [
  job({
    id: "j-prod-obx", name: "orderbook-transformer", account_id: "prod", account_name: "Prod Signals",
    workload: "ml_train_dnn", framework: "pytorch", entrypoint: "models.ob_transformer:train",
    module: "models.ob_transformer", function: "train", state: "running", device: "gpu",
    gpu_type: "L4", gpu_count: 1, cpu_cores: 8, memory_gib: 16, n_workers: 1, n_tasks: 1,
    priority: 3, est_cost_usd: 3.8, actual_cost_usd: 2.14, data_size_gb: 8,
    data_source: "volume://features/ob_l2", duration_s: 724,
    rationale: ["ml_train_dnn + pytorch => GPU", "bf16 halves VRAM => L4 fits the model"],
  }),
  job({
    id: "j-start-sma", name: "sma-crossover-sweep", account_id: "starter", account_name: "Starter",
    workload: "param_sweep", framework: "vectorbt", entrypoint: "strategies.sma:run",
    module: "strategies.sma", function: "run", state: "running", device: "cpu", cpu_cores: 8,
    memory_gib: 4, n_workers: 8, n_tasks: 18, priority: 0, est_cost_usd: 0.4, actual_cost_usd: 0.18,
    data_size_gb: 2, data_source: "volume://market-data/ohlcv", duration_s: 198,
    rationale: ["param_sweep of 18 tasks => .map fan-out", "vectorbt is CPU-first"],
  }),
  job({
    id: "j-prod-ofx", name: "orderflow-features", account_id: "prod", account_name: "Prod Signals",
    workload: "feature_eng", framework: "polars", entrypoint: "features.build:make",
    module: "features.build", function: "make", state: "retrying", device: "cpu", cpu_cores: 16,
    memory_gib: 40, n_workers: 1, n_tasks: 1, priority: 2, est_cost_usd: 0.55, actual_cost_usd: 0.33,
    data_size_gb: 12, data_source: "volume://pipeline/features", duration_s: 90,
    message: "OOM at 16GiB, attempt 2 / 3 (memory-escalation ladder)",
    rationale: ["OOM classified => escalate memory 16 -> 40 GiB, then retry"],
  }),
  job({
    id: "j-res-mc", name: "var-montecarlo", account_id: "research", account_name: "Research Fund",
    workload: "monte_carlo", framework: "numpy", entrypoint: "sims.montecarlo:run",
    module: "sims.montecarlo", function: "run", state: "queued", device: "cpu", cpu_cores: 4,
    memory_gib: 2, n_workers: 16, n_tasks: 500, priority: 5, est_cost_usd: 0.62,
    data_size_gb: 3, data_source: "s3://risk/scenarios", enqueued_at: iso(6 * MIN),
    rationale: ["500 MC paths => 16 workers within container cap"],
  }),
  job({
    id: "j-res-factor", name: "factor-model-train", account_id: "research", account_name: "Research Fund",
    workload: "ml_train_dnn", framework: "pytorch", entrypoint: "models.factor:fit",
    module: "models.factor", function: "fit", state: "running", device: "gpu", gpu_type: "A10",
    gpu_count: 1, cpu_cores: 8, memory_gib: 24, n_workers: 1, n_tasks: 1, priority: 4,
    est_cost_usd: 5.6, actual_cost_usd: 4.9, data_size_gb: 20,
    data_source: "volume://features/factors", duration_s: 1491,
    rationale: ["fp16 keeps VRAM in A10 range"],
  }),
  job({
    id: "j-start-etl", name: "nightly-etl-fetch", account_id: "starter", account_name: "Starter",
    workload: "etl", framework: "pyarrow", entrypoint: "data.fetch:pull", module: "data.fetch",
    function: "pull", state: "queued", device: "cpu", cpu_cores: 2, memory_gib: 2, n_workers: 1,
    n_tasks: 1, priority: 0, est_cost_usd: 0.08, data_size_gb: 5, data_source: "local://raw/ticks",
    enqueued_at: iso(42 * MIN),
    rationale: ["etl on 5GB single container; aging bump prevents starvation"],
  }),
  job({
    id: "j-prod-rep", name: "daily-report", account_id: "prod", account_name: "Prod Signals",
    workload: "generic", framework: "pandas", entrypoint: "reports.summary:build",
    module: "reports.summary", function: "build", state: "succeeded", device: "cpu", cpu_cores: 2,
    memory_gib: 1, n_workers: 1, n_tasks: 1, priority: 1, est_cost_usd: 0.05, actual_cost_usd: 0.04,
    data_size_gb: 0.2, data_source: "volume://pipeline/report", duration_s: 482,
    updated_at: iso(9 * MIN),
    rationale: ["tiny CPU aggregation"],
  }),
];

export const MOCK_RUNS: RunView[] = [
  {
    id: "r-1", account_id: "research", account_name: "Research Fund", name: "alpha-lstm",
    workload: "ml_train_dnn", device: "gpu", gpu_type: "T4", outcome: "failed",
    actual_cost_usd: 0.12, duration_s: 300, n_tasks: 1, n_failed_tasks: 1, peak_mem_mib: 9800,
    gpu_util: 0.6, cpu_util: 0.45, finished_at: iso(3 * HR), created_at: iso(3 * HR + 5 * MIN),
    error_class: "preemption", error_message: "spot instance preempted at epoch 4/20",
  },
  {
    id: "r-2", account_id: "starter", account_name: "Starter", name: "sma-crossover-sweep",
    workload: "param_sweep", device: "cpu", gpu_type: null, outcome: "succeeded",
    actual_cost_usd: 0.17, duration_s: 214, n_tasks: 18, n_failed_tasks: 0, peak_mem_mib: 3600,
    gpu_util: null, cpu_util: 0.88, finished_at: iso(5 * HR), created_at: iso(5 * HR + 4 * MIN),
    error_class: "none", error_message: null,
  },
  {
    id: "r-3", account_id: "prod", account_name: "Prod Signals", name: "eod-pnl-report",
    workload: "generic", device: "cpu", gpu_type: null, outcome: "succeeded", actual_cost_usd: 0.03,
    duration_s: 121, n_tasks: 1, n_failed_tasks: 0, peak_mem_mib: 900, gpu_util: null, cpu_util: 0.4,
    finished_at: iso(9 * HR), created_at: iso(9 * HR + 2 * MIN), error_class: "none", error_message: null,
  },
  {
    id: "r-4", account_id: "research", account_name: "Research Fund", name: "walkfwd-bt",
    workload: "walk_forward", device: "cpu", gpu_type: null, outcome: "partial", actual_cost_usd: 0.44,
    duration_s: 640, n_tasks: 24, n_failed_tasks: 2, peak_mem_mib: 5100, gpu_util: null, cpu_util: 0.79,
    finished_at: iso(12 * HR), created_at: iso(12 * HR + 11 * MIN), error_class: "deterministic",
    error_message: "2 folds raised ValueError (non-retryable)",
  },
];

export const MOCK_SCHEDULES: SchedulesResponse = {
  schedules: [
    {
      id: "s-1", account_id: "starter", account_name: "Starter", name: "daily-strategy-research",
      expr: "0 6 * * *", timezone: "UTC", next_run: isoIn(3 * HR + 12 * MIN), last_run: iso(20 * HR),
      catchup: "skip", enabled: true, is_pipeline: true, workload: "",
    },
    {
      id: "s-2", account_id: "prod", account_name: "Prod Signals", name: "intraday-sweep",
      expr: "*/30 * * * *", timezone: "UTC", next_run: isoIn(14 * MIN), last_run: iso(16 * MIN),
      catchup: "skip", enabled: true, is_pipeline: false, workload: "param_sweep",
    },
    {
      id: "s-3", account_id: "research", account_name: "Research Fund", name: "weekly-retrain",
      expr: "0 2 * * 1", timezone: "UTC", next_run: isoIn(2 * DAY + 13 * HR), last_run: iso(5 * DAY),
      catchup: "run_once", enabled: true, is_pipeline: false, workload: "ml_train_dnn",
    },
    {
      id: "s-4", account_id: "prod", account_name: "Prod Signals", name: "eod-pnl-report",
      expr: "0 22 * * 1-5", timezone: "UTC", next_run: isoIn(9 * HR + 30 * MIN), last_run: iso(15 * HR),
      catchup: "skip", enabled: true, is_pipeline: false, workload: "generic",
    },
  ],
  native_crons: { used: 2, cap: 5 },
};
