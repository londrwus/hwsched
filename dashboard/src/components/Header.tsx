import { Plus, Search } from "lucide-react";
import { AccountSwitcher } from "./AccountSwitcher";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import type { AccountSummary, DataMode, DataSource } from "@/lib/types";
import { cn } from "@/lib/utils";

function LogoMark() {
  return (
    <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-primary">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
        <rect x="3" y="3" width="7" height="7" rx="1.5" fill="#fff" />
        <rect x="14" y="3" width="7" height="7" rx="1.5" fill="#fff" fillOpacity="0.55" />
        <rect x="3" y="14" width="7" height="7" rx="1.5" fill="#fff" fillOpacity="0.55" />
        <rect x="14" y="14" width="7" height="7" rx="1.5" fill="#fff" />
      </svg>
    </div>
  );
}

function ModePill({
  mode,
  source,
  backendUp,
  time,
}: {
  mode: DataMode;
  source?: DataSource;
  backendUp: boolean;
  time: string;
}) {
  const liveLabel = source === "modal" ? "Live · Modal" : source === "hwsched" ? "Live · store" : "Live";
  const state = !backendUp
    ? { dot: "bg-steel", text: "text-steel", bg: "bg-steel-weak", label: "Offline · demo" }
    : mode === "live"
      ? { dot: "bg-success", text: "text-success", bg: "bg-success-weak", label: liveLabel }
      : { dot: "bg-warning", text: "text-warning", bg: "bg-warning-weak", label: "Sample data" };
  return (
    <div className={cn("flex h-[38px] items-center gap-2 rounded-md px-3", state.bg)}>
      <span className={cn("h-2 w-2 rounded-full", state.dot)} />
      <div className="flex flex-col leading-none">
        <span className={cn("text-[12px] font-semibold", state.text)}>{state.label}</span>
        <span className="mt-0.5 font-mono text-[10px] font-medium text-muted">{time} UTC</span>
      </div>
    </div>
  );
}

export function Header({
  accounts,
  account,
  onAccount,
  mode,
  source,
  backendUp,
  generatedAt,
}: {
  accounts: AccountSummary[];
  account: string | null;
  onAccount: (id: string | null) => void;
  mode: DataMode;
  source?: DataSource;
  backendUp: boolean;
  generatedAt: string;
}) {
  const time = new Date(generatedAt).toLocaleTimeString("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    timeZone: "UTC",
  });

  return (
    <header className="sticky top-0 z-50 flex h-16 shrink-0 items-center justify-between border-b border-hair bg-surface px-7">
      <div className="flex items-center gap-7">
        <div className="flex items-center gap-[11px]">
          <LogoMark />
          <div className="flex flex-col gap-px">
            <span className="font-mono text-[16px] font-bold tracking-[-0.01em] text-ink">hwsched</span>
            <span className="text-[10px] font-semibold uppercase tracking-[0.12em] text-faint">
              Compute Scheduler
            </span>
          </div>
        </div>
        <div className="h-7 w-px bg-hair" />
        <AccountSwitcher accounts={accounts} value={account} onChange={onAccount} />
      </div>

      <div className="flex items-center gap-3.5">
        <label className="flex h-[38px] w-[230px] items-center gap-2 rounded-md border border-hair bg-surface-2 px-3">
          <Search className="h-[15px] w-[15px] text-faint" />
          <input
            placeholder="Search jobs, files, IDs…"
            className="w-full bg-transparent text-[13px] text-ink outline-none placeholder:text-faint"
          />
        </label>
        <ModePill mode={mode} source={source} backendUp={backendUp} time={time} />
        <Button variant="primary">
          <Plus className="h-[15px] w-[15px]" />
          New job
        </Button>
        <Avatar>
          <AvatarFallback>AK</AvatarFallback>
        </Avatar>
      </div>
    </header>
  );
}
