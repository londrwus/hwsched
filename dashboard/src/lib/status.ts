import type { JobState, JobView, Outcome } from "./types";

/** A semantic tone drawn from the industrial palette. */
export type Tone = "primary" | "success" | "danger" | "warning" | "steel" | "muted";

export const toneClass: Record<Tone, { dot: string; text: string; soft: string }> = {
  primary: { dot: "bg-primary", text: "text-primary", soft: "bg-primary-weak" },
  success: { dot: "bg-success", text: "text-success", soft: "bg-success-weak" },
  danger: { dot: "bg-danger", text: "text-danger", soft: "bg-danger-weak" },
  warning: { dot: "bg-warning", text: "text-warning", soft: "bg-warning-weak" },
  steel: { dot: "bg-steel", text: "text-steel", soft: "bg-steel-weak" },
  muted: { dot: "bg-faint", text: "text-muted", soft: "bg-surface-2" },
};

export function statusMeta(state: JobState): { label: string; tone: Tone } {
  switch (state) {
    case "running":
      return { label: "Running", tone: "primary" };
    case "admitted":
    case "submitted":
      return { label: "Starting", tone: "primary" };
    case "retrying":
      return { label: "Retrying", tone: "warning" };
    case "queued":
      return { label: "Queued", tone: "steel" };
    case "deferred":
      return { label: "Deferred", tone: "steel" };
    case "succeeded":
      return { label: "Succeeded", tone: "success" };
    case "failed":
      return { label: "Failed", tone: "danger" };
    case "canceled":
      return { label: "Canceled", tone: "muted" };
    default:
      return { label: state, tone: "muted" };
  }
}

export function outcomeMeta(outcome: Outcome): { label: string; tone: Tone } {
  switch (outcome) {
    case "succeeded":
      return { label: "Succeeded", tone: "success" };
    case "failed":
      return { label: "Failed", tone: "danger" };
    case "partial":
      return { label: "Partial", tone: "warning" };
    case "canceled":
      return { label: "Canceled", tone: "muted" };
    case "finished":
      // The app stopped; Modal does not report whether the work itself succeeded.
      return { label: "Finished", tone: "steel" };
    default:
      return { label: outcome, tone: "muted" };
  }
}

const ACTIVE: JobState[] = ["running", "admitted", "submitted", "retrying"];
export const isActive = (s: JobState) => ACTIVE.includes(s);

/** Chip label for the hardware column, e.g. "GPU · L4" or "CPU · 8 core". */
export function hardwareChip(job: JobView): { label: string; gpu: boolean } {
  if (job.device === "gpu") {
    return { label: `GPU · ${job.gpu_type ?? "GPU"}`, gpu: true };
  }
  // Modal apps don't expose core counts to the read-only API; show a plain chip.
  if (!job.cpu_cores) return { label: "CPU", gpu: false };
  const cores = Number.isInteger(job.cpu_cores) ? job.cpu_cores : job.cpu_cores.toFixed(1);
  return { label: `CPU · ${cores} core`, gpu: false };
}

/** Mono sub-line under the hardware chip: fan-out + memory (when known). */
export function hardwareSub(job: JobView): string {
  // Modal apps: memory/cores are unknown, so summarize by live task count instead.
  if (!job.memory_gib && !job.cpu_cores) {
    const t = Math.max(job.n_tasks, job.n_workers, 0);
    if (t <= 0) return "idle";
    return t === 1 ? "1 task" : `${t} tasks`;
  }
  const mem = `${Math.round(job.memory_gib)} GiB`;
  if (job.device === "gpu") {
    const g = job.gpu_count > 1 ? `${job.gpu_count}×gpu` : "1×gpu";
    return `${g} · ${mem}`;
  }
  if (job.n_tasks > 1) return `${job.n_workers}w × ${job.n_tasks}t · ${mem}`;
  return `${job.n_workers}w · ${mem}`;
}

/** Sub-line under the status label: elapsed, attempt, or priority hint. */
export function statusHint(job: JobView): string {
  if (job.state === "retrying" && job.message) {
    const m = job.message.match(/attempt\s*(\d+)\s*\/\s*(\d+)/i);
    if (m) return `attempt ${m[1]} / ${m[2]}`;
  }
  if (job.state === "running" || job.state === "succeeded" || job.state === "failed") {
    if (job.duration_s != null) return fmtElapsed(job.duration_s);
  }
  if (job.state === "queued" || job.state === "deferred") {
    return job.priority > 0 ? `prio ${job.priority} · EDF` : "prio 0";
  }
  return "";
}

function fmtElapsed(s: number): string {
  const sec = Math.max(0, Math.round(s));
  const m = Math.floor(sec / 60);
  const rs = sec % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  }
  return `${String(m).padStart(2, "0")}m ${String(rs).padStart(2, "0")}s`;
}

const ACCOUNT_PALETTE = ["#7C8695", "#2E7D57", "#D98A15", "#E4531C", "#C13B2E", "#1B1A17"];

/** Deterministic identity color for an account (overridden by AccountSummary.color). */
export function accountColor(idOrName: string, override?: string | null): string {
  if (override) return override;
  let h = 0;
  for (let i = 0; i < idOrName.length; i++) h = (h * 31 + idOrName.charCodeAt(i)) >>> 0;
  return ACCOUNT_PALETTE[h % ACCOUNT_PALETTE.length];
}
