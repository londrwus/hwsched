import { useMemo, useState } from "react";
import { ArrowRight, ChevronRight } from "lucide-react";
import { StatusDot } from "./StatusDot";
import {
  accountColor,
  hardwareChip,
  hardwareSub,
  isActive,
  outcomeMeta,
  statusHint,
  statusMeta,
} from "@/lib/status";
import type { JobView, RunView } from "@/lib/types";
import { cn, duration, money } from "@/lib/utils";

type Tab = "current" | "history";
type Filter = "all" | "running" | "queued" | "gpu";

const FILTERS: { key: Filter; label: string; dot?: string }[] = [
  { key: "all", label: "All" },
  { key: "running", label: "Running", dot: "bg-primary" },
  { key: "queued", label: "Queued", dot: "bg-steel" },
  { key: "gpu", label: "GPU" },
];

function matches(job: JobView, f: Filter): boolean {
  if (f === "all") return true;
  if (f === "running") return isActive(job.state);
  if (f === "queued") return job.state === "queued" || job.state === "deferred";
  if (f === "gpu") return job.device === "gpu";
  return true;
}

/** "3h ago" / "2d ago" from a past ISO timestamp. */
function ago(iso: string | null | undefined): string {
  if (!iso) return "—";
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (Number.isNaN(s)) return "—";
  if (s < 60) return "just now";
  return `${duration(s)} ago`;
}

function CostCell({ job }: { job: JobView }) {
  if (job.actual_cost_usd != null) {
    return (
      <>
        <span className="font-mono text-[14px] font-bold text-ink">{money(job.actual_cost_usd, 4)}</span>
        <span className="text-[11px] font-semibold text-success">actual</span>
      </>
    );
  }
  if (job.est_cost_usd != null) {
    return (
      <>
        <span className="font-mono text-[14px] font-bold text-ink">{money(job.est_cost_usd)}</span>
        <span className="text-[11px] font-medium text-faint">~ est</span>
      </>
    );
  }
  return <span className="font-mono text-[14px] font-bold text-faint">—</span>;
}

function Row({
  job,
  colorFor,
  onOpen,
}: {
  job: JobView;
  colorFor: (id: string) => string;
  onOpen?: (accountId: string, appId: string) => void;
}) {
  const st = statusMeta(job.state);
  const hint = statusHint(job);
  const hw = hardwareChip(job);
  const acct = colorFor(job.account_id);
  const appId = job.app_id ?? job.id;

  return (
    <button
      type="button"
      onClick={() => onOpen?.(job.account_id, appId)}
      className="group flex w-full items-center gap-4 border-b border-hair px-5 py-[13px] text-left transition-colors hover:bg-surface-2/60"
    >
      <div className="flex w-[104px] shrink-0 flex-col gap-1">
        <div className="flex items-center gap-[7px]">
          <StatusDot tone={st.tone} pulse={job.state === "running"} />
          <span className="text-[13px] font-semibold text-ink">{st.label}</span>
        </div>
        {hint && (
          <span
            className={cn(
              "pl-[15px] font-mono text-[11px] font-medium",
              job.state === "retrying" ? "text-warning" : "text-faint",
            )}
          >
            {hint}
          </span>
        )}
      </div>

      <div className="flex min-w-0 flex-[1.3] flex-col gap-0.5">
        <span className="truncate text-[14px] font-semibold text-ink">{job.name}</span>
        <span className="truncate text-[12px] font-medium text-muted">
          {job.workload}
          {job.framework ? ` · ${job.framework}` : ""}
        </span>
      </div>

      <div className="flex w-[120px] shrink-0">
        <span className="inline-flex items-center gap-1.5 rounded-full border border-hair bg-surface-2 py-[3px] pl-2 pr-2.5">
          <span className="h-[7px] w-[7px] shrink-0 rounded-full" style={{ background: acct }} />
          <span className="truncate text-[12px] font-semibold text-muted">{job.account_name}</span>
        </span>
      </div>

      <div className="flex min-w-0 flex-[1.3] flex-col gap-0.5">
        <span className="truncate font-mono text-[12px] font-semibold text-ink">{job.entrypoint}</span>
        <span className="truncate font-mono text-[11px] text-faint">
          {job.data_source ?? (job.environment ? `env: ${job.environment}` : "—")}
          {job.data_size_gb ? ` · ${job.data_size_gb} GB` : ""}
        </span>
      </div>

      <div className="flex w-[168px] shrink-0 flex-col gap-[5px]">
        <span
          className={cn(
            "inline-flex w-fit items-center rounded-md px-2 py-0.5 text-[11px] font-bold tracking-[0.02em]",
            hw.gpu ? "bg-primary-weak text-primary" : "border border-hair bg-surface-2 text-muted",
          )}
        >
          {hw.label}
        </span>
        <span className={cn("font-mono text-[11px]", job.state === "retrying" ? "text-warning" : "text-muted")}>
          {hardwareSub(job)}
          {job.state === "retrying" ? " ↑OOM" : ""}
        </span>
      </div>

      <div className="flex w-[96px] shrink-0 flex-col items-end gap-0.5">
        <CostCell job={job} />
      </div>
      <ChevronRight className="h-4 w-4 shrink-0 text-faint transition-transform group-hover:translate-x-0.5 group-hover:text-muted" />
    </button>
  );
}

function HistoryRow({
  run,
  colorFor,
  onOpen,
}: {
  run: RunView;
  colorFor: (id: string) => string;
  onOpen?: (accountId: string, appId: string) => void;
}) {
  const om = outcomeMeta(run.outcome);
  const acct = colorFor(run.account_id);
  const gpu = run.device === "gpu";

  return (
    <button
      type="button"
      // hwsched run ids are local; the detail view is keyed by Modal app id when known.
      onClick={() => onOpen?.(run.account_id, run.app_id ?? run.id)}
      className="group flex w-full items-center gap-4 border-b border-hair px-5 py-[13px] text-left transition-colors hover:bg-surface-2/60"
    >
      <div className="flex w-[104px] shrink-0 items-center gap-[7px]">
        <StatusDot tone={om.tone} />
        <span className="text-[13px] font-semibold text-ink">{om.label}</span>
      </div>

      <div className="flex min-w-0 flex-[1.3] flex-col gap-0.5">
        <span className="truncate text-[14px] font-semibold text-ink">{run.name}</span>
        <span className="truncate text-[12px] font-medium text-muted">{run.workload || "modal-app"}</span>
      </div>

      <div className="flex w-[120px] shrink-0">
        <span className="inline-flex items-center gap-1.5 rounded-full border border-hair bg-surface-2 py-[3px] pl-2 pr-2.5">
          <span className="h-[7px] w-[7px] shrink-0 rounded-full" style={{ background: acct }} />
          <span className="truncate text-[12px] font-semibold text-muted">{run.account_name}</span>
        </span>
      </div>

      <div className="flex min-w-0 flex-[1.3] flex-col gap-0.5">
        <span className="truncate font-mono text-[12px] font-semibold text-ink">{run.name}</span>
        <span className="truncate font-mono text-[11px] text-faint">{ago(run.finished_at ?? run.created_at)}</span>
      </div>

      <div className="flex w-[168px] shrink-0">
        <span
          className={cn(
            "inline-flex w-fit items-center rounded-md px-2 py-0.5 text-[11px] font-bold tracking-[0.02em]",
            gpu ? "bg-primary-weak text-primary" : "border border-hair bg-surface-2 text-muted",
          )}
        >
          {gpu ? `GPU · ${run.gpu_type ?? "GPU"}` : "CPU"}
        </span>
      </div>

      <RunCostCell run={run} />
      <ChevronRight className="h-4 w-4 shrink-0 text-faint transition-transform group-hover:translate-x-0.5 group-hover:text-muted" />
    </button>
  );
}

/** Billed cost once Modal reconciles it; until then the planner's estimate, marked. */
function RunCostCell({ run }: { run: RunView }) {
  const billed = run.actual_cost_usd != null;
  const value = billed ? run.actual_cost_usd : run.est_cost_usd;
  return (
    <div className="flex w-[96px] shrink-0 flex-col items-end gap-0.5">
      <span className={cn("font-mono text-[14px] font-bold", billed ? "text-ink" : "text-muted")}>
        {billed ? money(value, 4) : value != null ? `~${money(value, 4)}` : "—"}
      </span>
      <span className="text-[11px] font-medium text-faint">{billed ? "billed" : "est"}</span>
    </div>
  );
}

export function JobsTable({
  jobs,
  runs,
  accounts,
  onOpenJob,
  tab: tabProp,
  onTab,
}: {
  jobs: JobView[];
  runs?: RunView[];
  accounts?: { id: string; color?: string | null }[];
  onOpenJob?: (accountId: string, appId: string) => void;
  tab?: Tab;
  onTab?: (tab: Tab) => void;
}) {
  const [tabState, setTabState] = useState<Tab>("current");
  const tab = tabProp ?? tabState;
  const setTab = (t: Tab) => (onTab ? onTab(t) : setTabState(t));
  const [filter, setFilter] = useState<Filter>("all");
  const colorFor = useMemo(() => {
    const map = new Map((accounts ?? []).map((a) => [a.id, accountColor(a.id, a.color)]));
    return (id: string) => map.get(id) ?? accountColor(id);
  }, [accounts]);

  const currentRows = jobs.filter((j) => matches(j, filter));
  const historyRows = runs ?? [];
  const isHistory = tab === "history";
  const total = isHistory ? historyRows.length : jobs.length;
  const shown = isHistory ? Math.min(historyRows.length, 8) : Math.min(currentRows.length, 8);

  return (
    <div className="flex min-w-0 flex-col overflow-hidden rounded-lg border border-hair bg-surface">
      {/* header */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-hair px-5 py-4">
        <div className="flex items-center gap-3">
          {/* segmented Current | History */}
          <div className="flex items-center rounded-full border border-hair bg-surface-2 p-0.5">
            {(["current", "history"] as Tab[]).map((t) => (
              <button
                key={t}
                onClick={() => setTab(t)}
                className={cn(
                  "flex h-[30px] items-center rounded-full px-3.5 text-[13px] font-bold capitalize transition-colors",
                  tab === t ? "bg-ink text-white" : "text-muted hover:text-ink",
                )}
              >
                {t === "current" ? "Current jobs" : "History"}
              </button>
            ))}
          </div>
          <span className="rounded-full border border-hair bg-surface-2 px-2.5 py-0.5 font-mono text-[12px] font-semibold text-muted">
            {total}
          </span>
        </div>
        {!isHistory && (
          <div className="flex items-center gap-1.5">
            {FILTERS.map((f) => {
              const on = filter === f.key;
              return (
                <button
                  key={f.key}
                  onClick={() => setFilter(f.key)}
                  className={cn(
                    "flex h-[30px] items-center gap-1.5 rounded-full px-3 text-[12px] font-semibold transition-colors",
                    on ? "bg-ink text-white" : "border border-hair bg-surface text-muted hover:bg-surface-2",
                  )}
                >
                  {f.dot && <span className={cn("h-1.5 w-1.5 rounded-full", on ? "bg-white" : f.dot)} />}
                  {f.label}
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* table */}
      <div className="overflow-x-auto scrollbar-thin">
        <div className="min-w-[900px]">
          <div className="flex items-center gap-4 border-b border-hair bg-surface-2 px-5 py-[9px]">
            <span className="w-[104px] shrink-0 text-[10px] font-bold uppercase tracking-[0.08em] text-faint">
              {isHistory ? "Outcome" : "Status"}
            </span>
            <span className="flex-[1.3] text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Job / Workload</span>
            <span className="w-[120px] shrink-0 text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Account</span>
            <span className="flex-[1.3] text-[10px] font-bold uppercase tracking-[0.08em] text-faint">
              {isHistory ? "App / Finished" : "Entrypoint / Data"}
            </span>
            <span className="w-[168px] shrink-0 text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Hardware</span>
            <span className="w-[96px] shrink-0 text-right text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Cost</span>
            <span className="w-4 shrink-0" />
          </div>

          {isHistory ? (
            historyRows.length === 0 ? (
              <div className="px-5 py-12 text-center text-[13px] text-muted">
                No completed jobs this month yet.
              </div>
            ) : (
              historyRows.slice(0, 8).map((run) => (
                <HistoryRow key={run.id} run={run} colorFor={colorFor} onOpen={onOpenJob} />
              ))
            )
          ) : currentRows.length === 0 ? (
            <div className="px-5 py-12 text-center text-[13px] text-muted">
              {jobs.length === 0
                ? "Nothing running right now. Launched Modal apps appear here live."
                : "No jobs match this filter."}
            </div>
          ) : (
            currentRows.slice(0, 8).map((job) => (
              <Row key={job.id} job={job} colorFor={colorFor} onOpen={onOpenJob} />
            ))
          )}
        </div>
      </div>

      {/* footer */}
      <div className="flex items-center justify-between px-5 py-[13px]">
        <span className="text-[12px] font-medium text-muted">
          {isHistory
            ? `Showing ${shown} of ${total} completed jobs · highest cost first`
            : `Showing ${shown} of ${total} current jobs · running first, most recent`}
        </span>
        <span className="flex items-center gap-1.5 text-[13px] font-semibold text-primary">
          Click a row for details
          <ArrowRight className="h-3.5 w-3.5" />
        </span>
      </div>
    </div>
  );
}
