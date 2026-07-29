import { Clock } from "lucide-react";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Meter } from "./Meter";
import type { SchedulesResponse } from "@/lib/types";
import { untilFrom } from "@/lib/utils";

const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

function describeCron(expr: string): string | null {
  const period = expr.match(/^(\d+)\s*([smhd])$/i);
  if (period) return `every ${period[1]}${period[2].toLowerCase()}`;

  const f = expr.trim().split(/\s+/);
  if (f.length !== 5) return null;
  const [min, hr, dom, mon, dow] = f;
  if (min.startsWith("*/")) return `every ${min.slice(2)}m`;
  if (hr.startsWith("*/")) return `every ${hr.slice(2)}h`;

  const num = (v: string) => (/^\d+$/.test(v) ? Number(v) : null);
  const h = num(hr);
  const m = num(min);
  const at = h != null && m != null ? `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}` : null;
  if (!at || dom !== "*" || mon !== "*") return null;

  if (dow === "*") return `daily ${at}`;
  if (dow === "1-5") return `weekdays ${at}`;
  if (dow === "0,6" || dow === "6,0") return `weekends ${at}`;
  const d = num(dow);
  if (d != null && DAYS[d]) return `${DAYS[d]} ${at}`;
  return `daily ${at}`;
}

export function SchedulesCard({ data }: { data: SchedulesResponse }) {
  const { schedules, native_crons } = data;

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle>Upcoming schedules</CardTitle>
        <span className="rounded-full border border-hair bg-surface-2 px-2 py-0.5 font-mono text-[11px] font-semibold text-muted">
          {schedules.length}
        </span>
      </CardHeader>

      <div className="flex flex-col">
        {schedules.length === 0 && (
          <div className="px-[18px] py-8 text-center text-[13px] text-muted">No schedules registered.</div>
        )}
        {schedules.map((s, i) => {
          const hint = describeCron(s.expr);
          return (
            <div
              key={s.id}
              className={`flex items-center justify-between gap-3 px-[18px] py-3 ${
                i < schedules.length - 1 ? "border-b border-hair" : ""
              }`}
            >
              <div className="flex min-w-0 items-center gap-2.5">
                <Clock className="h-[15px] w-[15px] shrink-0 text-faint" />
                <div className="flex min-w-0 flex-col gap-0.5">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate text-[13px] font-semibold text-ink">{s.name}</span>
                    {s.is_pipeline && (
                      <Badge variant="primary" size="sm" className="px-1.5 py-px text-[9px]">
                        DAG
                      </Badge>
                    )}
                    {!s.enabled && (
                      <Badge variant="neutral" size="sm" className="px-1.5 py-px text-[9px]">
                        paused
                      </Badge>
                    )}
                  </div>
                  <span className="truncate font-mono text-[11px] text-faint">
                    {s.expr}
                    {hint ? ` · ${hint}` : ""}
                  </span>
                </div>
              </div>
              <div className="flex shrink-0 flex-col items-end gap-px">
                <span className="font-mono text-[12px] font-semibold text-ink">{untilFrom(s.next_run)}</span>
                <span className="text-[10px] font-medium text-faint">until fire</span>
              </div>
            </div>
          );
        })}
      </div>

      <div className="flex items-center justify-between gap-3 border-t border-hair bg-surface-2 px-[18px] py-3">
        <span className="text-[12px] font-semibold text-muted">Modal native crons</span>
        <div className="flex items-center gap-2.5">
          <Meter
            value={native_crons.cap ? native_crons.used / native_crons.cap : 0}
            fillClass="bg-steel"
            trackClass="bg-hair"
            className="h-1.5 w-16"
          />
          <span className="font-mono text-[12px] font-semibold text-ink">
            {native_crons.used} / {native_crons.cap}
          </span>
        </div>
      </div>
    </Card>
  );
}
