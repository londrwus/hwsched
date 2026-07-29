# 08 · Edge cases & failure modes

The catalog of things that go wrong and how `hwsched` must handle each. Grouped by theme. Each is a
design requirement, not a nice-to-have — several map directly to test cases.

## A. Sizing errors

| # | Case | Handling |
|---|------|----------|
| A1 | **OOM — memory underestimated** (biggest one). | Retry once with the **memory-escalation ladder** (e.g. ×1.5, ×2.5); classify as `oom`; if it repeats, fail with a clear message and record so history sizes it correctly next time. Never infinite-retry OOM (burns budget). |
| A2 | **GPU chosen but ~0% utilized.** | History flags low `gpu_util` → next plan downgrades to CPU; surface "this ran on a GPU at 3% util, CPU would be ~4× cheaper." |
| A3 | **CPU chosen but workload actually needs GPU** (slow, timeout). | Timeout/duration signal → suggest GPU on next run; static import check should have caught it (add the framework to the GPU-import list). |
| A4 | **Over-provisioned** (too many cores/workers, low util). | Right-size down from history util; don't pay for idle cores. |
| A5 | **Under-provisioned workers → misses deadline.** | Deadline-miss telemetry → planner widens pool next time (within budget); warn at plan time if fan-out can't meet the deadline. |
| A6 | **Model bigger than any affordable GPU.** | Refuse with explanation; suggest gradient checkpointing / smaller batch / multi-GPU cost; don't silently pick a $6/hr B200. |

## B. Budget & cost

| # | Case | Handling |
|---|------|----------|
| B1 | **Monthly $30 nearly exhausted.** | Enter conservative mode at 95% (min_cost, no GPU upgrades, no keep-warm); defer non-urgent jobs to next reset. |
| B2 | **Estimate too optimistic → real cost higher.** | Guard uses `est.high` + `SAFETY_MULT` + reserve; reconcile ledger against provider-reported usage; correct drift. |
| B3 | **Concurrent jobs collectively exceed budget** (each fits alone). | `committed` accounting: reserve `est.high` on submit; guard sees committed + spent, not just spent. |
| B4 | **Runaway sweep draining budget mid-run.** | Per-run `max_usd` kill switch + global `--max-spend`; scheduler polls in-flight cost and cancels over-cap jobs. |
| B5 | **Modal cost multipliers (region/preemptible) surprise the estimate.** | Confirmed values (non-preemptible 3×, region 1.5–1.75×) live in `capabilities()`; default to 1.0 (planner keeps batch work preemptible + region-agnostic) and only apply when the JobSpec opts in — so multipliers are explicit, never a surprise. Never run non-preemptible or region-pinned without reflecting it in the estimate. |
| B6 | **Credit resets mid-run / billing window boundary.** | Ledger keyed to Modal's reset date; don't double-count across windows; reconcile. |
| B7 | **User wants to exceed $30 deliberately** (added a card). | Config `allow_overage: true` + explicit higher `monthly_budget_usd`; still guard against runaways. |

## C. Provider limits & capacity

| # | Case | Handling |
|---|------|----------|
| C1 | **Sweep exceeds `.map` ≤1000 concurrent / 2k pending.** | Chunk + **wave**; use `.spawn` (1M pending) for large async sweeps; never emit a plan that hits `ResourceExhausted`. |
| C2 | **10 GPU / 100 container concurrency cap hit.** | Dispatcher admission control queues excess; backpressure, not crashes. |
| C3 | **Requested GPU type unavailable / capacity error.** | Fallback GPU list (`gpu=["H100","A100","L40S"]`); or queue and retry; or downgrade. Classify as transient. |
| C4 | **5-cron-job Starter limit reached.** | Track deployed crons; switch to hwsched-managed scheduler beyond 5; warn near the cap. |
| C5 | **Preemption / spot interruption mid-job.** | Retries on transient; encourage checkpointing for long jobs; resume from checkpoint if the entrypoint supports it. |
| C6 | **Per-function 25k total input ceiling.** | Split very large sweeps across multiple function invocations/apps. |
| C7 | **>2 GPUs → long scheduling waits.** | Warn; prefer a bigger single GPU; factor wait time into duration estimate. |

## D. Execution & correctness

| # | Case | Handling |
|---|------|----------|
| D1 | **Job times out** (default 300s bites long backtests). | Planner sets `timeout` from estimate (not the 300s default); on timeout, classify + suggest larger timeout or chunking. |
| D2 | **Transient vs deterministic failure.** | Classify: transient (capacity/preemption/network) → retry (maybe new GPU/region); deterministic (exception/OOM-repeatable) → don't burn budget retrying. |
| D3 | **Duplicate submission / accidental rerun.** | `idempotency_key` (hash of spec+inputs+image+code version); skip completed identical jobs or return cached outputs unless `--force`. |
| D4 | **Non-deterministic results across runs.** | Reproducibility: pin `image`, record seeds/versions in `RunRecord`; expose a "reproduce this run" command. |
| D5 | **Partial sweep failure** (30 of 1000 tasks fail). | Report per-task outcomes; retry only failed tasks; don't rerun the 970 that succeeded (idempotent chunks). |
| D6 | **Data missing / wrong path / stale.** | `validate()` checks `data.source` reachability at plan time; fail fast before spending. |
| D7 | **Secret/credential missing.** | Validate required `secrets` exist in the provider store before submit. |

## E. Orchestration & scheduling

| # | Case | Handling |
|---|------|----------|
| E1 | **Missed cron tick (laptop asleep, using hwsched-managed).** | Catch-up policy: `skip`/`run-once`/`backfill`; store `last_run`; timezone explicit. |
| E2 | **DAG node fails mid-pipeline.** | Block descendants, continue independent branches; `on_failure` policy; resume from failed node (skip succeeded idempotent nodes). |
| E3 | **DAG cost blows up partway through.** | Estimate whole-DAG `est.high` and guard **before** starting; abort early if the pipeline can't afford to finish. |
| E4 | **Crash/Ctrl-C with jobs in flight.** | Persist handles + queue in the store; on restart reconnect to running containers (don't orphan + double-pay). |
| E5 | **Queue starvation** (low-priority job never runs). | Aging bump; EDF within priority; per-experiment fairness share. |
| E6 | **Circular / missing `depends_on`.** | Validate DAG is acyclic and all deps resolve at submit; clear error. |

## F. Data & overhead

| # | Case | Handling |
|---|------|----------|
| F1 | **Data upload/egress time & cost ignored.** | Include upload time in duration estimate when `locality=upload`; prefer Volumes / co-located data; note egress. |
| F2 | **Cold start dominates for short/frequent jobs.** | Batch small tasks into fewer containers (bigger `chunk_size`); consider keep-warm only if frequent + latency-sensitive (bills idle). |
| F3 | **Tiny job: cloud overhead > compute.** | Recommend local execution or batching; a `--local` runner for trivial jobs. |
| F4 | **Huge dataframe won't fit affordable RAM.** | Shard by symbol/date or switch to streaming/polars-lazy; refuse the single-giant-box plan. |

## G. Planner-trust & LLM

| # | Case | Handling |
|---|------|----------|
| G1 | **LLM proposes an over-sized / hallucinated plan.** | Clamp to `[rule floor, provider caps]` and budget; upgrades need justification + cost-delta cap; advisory only. |
| G2 | **LLM output malformed / times out.** | Strict schema; on failure fall back to rule-engine plan silently; log for audit. |
| G3 | **User distrusts the choice.** | Every plan carries a `rationale` + `confidence`; `plan` (dry-run) shows it before any spend; `resources.*` overrides always win. |
| G4 | **Novel workload, no history, ambiguous code.** | Low confidence → conservative CPU default + recommend dry-run + optionally invoke LLM stage; ask for a hint. |

## H. Multi-provider & portability (forward-looking)

| # | Case | Handling |
|---|------|----------|
| H1 | **Provider outage.** | Fail clearly; (future) failover to another adapter for the same abstract plan. |
| H2 | **Provider changes pricing/limits.** | All numbers live in `capabilities()`/`reference/*-facts.md`; one-place update; `(verify)` markers force re-check. |
| H3 | **Plan field a provider can't honor** (e.g. no preemptible). | `translate` must declare unsupported fields; `validate` rejects rather than silently dropping. |

---

## Cross-cutting invariants (must always hold)

1. **Never exceed the budget guard.** No code path bypasses it.
2. **Never exceed provider caps by crashing.** Chunk/queue instead.
3. **Never infinite-retry a deterministic failure.** Classify first.
4. **Never silently run a partial or downgraded job.** Record it in `rationale`; require opt-in for scope cuts.
5. **Never orphan a running container.** Persist handles; reconnect on restart.
6. **Always be dry-runnable.** A plan + cost can be produced without spending a cent.
7. **Always explain.** Every plan states why; every downgrade states the tradeoff.
