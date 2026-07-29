import { Cpu, HardDrive, Zap } from "lucide-react";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import type { SpendResponse } from "@/lib/types";
import { cn } from "@/lib/utils";

/** Money that keeps sub-cent precision so tiny real Modal costs stay visible. */
function usd(v: number): string {
  if (v === 0) return "$0";
  if (Math.abs(v) < 0.01) return `$${v.toFixed(4)}`;
  return `$${v.toFixed(2)}`;
}

function resourceKind(resource: string): "cpu" | "memory" | "gpu" {
  const r = resource.toLowerCase();
  if (r.includes("mem") || r.includes("ram")) return "memory";
  if (r === "cpu" || r.includes("core")) return "cpu";
  return "gpu";
}

const KIND_STYLE = {
  cpu: { bar: "bg-primary", chip: "text-primary", icon: Cpu },
  memory: { bar: "bg-steel", chip: "text-steel", icon: HardDrive },
  gpu: { bar: "bg-warning", chip: "text-warning", icon: Zap },
} as const;

export function SpendBreakdown({ spend }: { spend: SpendResponse }) {
  const resources = spend.by_resource.filter((r) => r.usd > 0);
  const resMax = Math.max(1e-9, ...resources.map((r) => r.usd));
  const days = spend.series;
  const dayMax = Math.max(1e-9, ...days.map((d) => d.usd));
  const apps = spend.by_app.slice(0, 6);

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle>Spend breakdown</CardTitle>
        <span className="font-mono text-[12px] font-semibold text-ink">{usd(spend.total_usd)}</span>
      </CardHeader>

      <div className="flex flex-col gap-4 px-[18px] py-4">
        {/* daily spend bars (real, month-to-date) */}
        <div className="flex flex-col gap-2">
          <span className="text-[10px] font-bold uppercase tracking-[0.08em] text-faint">
            Daily · {spend.window}
          </span>
          {days.length === 0 ? (
            <span className="text-[12px] text-muted">No metered usage yet this month.</span>
          ) : (
            <div className="flex h-[42px] items-end gap-[3px]">
              {days.map((d) => (
                <div key={d.date} className="group relative flex-1" title={`${d.date}: ${usd(d.usd)}`}>
                  <div
                    className="w-full rounded-[2px] bg-primary/80 transition-colors group-hover:bg-primary"
                    style={{ height: `${Math.max(4, (d.usd / dayMax) * 42)}px` }}
                  />
                </div>
              ))}
            </div>
          )}
        </div>

        {/* by resource */}
        <div className="flex flex-col gap-2.5">
          <span className="text-[10px] font-bold uppercase tracking-[0.08em] text-faint">By resource</span>
          {resources.length === 0 ? (
            <span className="text-[12px] text-muted">—</span>
          ) : (
            resources.map((r) => {
              const kind = resourceKind(r.resource);
              const style = KIND_STYLE[kind];
              const Icon = style.icon;
              return (
                <div key={r.resource} className="flex flex-col gap-1">
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-1.5 text-[12px] font-semibold text-ink">
                      <Icon className={cn("h-3.5 w-3.5", style.chip)} />
                      {r.resource}
                    </span>
                    <span className="font-mono text-[12px] font-semibold text-muted">{usd(r.usd)}</span>
                  </div>
                  <div className="flex h-[6px] w-full overflow-hidden rounded-full bg-surface-2">
                    <div
                      className={cn("h-full rounded-full", style.bar)}
                      style={{ width: `${Math.max(2, (r.usd / resMax) * 100)}%` }}
                    />
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* top apps (real Modal apps that generated the spend) */}
      {apps.length > 0 && (
        <div className="border-t border-hair">
          <div className="flex items-center justify-between px-[18px] pb-1.5 pt-3">
            <span className="text-[10px] font-bold uppercase tracking-[0.08em] text-faint">Top apps</span>
            <span className="text-[10px] font-medium text-faint">this month</span>
          </div>
          <div className="flex flex-col pb-2">
            {apps.map((a) => (
              <div key={a.app_id} className="flex items-center justify-between gap-3 px-[18px] py-[7px]">
                <div className="flex min-w-0 items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex shrink-0 items-center rounded px-1.5 py-px text-[9px] font-bold uppercase tracking-[0.03em]",
                      a.device === "gpu" ? "bg-warning-weak text-warning" : "bg-surface-2 text-muted",
                    )}
                  >
                    {a.device}
                  </span>
                  <span className="truncate text-[12.5px] font-semibold text-ink">{a.name}</span>
                  {a.environment && (
                    <span className="shrink-0 font-mono text-[10px] text-faint">{a.environment}</span>
                  )}
                </div>
                <span className="shrink-0 font-mono text-[12px] font-semibold text-muted">{usd(a.usd)}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </Card>
  );
}
