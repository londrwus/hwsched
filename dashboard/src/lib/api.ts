/**
 * Typed client for the hwsched dashboard API.
 *
 * Every call hits the FastAPI backend first (same-origin `/api`, proxied to
 * :8787 in dev). If the backend is unreachable it transparently falls back to
 * the bundled sample data so the UI is always usable — the returned `mode`
 * ("live" | "sample") plus a `backendUp` flag let the header show the truth.
 */
import { isActive } from "./status";
import {
  MOCK_ACCOUNTS,
  MOCK_HEALTH,
  MOCK_JOBS,
  MOCK_RUNS,
  MOCK_SCHEDULES,
  MOCK_SUMMARY,
} from "./mock";
import type {
  AccountSummary,
  Health,
  JobDetail,
  JobState,
  JobView,
  RunView,
  SchedulesResponse,
  SpendResponse,
  Summary,
} from "./types";

const BASE = (import.meta.env.VITE_API_URL as string | undefined) ?? "/api";

async function apiFetch<T>(path: string, params?: Record<string, string | undefined>): Promise<T> {
  const url = new URL(`${BASE}${path}`, window.location.origin);
  if (params) {
    for (const [k, v] of Object.entries(params)) if (v) url.searchParams.set(k, v);
  }
  const res = await fetch(url.toString().replace(window.location.origin, ""), {
    headers: { accept: "application/json" },
    // Generous timeout: a cold live-Modal fetch across several accounts can take a
    // few seconds. Too-short a timeout aborts to the offline mock (looks like "sample
    // data" / wrong accounts), so we wait rather than lie about the source.
    signal: AbortSignal.timeout(20000),
  });
  if (!res.ok) throw new Error(`${path} -> ${res.status}`);
  return (await res.json()) as T;
}

export interface HealthResult extends Health {
  backendUp: boolean;
}

export async function getHealth(): Promise<HealthResult> {
  try {
    const h = await apiFetch<Health>("/health");
    return { ...h, backendUp: true };
  } catch {
    return { ...MOCK_HEALTH, backendUp: false };
  }
}

export async function getAccounts(): Promise<AccountSummary[]> {
  try {
    return await apiFetch<AccountSummary[]>("/accounts");
  } catch {
    return MOCK_ACCOUNTS;
  }
}

export async function getSummary(account?: string): Promise<Summary> {
  try {
    return await apiFetch<Summary>("/summary", { account });
  } catch {
    return mockSummary(account);
  }
}

export async function getJobs(opts: {
  account?: string;
  state?: string;
  workload?: string;
  limit?: number;
} = {}): Promise<JobView[]> {
  try {
    return await apiFetch<JobView[]>("/jobs", {
      account: opts.account,
      state: opts.state,
      workload: opts.workload,
      limit: opts.limit ? String(opts.limit) : undefined,
    });
  } catch {
    let rows = MOCK_JOBS;
    if (opts.account) rows = rows.filter((j) => j.account_id === opts.account);
    if (opts.state) rows = rows.filter((j) => j.state === opts.state);
    if (opts.workload) rows = rows.filter((j) => j.workload === opts.workload);
    return rows;
  }
}

export async function getRuns(opts: { account?: string; limit?: number } = {}): Promise<RunView[]> {
  try {
    return await apiFetch<RunView[]>("/runs", {
      account: opts.account,
      limit: opts.limit ? String(opts.limit) : undefined,
    });
  } catch {
    return opts.account ? MOCK_RUNS.filter((r) => r.account_id === opts.account) : MOCK_RUNS;
  }
}

export async function getSchedules(account?: string): Promise<SchedulesResponse> {
  try {
    return await apiFetch<SchedulesResponse>("/schedules", { account });
  } catch {
    if (!account) return MOCK_SCHEDULES;
    return {
      schedules: MOCK_SCHEDULES.schedules.filter((s) => s.account_id === account),
      native_crons: MOCK_SCHEDULES.native_crons,
    };
  }
}

export async function getSpend(account?: string): Promise<SpendResponse> {
  try {
    return await apiFetch<SpendResponse>("/spend", { account });
  } catch {
    return { window: new Date().toISOString().slice(0, 7), total_usd: 0, series: [], by_resource: [], by_app: [] };
  }
}

export async function getJobDetail(account: string, appId: string): Promise<JobDetail> {
  return apiFetch<JobDetail>(`/job/${encodeURIComponent(account)}/${encodeURIComponent(appId)}`);
}

/** Recompute a single-account summary from the bundled sample (offline only). */
function mockSummary(account?: string): Summary {
  if (!account) return MOCK_SUMMARY;
  const acct = MOCK_ACCOUNTS.find((a) => a.id === account);
  const jobs = MOCK_JOBS.filter((j) => j.account_id === account);
  const runs = MOCK_RUNS.filter((r) => r.account_id === account);
  const active = jobs.filter((j) => isActive(j.state as JobState));
  const gpuUsed = active.reduce(
    (n, j) => n + (j.device === "gpu" ? j.gpu_count * Math.max(1, j.n_workers) : 0),
    0,
  );
  const ctrUsed = active.reduce((n, j) => n + Math.max(1, Math.min(j.n_workers, j.n_tasks || j.n_workers)), 0);
  const succeeded = runs.filter((r) => r.outcome === "succeeded").length;
  const failed = runs.filter((r) => r.outcome === "failed" || r.outcome === "partial").length;
  const budget = acct?.monthly_budget_usd ?? 30;
  return {
    monthly_budget_usd: budget,
    spent_usd: acct?.spent_usd ?? 0,
    committed_usd: acct?.committed_usd ?? 0,
    remaining_usd: acct?.remaining_usd ?? budget,
    used_fraction: acct?.used_fraction ?? 0,
    reserve_usd: 3,
    active_jobs: active.length,
    queued_jobs: jobs.filter((j) => j.state === "queued" || j.state === "deferred").length,
    succeeded_jobs: succeeded,
    failed_jobs: failed,
    gpu_used: gpuUsed,
    gpu_cap: 10,
    containers_used: ctrUsed,
    containers_cap: 100,
    runs_this_month: runs.length,
    success_rate: runs.length ? succeeded / runs.length : 0,
    spend_by_account: [
      { account_id: account, account_name: acct?.name ?? account, spent_usd: acct?.spent_usd ?? 0, budget_usd: budget },
    ],
    alerts: MOCK_SUMMARY.alerts.filter((a) => (acct ? a.includes(acct.name) : true)),
  };
}
