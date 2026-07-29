/**
 * TypeScript mirror of the read-only FastAPI backend (dashboard/backend).
 * Field names/types match the server's Pydantic response models 1:1 so the
 * same code renders both live and sample data.
 */

export type DataMode = "sample" | "live";

export type JobState =
  | "queued"
  | "admitted"
  | "submitted"
  | "running"
  | "succeeded"
  | "failed"
  | "canceled"
  | "retrying"
  | "deferred";

export type Device = "cpu" | "gpu";

/** "finished" = a Modal app we saw stop, whose success/failure Modal does not report. */
export type Outcome = "succeeded" | "failed" | "canceled" | "partial" | "finished";

export interface HealthAccount {
  id: string;
  name: string;
  plan: string;
}

export type DataSource = "modal" | "hwsched" | "sample";

export interface Health {
  mode: DataMode;
  source?: DataSource;
  accounts: HealthAccount[];
  generated_at: string;
}

export interface AccountSummary {
  id: string;
  name: string;
  plan: string;
  color: string | null;
  monthly_budget_usd: number;
  spent_usd: number;
  committed_usd: number;
  remaining_usd: number;
  used_fraction: number;
  active_jobs: number;
  queued_jobs: number;
  workspace?: string | null;
  running_tasks?: number;
  ok?: boolean;
}

export interface SpendByAccount {
  account_id: string;
  account_name: string;
  spent_usd: number;
  budget_usd: number;
}

export interface SpendPoint {
  date: string;
  usd: number;
}

export interface ResourceSpend {
  resource: string;
  usd: number;
}

export interface AppSpend {
  app_id: string;
  name: string;
  environment: string;
  device: Device;
  usd: number;
}

export interface SpendResponse {
  window: string;
  total_usd: number;
  series: SpendPoint[];
  by_resource: ResourceSpend[];
  by_app: AppSpend[];
}

export interface Summary {
  monthly_budget_usd: number;
  spent_usd: number;
  committed_usd: number;
  remaining_usd: number;
  used_fraction: number;
  reserve_usd: number;
  active_jobs: number;
  queued_jobs: number;
  succeeded_jobs: number;
  failed_jobs: number;
  gpu_used: number;
  gpu_cap: number;
  containers_used: number;
  containers_cap: number;
  runs_this_month: number;
  success_rate: number;
  spend_by_account: SpendByAccount[];
  alerts: string[];
  data_source?: DataSource;
  spend_series?: SpendPoint[];
  spend_by_resource?: ResourceSpend[];
}

export interface JobView {
  id: string;
  account_id: string;
  account_name: string;
  name: string;
  workload: string;
  framework: string | null;
  entrypoint: string;
  module: string;
  function: string;
  state: JobState;
  device: Device;
  gpu_type: string | null;
  gpu_count: number;
  cpu_cores: number;
  memory_gib: number;
  n_workers: number;
  n_tasks: number;
  waves: number;
  priority: number;
  est_cost_usd: number | null;
  actual_cost_usd: number | null;
  data_size_gb: number;
  data_source: string | null;
  deadline_s: number | null;
  preemptible: boolean;
  enqueued_at: string;
  updated_at: string;
  duration_s: number | null;
  message: string | null;
  rationale: string[];
  environment?: string | null;
  app_id?: string | null;
}

export interface RunView {
  id: string;
  account_id: string;
  account_name: string;
  name: string;
  workload: string;
  device: Device;
  gpu_type: string | null;
  outcome: Outcome;
  actual_cost_usd: number | null;
  duration_s: number | null;
  n_tasks: number;
  n_failed_tasks: number;
  peak_mem_mib: number | null;
  gpu_util: number | null;
  cpu_util: number | null;
  finished_at: string | null;
  created_at: string;
  error_class: string;
  error_message: string | null;
  /** Planner estimate, shown while Modal has not yet reconciled the real cost. */
  est_cost_usd?: number | null;
  source?: "hwsched" | "modal";
  environment?: string | null;
  app_id?: string | null;
}

export interface ScheduleView {
  id: string;
  account_id: string;
  account_name: string;
  name: string;
  expr: string;
  timezone: string;
  next_run: string | null;
  last_run: string | null;
  catchup: string;
  enabled: boolean;
  is_pipeline: boolean;
  workload: string;
}

export interface SchedulesResponse {
  schedules: ScheduleView[];
  native_crons: { used: number; cap: number };
}

export interface JobDetail {
  found: boolean;
  id: string;
  account_id: string;
  account_name: string;
  workspace: string | null;
  name: string;
  environment: string;
  state: JobState | "unknown";
  raw_state: string;
  is_running: boolean;
  device: Device;
  gpu_type: string | null;
  n_running_tasks: number;
  created_at: string | null;
  stopped_at: string | null;
  duration_s: number | null;
  total_cost_usd: number;
  cost_by_resource: ResourceSpend[];
  cost_by_day: SpendPoint[];
  modal_url: string | null;
}
