import { Check, ChevronDown } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { accountColor } from "@/lib/status";
import type { AccountSummary } from "@/lib/types";
import { cn } from "@/lib/utils";

export function AccountSwitcher({
  accounts,
  value,
  onChange,
}: {
  accounts: AccountSummary[];
  value: string | null;
  onChange: (id: string | null) => void;
}) {
  const selected = accounts.find((a) => a.id === value) ?? null;

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button className="flex h-[38px] items-center gap-2.5 rounded-md border border-hair bg-surface px-3 outline-none transition-colors hover:bg-surface-2 focus-visible:ring-2 focus-visible:ring-primary/30">
          {selected ? (
            <span
              className="h-3.5 w-3.5 shrink-0 rounded-full"
              style={{ background: accountColor(selected.id, selected.color) }}
            />
          ) : (
            <span className="flex items-center">
              {accounts.slice(0, 3).map((a, i) => (
                <span
                  key={a.id}
                  className="h-3.5 w-3.5 rounded-full ring-2 ring-surface"
                  style={{ background: accountColor(a.id, a.color), marginLeft: i === 0 ? 0 : -5 }}
                />
              ))}
            </span>
          )}
          <span className="flex flex-col items-start leading-none">
            <span className="text-[13px] font-semibold text-ink">
              {selected ? selected.name : "All accounts"}
            </span>
            <span className="mt-0.5 text-[11px] font-medium text-faint">
              {selected ? selected.plan : `${accounts.length} Modal workspaces`}
            </span>
          </span>
          <ChevronDown className="ml-0.5 h-3.5 w-3.5 text-faint" />
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent>
        <DropdownMenuLabel>Workspaces</DropdownMenuLabel>
        <DropdownMenuItem onSelect={() => onChange(null)}>
          <span className="flex items-center">
            {accounts.slice(0, 3).map((a, i) => (
              <span
                key={a.id}
                className="h-3 w-3 rounded-full ring-2 ring-surface"
                style={{ background: accountColor(a.id, a.color), marginLeft: i === 0 ? 0 : -4 }}
              />
            ))}
          </span>
          <span className="flex-1">All accounts</span>
          {value === null && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        {accounts.map((a) => (
          <DropdownMenuItem key={a.id} onSelect={() => onChange(a.id)}>
            <span className="h-3 w-3 rounded-full" style={{ background: accountColor(a.id, a.color) }} />
            <span className="flex flex-1 flex-col">
              <span>{a.name}</span>
              <span className="font-mono text-[11px] text-faint">
                ${a.spent_usd.toFixed(2)} / ${a.monthly_budget_usd.toFixed(0)}
              </span>
            </span>
            <Check className={cn("h-4 w-4 text-primary", value === a.id ? "opacity-100" : "opacity-0")} />
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
