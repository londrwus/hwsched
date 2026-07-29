import type { ReactNode } from "react";
import { Meter } from "./Meter";
import { Badge } from "@/components/ui/badge";
import type { Summary } from "@/lib/types";
import { cn, money, pct } from "@/lib/utils";

function KpiCard({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div className={`flex min-w-0 flex-col gap-3.5 rounded-lg border border-hair bg-surface px-5 py-[18px] ${className ?? ""}`}>
      {children}
    </div>
  );
}

function Label({ children }: { children: ReactNode }) {
  return (
    <span className="text-[11px] font-bold uppercase tracking-[0.09em] text-muted">{children}</span>
  );
}

const SPARK = [40, 65, 50, 80, 60, 100, 72, 88, 55];

/** Normalized bar heights (10..100) from the real daily spend series, if any. */
function sparkFromSeries(series: Summary["spend_series"]): number[] {
  if (!series || series.length === 0) return SPARK;
  const max = Math.max(...series.map((p) => p.usd), 1e-9);
  return series.map((p) => Math.max(10, Math.round((p.usd / max) * 100)));
}

export function KpiStrip({
  summary,
  accountCount,
  source,
}: {
  summary: Summary;
  accountCount: number;
  source?: string;
}) {
  const s = summary;
  const activeTotal = Math.max(1, s.active_jobs + s.queued_jobs);
  const isModal = source === "modal" || s.data_source === "modal";
  const spark = sparkFromSeries(s.spend_series);
  const peakIdx = spark.indexOf(Math.max(...spark));

  return (
    <div className="flex items-stretch gap-4">
      {/* Monthly budget — the hero */}
      <KpiCard className="flex-[1.5]">
        <div className="flex items-center justify-between">
          <Label>Monthly Budget</Label>
          <Badge size="sm">
            {accountCount} account{accountCount === 1 ? "" : "s"}
          </Badge>
        </div>
        <div className="flex items-baseline gap-2">
          <span className="font-mono text-[38px] font-bold leading-none tracking-[-0.02em] text-ink">
            {money(s.spent_usd)}
          </span>
          <span className="font-mono text-[16px] font-medium text-faint">/ {money(s.monthly_budget_usd)}</span>
        </div>
        <Meter value={s.used_fraction} fillClass="bg-primary" className="h-[9px]" />
        <div className="flex items-center justify-between">
          <span className="text-[12px] font-semibold text-success">
            {money(s.remaining_usd)} remaining
          </span>
          <span className="text-[12px] font-medium text-faint">{money(s.reserve_usd)} reserve</span>
        </div>
      </KpiCard>

      {/* Active jobs */}
      <KpiCard className="flex-1">
        <div className="flex items-center justify-between">
          <Label>Active Jobs</Label>
          <span className="h-2 w-2 rounded-full bg-primary" />
        </div>
        <div className="flex items-baseline gap-2">
          <span className="font-mono text-[38px] font-bold leading-none tracking-[-0.02em] text-ink">
            {s.active_jobs}
          </span>
          <span className="text-[14px] font-semibold text-primary">active</span>
        </div>
        <div className="flex h-[9px] w-full gap-0.5 overflow-hidden rounded-full">
          <div className="h-full rounded-full bg-primary" style={{ flex: s.active_jobs || 0.001 }} />
          <div className="h-full rounded-full bg-steel" style={{ flex: s.queued_jobs || 0.001 }} />
        </div>
        <div className="flex items-center gap-3.5">
          <span className="text-[12px] font-semibold text-steel">{s.queued_jobs} queued</span>
          <span className="text-[12px] font-semibold text-success">{s.succeeded_jobs} done</span>
        </div>
        <span className="sr-only">{activeTotal}</span>
      </KpiCard>

      {/* Capacity */}
      <KpiCard className="flex-1">
        <div className="flex items-center justify-between">
          <Label>Capacity</Label>
          <span className="text-[10px] font-semibold uppercase tracking-[0.06em] text-faint">
            Free tier caps
          </span>
        </div>
        <div className="flex flex-col gap-1.5">
          <div className="flex items-baseline justify-between">
            <span className="text-[13px] font-semibold text-ink">GPUs</span>
            <span className="font-mono text-[14px] font-semibold text-ink">
              {s.gpu_used} / {s.gpu_cap}
            </span>
          </div>
          <Meter value={s.gpu_cap ? s.gpu_used / s.gpu_cap : 0} fillClass="bg-ink" />
        </div>
        <div className="flex flex-col gap-1.5">
          <div className="flex items-baseline justify-between">
            <span className="text-[13px] font-semibold text-ink">Containers</span>
            <span className="font-mono text-[14px] font-semibold text-ink">
              {s.containers_used} / {s.containers_cap}
            </span>
          </div>
          <Meter value={s.containers_cap ? s.containers_used / s.containers_cap : 0} fillClass="bg-steel" />
        </div>
      </KpiCard>

      {/* Runs / apps */}
      <KpiCard className="flex-1">
        <div className="flex items-center justify-between">
          <Label>{isModal ? "Apps" : "Runs"}</Label>
          <span className="text-[10px] font-semibold uppercase tracking-[0.06em] text-faint">
            This month
          </span>
        </div>
        <div className="flex items-baseline gap-2">
          <span className="font-mono text-[38px] font-bold leading-none tracking-[-0.02em] text-ink">
            {s.runs_this_month}
          </span>
          <span className="text-[13px] font-semibold text-success">
            {isModal ? "billed" : `${pct(s.success_rate)} ok`}
          </span>
        </div>
        <div className="flex h-[22px] items-end gap-[3px]">
          {spark.map((h, i) => (
            <div
              key={i}
              className={cn("w-[7px] rounded-[2px]", i === peakIdx ? "bg-primary" : "bg-steel-weak")}
              style={{ height: `${h}%` }}
            />
          ))}
        </div>
        <div className="flex items-center gap-3.5">
          {isModal ? (
            <span className="text-[12px] font-semibold text-primary">{s.active_jobs} running now</span>
          ) : (
            <span className="text-[12px] font-semibold text-danger">{s.failed_jobs} failed</span>
          )}
          <span className="text-[12px] font-medium text-faint">{money(s.spent_usd, isModal ? 4 : 2)} spent</span>
        </div>
      </KpiCard>
    </div>
  );
}
