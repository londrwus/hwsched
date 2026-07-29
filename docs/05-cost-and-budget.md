# 05 · Cost estimation & the Budget Guard

The user's plan **hard-stops at $30/month**. So cost is not reporting — it's a **gate**. Two pieces:
the **cost estimator** (how much will this plan cost?) and the **budget guard** (are we allowed to spend
it?). Plus the **run store / ledger** that tracks actual spend.

## Cost estimator

`estimate_cost(ResourcePlan) -> CostEstimate`, provider-specific but same shape everywhere.

**Formula (Modal, per container-second):**
```
per_worker_rate = gpu_usd_per_s(gpu_type)·gpu_count
                + cpu_usd_per_core_s·cpu_cores
                + mem_usd_per_gib_s·memory_gib
effective_rate  = per_worker_rate × region_multiplier × preemptible_multiplier × SAFETY_MULT
est_duration_s  = per_task_time × chunk_size × waves      # from history if available, else analytic
est_cost        = effective_rate × est_duration_s × n_workers   (+ cold_start_overhead·n_workers)
```

Key rules:
- **Multipliers are conditional, and default to 1.0.** Modal's default execution is **preemptible at
  base rate with no region pin** — so `region_multiplier = preemptible_multiplier = 1.0` unless the
  JobSpec opts in. Raise `preemptible_multiplier = 3.0` only when `preemptible=false` (guaranteed
  execution), and `region_multiplier = 1.5–1.75` only when `region=` is set. They stack. Because the
  planner defaults batch quant work to preemptible + no region, most jobs estimate at base rate.
  See [reference/modal-facts.md §1.3](reference/modal-facts.md).
- **Still fold in a configurable `SAFETY_MULT`** (default ~1.2) so estimates lean conservative against
  cold-start/duration error — this is separate from the provider multipliers.
- **Prefer measured *runtime*, re-priced at current rates.** History supplies a measured **per-task
  runtime** (`mean_task_time_s`), which the estimator prices with the **current** plan's rates +
  region/preemptible multipliers. It must **never** be treated as a frozen `$/task` total: a job
  `signature` deliberately excludes hardware/preemptible/region, so a rolled-up dollar amount would hide
  a later non-preemptible (3×) or region (1.75×) or bigger-GPU choice and let the guard approve an
  overspend (invariant 1). Runtime is config-independent; the price is always recomputed.
- **Include overheads:** cold-start seconds **per container** (`≈ min(n_workers, invocations)`, not per
  chunk), data-upload/egress time if `data.locality = upload`, and any keep-warm (`min_containers`) idle cost.
- **Return a range**, not a point: `(low, expected, high)`. The width is the **measured relative
  dispersion** (coefficient of variation of per-task runtime) once there are ≥3 runs, else it widens with
  the planner's confidence. `SAFETY_MULT` is a **floor on `high`** either way (`safety_multiplier ≥ 1.0`),
  so `high ≥ expected` always. Show all three in dry-run.

`CostEstimate(low, expected, high, breakdown={gpu, cpu, mem, overhead}, duration_s, assumptions=[...])`.

## Budget guard

State: a **ledger** (see store) tracking `spent_this_month`, `committed` (in-flight jobs' estimates),
and config `monthly_budget_usd` (default 30), `reserve_usd` (safety buffer, default a few $), plus
per-job `budget.max_usd`.

**Decision** on a costed plan:
```
remaining = monthly_budget_usd - spent_this_month - committed - reserve_usd
cap       = min(remaining, job.budget.max_usd or ∞)
if est.high <= cap:            APPROVE
elif can_downgrade(plan):      DOWNGRADE → re-plan cheaper (see ladder) and re-check
else:                          REFUSE with explanation + cheapest feasible alternative + est
```

- Compare against **`est.high`** (conservative), not `expected` — don't approve a job that *might* blow
  the budget.
- **Commit-on-submit, reconcile-on-finish:** when a job is submitted, add its `est.high` to `committed`;
  when it completes, replace with `actual_cost`. Prevents concurrent jobs from collectively overspending.
- **Alerts / thresholds:** warn at 50%/80%/95% of monthly budget; at 95% enter a **conservative mode**
  (min_cost objective, no GPU upgrades, no keep-warm) automatically.
- **Kill switch:** a hard per-run `max_usd` and a global `--max-spend` so a runaway sweep can't drain the
  month. The scheduler polls in-flight cost and can cancel a job exceeding its cap.

## Downgrade ladder (used by guard + planner Stage 4)

Applied in order until the plan fits (each step re-estimated):
1. Enable `preemptible` (if not already) — biggest saver, needs retries.
2. Smaller/cheaper GPU that still fits memory: H100→A100→L40S→A10→L4→T4.
3. GPU → CPU (if `gpu_util` history is low or workload is CPU-friendly).
4. Fewer workers / larger chunks (slower, cheaper) — trades wall-clock for $.
5. Trim scope: cap `n_tasks` (e.g. coarser sweep grid) — **only with explicit user opt-in**; otherwise
   refuse rather than silently run a partial sweep.
6. Defer: queue the job for next month's budget reset (if not deadline-bound).

Every downgrade is recorded in the plan's `rationale` so the user sees the tradeoff that was made.

## Run store & ledger

Local-first, simple, provider-agnostic. Default: **SQLite** (or JSON lines) under `.hwsched_runs/`;
optionally mirrored to a **Modal Volume/Dict** for cross-machine use.

Tables/collections:
- **`runs`** (`RunRecord`): job name, signature, plan used, `peak_mem`, `cpu_util`, `gpu_util`,
  `duration`, `actual_cost`, outcome, `error_class`, timestamps, provider, handle. → history + audit.
- **`ledger`**: monthly spend rows; `spent_this_month` = sum of `actual_cost` in the current billing
  window; `committed` = sum of in-flight estimates. Reset logic keyed to Modal's monthly credit reset.
- **`signatures`**: rolled-up stats per job signature (p95 mem, mean $/task, mean duration) for fast
  history refinement without scanning all runs.

**Reconciliation:** periodically compare ledger `spent_this_month` against the provider's own reported
usage (if the adapter can fetch it) and correct drift — estimates are never perfectly accurate.

## Why conservative-by-default

With only $30 and a hard stop, the cost of *underestimating* (job killed mid-run, budget blown, lost
compute) is much higher than the cost of *overestimating* (occasionally queue/downgrade a job that would
have fit). So: estimate with `est.high`, keep a reserve, and prefer refuse/downgrade over optimistic
approval. The user can always override a specific job with a higher `budget.max_usd`.
