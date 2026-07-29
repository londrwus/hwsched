import { TriangleAlert } from "lucide-react";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import { accountColor } from "@/lib/status";
import type { AccountSummary, Summary } from "@/lib/types";
import { cn, money } from "@/lib/utils";

function pickAlert(alerts: string[]): { text: string; severe: boolean } | null {
  if (!alerts.length) return null;
  const severe = alerts.find((a) => /conservative|95%/i.test(a));
  const text = severe ?? alerts[alerts.length - 1];
  // Trim the "[Account] BUDGET ALERT: " prefix noise for a tighter line.
  const clean = text.replace(/\s*--\s*/g, " — ");
  return { text: clean, severe: Boolean(severe) };
}

export function BudgetByAccount({
  summary,
  accounts,
}: {
  summary: Summary;
  accounts: AccountSummary[];
}) {
  const colorFor = (id: string) =>
    accountColor(id, accounts.find((a) => a.id === id)?.color);
  const window = new Date().toISOString().slice(0, 7);
  const alert = pickAlert(summary.alerts);

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle>Budget by account</CardTitle>
        <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-faint">{window}</span>
      </CardHeader>

      <div className="flex flex-col gap-4 px-[18px] pb-3.5 pt-1.5">
        {summary.spend_by_account.map((a) => {
          const frac = a.budget_usd ? a.spent_usd / a.budget_usd : 0;
          const over = frac >= 0.95;
          const near = frac >= 0.8;
          return (
            <div key={a.account_id} className="flex flex-col gap-[7px]">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full" style={{ background: colorFor(a.account_id) }} />
                  <span className="text-[13px] font-semibold text-ink">{a.account_name}</span>
                </div>
                <span
                  className={cn(
                    "font-mono text-[12px] font-semibold",
                    over ? "text-danger" : near ? "text-warning" : "text-muted",
                  )}
                >
                  {money(a.spent_usd)} / {money(a.budget_usd)}
                </span>
              </div>
              <div className="flex h-[7px] w-full overflow-hidden rounded-full bg-surface-2">
                <div
                  className="h-full rounded-full"
                  style={{
                    width: `${Math.min(100, frac * 100)}%`,
                    background: over ? "var(--color-danger)" : colorFor(a.account_id),
                  }}
                />
              </div>
            </div>
          );
        })}
      </div>

      {alert && (
        <div
          className={cn(
            "mx-3.5 mb-3.5 flex items-start gap-2.5 rounded-md px-3 py-2.5",
            alert.severe ? "bg-danger-weak" : "bg-warning-weak",
          )}
        >
          <TriangleAlert
            className={cn("mt-px h-4 w-4 shrink-0", alert.severe ? "text-danger" : "text-warning")}
          />
          <span className={cn("text-[12px] font-medium leading-4", alert.severe ? "text-danger" : "text-warning")}>
            {alert.text}
          </span>
        </div>
      )}
    </Card>
  );
}
