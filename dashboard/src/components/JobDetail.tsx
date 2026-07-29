import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowLeft,
  Check,
  Copy,
  Cpu,
  ExternalLink,
  HardDrive,
  Layers,
  Timer,
  Zap,
} from "lucide-react";
import { StatusDot } from "./StatusDot";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { getJobDetail } from "@/lib/api";
import { outcomeMeta, statusMeta } from "@/lib/status";
import type { JobDetail as JobDetailT, JobState, Outcome } from "@/lib/types";
import { cn, duration } from "@/lib/utils";

function usd(v: number): string {
  if (v === 0) return "$0";
  if (Math.abs(v) < 0.01) return `$${v.toFixed(4)}`;
  return `$${v.toFixed(2)}`;
}

function fmtUtc(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

function resourceKind(resource: string): "cpu" | "memory" | "gpu" {
  const r = resource.toLowerCase();
  if (r.includes("mem") || r.includes("ram")) return "memory";
  if (r === "cpu" || r.includes("core")) return "cpu";
  return "gpu";
}
const RES_STYLE = {
  cpu: { bar: "bg-primary", chip: "text-primary", icon: Cpu },
  memory: { bar: "bg-steel", chip: "text-steel", icon: HardDrive },
  gpu: { bar: "bg-warning", chip: "text-warning", icon: Zap },
} as const;

function CopyField({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    navigator.clipboard?.writeText(value).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    });
  };
  return (
    <div className="flex items-center justify-between gap-3 py-2">
      <span className="shrink-0 text-[12px] font-semibold text-muted">{label}</span>
      <button
        onClick={copy}
        className="group flex min-w-0 items-center gap-1.5 rounded-md px-1.5 py-0.5 hover:bg-surface-2"
        title="Copy"
      >
        <span className="truncate font-mono text-[12px] font-semibold text-ink">{value}</span>
        {copied ? (
          <Check className="h-3.5 w-3.5 shrink-0 text-success" />
        ) : (
          <Copy className="h-3.5 w-3.5 shrink-0 text-faint group-hover:text-muted" />
        )}
      </button>
    </div>
  );
}

function Stat({
  label,
  icon,
  children,
}: {
  label: string;
  icon: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-1 flex-col gap-2 rounded-lg border border-hair bg-surface px-5 py-4">
      <div className="flex items-center gap-1.5">
        <span className="text-faint">{icon}</span>
        <span className="text-[11px] font-bold uppercase tracking-[0.09em] text-muted">{label}</span>
      </div>
      {children}
    </div>
  );
}

function StateBadge({ d }: { d: JobDetailT }) {
  const meta =
    d.state === "unknown"
      ? { label: "Unknown", tone: "muted" as const }
      : d.is_running || d.state === "running" || d.state === "submitted"
        ? statusMeta(d.state as JobState)
        : outcomeMeta(d.state as Outcome);
  return (
    <span className="inline-flex items-center gap-2 rounded-full border border-hair bg-surface-2 px-3 py-1">
      <StatusDot tone={meta.tone} pulse={d.is_running} />
      <span className="text-[13px] font-bold text-ink">{meta.label}</span>
    </span>
  );
}

export function JobDetail({
  accountId,
  appId,
  onBack,
}: {
  accountId: string;
  appId: string;
  onBack: () => void;
}) {
  const q = useQuery({
    queryKey: ["job", accountId, appId],
    queryFn: () => getJobDetail(accountId, appId),
    refetchInterval: 8_000,
  });
  const d = q.data;

  return (
    <main className="mx-auto flex w-full max-w-[1520px] flex-col gap-6 px-7 pb-12 pt-6">
      {/* back + title */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <Button variant="outline" size="sm" onClick={onBack} className="h-9 shrink-0">
            <ArrowLeft className="h-3.5 w-3.5" />
            Back
          </Button>
          <div className="flex min-w-0 flex-col">
            <h1 className="truncate text-[24px] font-extrabold tracking-[-0.02em] text-ink">
              {d?.name ?? appId}
            </h1>
            <span className="font-mono text-[12px] font-medium text-faint">
              {d ? `${d.account_name} · ${d.environment}` : accountId}
            </span>
          </div>
        </div>
        <div className="flex items-center gap-2.5">
          {d && <StateBadge d={d} />}
          {d?.modal_url && (
            <a href={d.modal_url} target="_blank" rel="noreferrer">
              <Button variant="primary" size="sm" className="h-9">
                <ExternalLink className="h-3.5 w-3.5" />
                Open in Modal
              </Button>
            </a>
          )}
        </div>
      </div>

      {!d ? (
        <div className="flex flex-col gap-6">
          <div className="flex gap-4">
            {[0, 1, 2, 3].map((i) => (
              <Skeleton key={i} className="h-[96px] flex-1" />
            ))}
          </div>
          <Skeleton className="h-[320px] w-full" />
        </div>
      ) : !d.found ? (
        <Card className="p-12 text-center text-[14px] text-muted">
          No detail available for <span className="font-mono text-ink">{appId}</span>. It may have been
          garbage-collected by Modal or is outside this billing window.
        </Card>
      ) : (
        <>
          {/* stat cards */}
          <div className="flex flex-wrap items-stretch gap-4">
            <Stat label="Cost · this month" icon={<span className="text-[13px] font-bold">$</span>}>
              <span className="font-mono text-[26px] font-bold leading-none text-ink">
                {usd(d.total_cost_usd)}
              </span>
            </Stat>
            <Stat label="Hardware" icon={d.device === "gpu" ? <Zap className="h-3.5 w-3.5" /> : <Cpu className="h-3.5 w-3.5" />}>
              <span className="text-[20px] font-bold text-ink">
                {d.device === "gpu" ? `GPU · ${d.gpu_type ?? "GPU"}` : "CPU"}
              </span>
            </Stat>
            <Stat label={d.is_running ? "Running tasks" : "Tasks"} icon={<Layers className="h-3.5 w-3.5" />}>
              <span className="font-mono text-[26px] font-bold leading-none text-ink">
                {d.n_running_tasks}
              </span>
            </Stat>
            <Stat label={d.is_running ? "Elapsed" : "Duration"} icon={<Timer className="h-3.5 w-3.5" />}>
              <span className="font-mono text-[22px] font-bold leading-none text-ink">
                {d.duration_s != null ? duration(d.duration_s) : "—"}
              </span>
            </Stat>
          </div>

          <div className="flex flex-col items-start gap-6 xl:flex-row">
            {/* left: cost + timeline */}
            <div className="flex w-full min-w-0 flex-1 flex-col gap-6">
              <Card className="overflow-hidden">
                <CardHeader>
                  <CardTitle>Cost breakdown</CardTitle>
                  <span className="font-mono text-[12px] font-semibold text-ink">{usd(d.total_cost_usd)}</span>
                </CardHeader>
                <div className="flex flex-col gap-5 px-[18px] py-4">
                  {/* by resource */}
                  <div className="flex flex-col gap-2.5">
                    <span className="text-[10px] font-bold uppercase tracking-[0.08em] text-faint">By resource</span>
                    {d.cost_by_resource.length === 0 ? (
                      <span className="text-[12px] text-muted">No metered cost recorded yet.</span>
                    ) : (
                      (() => {
                        const max = Math.max(1e-9, ...d.cost_by_resource.map((r) => r.usd));
                        return d.cost_by_resource.map((r) => {
                          const k = resourceKind(r.resource);
                          const s = RES_STYLE[k];
                          const Icon = s.icon;
                          return (
                            <div key={r.resource} className="flex flex-col gap-1">
                              <div className="flex items-center justify-between">
                                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-ink">
                                  <Icon className={cn("h-3.5 w-3.5", s.chip)} />
                                  {r.resource}
                                </span>
                                <span className="font-mono text-[12px] font-semibold text-muted">{usd(r.usd)}</span>
                              </div>
                              <div className="flex h-[6px] w-full overflow-hidden rounded-full bg-surface-2">
                                <div
                                  className={cn("h-full rounded-full", s.bar)}
                                  style={{ width: `${Math.max(2, (r.usd / max) * 100)}%` }}
                                />
                              </div>
                            </div>
                          );
                        });
                      })()
                    )}
                  </div>

                  {/* by day */}
                  {d.cost_by_day.length > 0 && (
                    <div className="flex flex-col gap-2">
                      <span className="text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Daily</span>
                      {(() => {
                        const max = Math.max(1e-9, ...d.cost_by_day.map((p) => p.usd));
                        return (
                          <div className="flex h-[44px] items-end gap-1">
                            {d.cost_by_day.map((p) => (
                              <div key={p.date} className="flex-1" title={`${p.date}: ${usd(p.usd)}`}>
                                <div
                                  className="w-full rounded-[2px] bg-primary/80"
                                  style={{ height: `${Math.max(4, (p.usd / max) * 44)}px` }}
                                />
                              </div>
                            ))}
                          </div>
                        );
                      })()}
                    </div>
                  )}
                </div>
              </Card>

              {/* timeline */}
              <Card className="overflow-hidden">
                <CardHeader>
                  <CardTitle>Timeline</CardTitle>
                </CardHeader>
                <div className="flex flex-col gap-0 px-[18px] py-3">
                  <TimelineRow label="Created" value={fmtUtc(d.created_at)} tone="primary" />
                  <TimelineRow
                    label={d.is_running ? "Running" : "Stopped"}
                    value={d.is_running ? "in progress" : fmtUtc(d.stopped_at)}
                    tone={d.is_running ? "primary" : "muted"}
                    pulse={d.is_running}
                    last
                  />
                </div>
              </Card>
            </div>

            {/* right: engineer / debug metadata */}
            <div className="flex w-full shrink-0 flex-col gap-6 xl:w-[380px]">
              <Card className="overflow-hidden">
                <CardHeader>
                  <CardTitle>Identifiers</CardTitle>
                  <span className="text-[10px] font-bold uppercase tracking-[0.06em] text-faint">for debug</span>
                </CardHeader>
                <div className="flex flex-col divide-y divide-hair px-[18px] py-1.5">
                  <CopyField label="App ID" value={d.id} />
                  <CopyField label="Workspace" value={d.workspace ?? "—"} />
                  <CopyField label="Environment" value={d.environment} />
                  <CopyField label="Account" value={d.account_id} />
                  {d.raw_state && <CopyField label="Modal state" value={d.raw_state} />}
                </div>
                {d.modal_url && (
                  <a
                    href={d.modal_url}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center justify-between gap-2 border-t border-hair bg-surface-2 px-[18px] py-3 text-[12px] font-semibold text-primary hover:bg-primary-weak"
                  >
                    <span className="truncate">View logs &amp; metrics on Modal</span>
                    <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                  </a>
                )}
              </Card>
            </div>
          </div>
        </>
      )}
    </main>
  );
}

function TimelineRow({
  label,
  value,
  tone,
  pulse,
  last,
}: {
  label: string;
  value: string;
  tone: "primary" | "muted";
  pulse?: boolean;
  last?: boolean;
}) {
  return (
    <div className="flex items-start gap-3">
      <div className="flex flex-col items-center self-stretch">
        <StatusDot tone={tone} pulse={pulse} />
        {!last && <div className="w-px flex-1 bg-hair" />}
      </div>
      <div className={cn("flex flex-col gap-0.5", last ? "pb-1" : "pb-4")}>
        <span className="text-[13px] font-semibold text-ink">{label}</span>
        <span className="font-mono text-[12px] text-muted">{value}</span>
      </div>
    </div>
  );
}
