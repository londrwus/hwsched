import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, SlidersHorizontal } from "lucide-react";
import { Header } from "./components/Header";
import { KpiStrip } from "./components/KpiStrip";
import { JobsTable } from "./components/JobsTable";
import { JobDetail } from "./components/JobDetail";
import { BudgetByAccount } from "./components/BudgetByAccount";
import { SchedulesCard } from "./components/SchedulesCard";
import { SpendBreakdown } from "./components/SpendBreakdown";
import { Button } from "./components/ui/button";
import { Skeleton } from "./components/ui/skeleton";
import {
  getAccounts,
  getHealth,
  getJobs,
  getRuns,
  getSchedules,
  getSpend,
  getSummary,
} from "./lib/api";

/** Parse a `#/job/<account>/<appId>` hash route. */
function parseJobHash(hash: string): { account: string; appId: string } | null {
  const m = hash.match(/^#\/job\/([^/]+)\/(.+)$/);
  if (!m) return null;
  return { account: decodeURIComponent(m[1]), appId: decodeURIComponent(m[2]) };
}

type JobsTab = "current" | "history";

export default function App() {
  const qc = useQueryClient();
  const [account, setAccount] = useState<string | null>(null);
  const [hash, setHash] = useState(window.location.hash);

  useEffect(() => {
    const onHash = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const route = parseJobHash(hash);
  const jobsTab: JobsTab = hash === "#/history" ? "history" : "current";
  const setJobsTab = (t: JobsTab) => {
    window.location.hash = t === "history" ? "#/history" : "";
  };
  const openJob = (accountId: string, appId: string) => {
    window.location.hash = `#/job/${encodeURIComponent(accountId)}/${encodeURIComponent(appId)}`;
  };
  const closeJob = () => {
    window.location.hash = "";
  };

  const health = useQuery({ queryKey: ["health"], queryFn: getHealth, refetchInterval: 20_000 });
  const accounts = useQuery({ queryKey: ["accounts"], queryFn: getAccounts, refetchInterval: 30_000 });
  const summary = useQuery({
    queryKey: ["summary", account],
    queryFn: () => getSummary(account ?? undefined),
    refetchInterval: 10_000,
  });
  const jobs = useQuery({
    queryKey: ["jobs", account],
    queryFn: () => getJobs({ account: account ?? undefined, limit: 50 }),
    refetchInterval: 8_000,
  });
  const runs = useQuery({
    queryKey: ["runs", account],
    queryFn: () => getRuns({ account: account ?? undefined, limit: 100 }),
    refetchInterval: 20_000,
  });
  const schedules = useQuery({
    queryKey: ["schedules", account],
    queryFn: () => getSchedules(account ?? undefined),
    refetchInterval: 30_000,
  });
  const spend = useQuery({
    queryKey: ["spend", account],
    queryFn: () => getSpend(account ?? undefined),
    refetchInterval: 15_000,
  });

  const acctList = accounts.data ?? [];
  const selectedName = account ? acctList.find((a) => a.id === account)?.name : null;
  const backendUp = health.data?.backendUp ?? false;
  const mode = health.data?.mode ?? "sample";
  const source = health.data?.source;
  const hasSchedules = (schedules.data?.schedules.length ?? 0) > 0;

  const refresh = () => qc.invalidateQueries();

  return (
    <div className="min-h-screen bg-bg text-ink">
      <Header
        accounts={acctList}
        account={account}
        onAccount={setAccount}
        mode={mode}
        source={source}
        backendUp={backendUp}
        generatedAt={health.data?.generated_at ?? new Date().toISOString()}
      />

      {route ? (
        <JobDetail accountId={route.account} appId={route.appId} onBack={closeJob} />
      ) : (
        <main className="mx-auto flex w-full max-w-[1520px] flex-col gap-[22px] px-7 pb-12 pt-6">
          {/* title row */}
          <div className="flex items-end justify-between">
            <div className="flex flex-col gap-1.5">
              <h1 className="text-[26px] font-extrabold tracking-[-0.02em] text-ink">Overview</h1>
              <p className="text-[13px] font-medium text-muted">
                {selectedName
                  ? `What's running right now in ${selectedName}`
                  : "What's running right now across all your Modal accounts"}
              </p>
            </div>
            <div className="flex items-center gap-2.5">
              <Button variant="outline" size="sm" onClick={refresh} className="h-9">
                <RefreshCw className={`h-3.5 w-3.5 ${summary.isFetching ? "animate-spin" : ""}`} />
                Refresh
              </Button>
              <Button variant="outline" size="sm" className="h-9">
                <SlidersHorizontal className="h-3.5 w-3.5" />
                Filters
              </Button>
            </div>
          </div>

          {/* KPI strip */}
          {summary.data ? (
            <KpiStrip summary={summary.data} accountCount={account ? 1 : acctList.length || 1} source={source} />
          ) : (
            <div className="flex gap-4">
              {[0, 1, 2, 3].map((i) => (
                <Skeleton key={i} className={`h-[132px] ${i === 0 ? "flex-[1.5]" : "flex-1"}`} />
              ))}
            </div>
          )}

          {/* content split */}
          <div className="flex flex-col items-start gap-6 xl:flex-row">
            <div className="w-full min-w-0 flex-1">
              {jobs.data ? (
                <JobsTable
                  jobs={jobs.data}
                  runs={runs.data}
                  accounts={acctList}
                  onOpenJob={openJob}
                  tab={jobsTab}
                  onTab={setJobsTab}
                />
              ) : (
                <Skeleton className="h-[560px] w-full" />
              )}
            </div>
            <div className="flex w-full shrink-0 flex-col gap-6 xl:w-[360px]">
              {summary.data ? (
                <BudgetByAccount summary={summary.data} accounts={acctList} />
              ) : (
                <Skeleton className="h-[260px] w-full" />
              )}
              {spend.data ? (
                <SpendBreakdown spend={spend.data} />
              ) : (
                <Skeleton className="h-[300px] w-full" />
              )}
              {hasSchedules && schedules.data && <SchedulesCard data={schedules.data} />}
            </div>
          </div>

          <footer className="pt-2 text-center text-[11px] font-medium text-faint">
            hwsched · read-only view of jobs, budget and schedules across Modal workspaces
          </footer>
        </main>
      )}
    </div>
  );
}
