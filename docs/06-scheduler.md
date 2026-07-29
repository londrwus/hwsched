# 06 · Scheduler / Orchestrator

Four capabilities, shipped in this order (each builds on the previous). All of them honor the same two
invariants: **provider concurrency limits** (10 GPU / 100 containers / `.map` ≤1000 / 2k pending) and
the **budget guard**.

```
 Phase 1: on-demand   ──▶  Phase 2: priority queue  ──▶  Phase 3: cron/recurring  ──▶  Phase 4: DAG
 "run this now"            "queue, dispatch under          "run on a schedule"          "run a pipeline
                            caps + budget"                                               with dependencies"
```

## 1. On-demand runner (Phase 1)

The vertical slice. `run(spec)`:
1. profile → plan → cost → budget guard (dry-run stops here).
2. `provider.translate(plan, spec)` (chunk the fan-out to caps) → `submit`.
3. Poll `status`; stream `logs`; on finish, `collect_telemetry` → write `RunRecord`, reconcile ledger.
4. Return a `RunResult` (handle, plan, actual cost, outputs).

Even here, respect caps: a 5,000-task sweep on a 100-container cap runs in **waves**, not all at once.

## 2. Priority queue + dispatcher (Phase 2)

A local (persisted) queue for when you submit more than the free tier can run at once, or want to cap
spend rate.

- **Enqueue** JobSpecs with `priority` and `deadline`. Persisted in the store (survives restarts).
- **Dispatcher loop** admits jobs while (caps are **workspace-wide** — a single shared pool across all
  apps/functions, confirmed per-workspace):
  - `running_gpu + plan.gpu_count ≤ max_gpu_concurrency` (10),
  - `running_containers + plan.n_workers ≤ max_container_concurrency` (100),
  - `committed + est.high ≤ remaining budget`.
  - **Reserve headroom for out-of-band usage:** the 10-GPU/100-container pool is shared with any Modal
    jobs the user launches *outside* `hwsched`. Track one global workspace tally, and support a
    configurable `reserved_gpu` / `reserved_containers` buffer (or poll Modal for current workspace usage)
    so the dispatcher doesn't assume it owns the entire pool and trigger `ResourceExhausted`.
- **Ordering:** priority desc, then earliest-deadline-first (EDF); starvation guard bumps long-waiting
  low-priority jobs. Deadline-miss risk surfaced as a warning.
- **Admission control = backpressure:** rather than hit `ResourceExhausted`, the dispatcher holds jobs
  until slots free. This is the main defense against the hard caps.
- **Fairness:** optional per-"experiment"/tag concurrency share so one giant sweep doesn't hog all 10 GPUs.

State machine per job: `queued → admitted → submitted → running → {succeeded, failed, canceled}` with
`retrying` and `deferred` (budget/next-reset) sub-states.

## 3. Cron / recurring (Phase 3)

For nightly re-fits, weekly sweeps, periodic data pulls.
- A JobSpec with `schedule` becomes recurring. Two backends:
  - **Native Modal** (`modal.Cron`/`modal.Period`) — cheapest/simplest; **Starter allows 5 deployed cron
    jobs** (a hard cap → track usage, warn near it).
  - **hwsched-managed** — a long-lived local/Modal scheduler process that materializes a run per tick and
    pushes it through the normal plan→guard→submit path (no 5-cron limit, gets budget-awareness + right
    sizing per run). Prefer this once >5 schedules or when each tick needs re-planning.
- **Catch-up policy:** on a missed tick (machine asleep), choose `skip` (default) vs `run-once` vs
  `backfill`. Timezone explicit in config; store `last_run` per schedule for idempotency.
- Recurring runs still pass the budget guard **each tick** — a cron job can be auto-deferred if the month
  is nearly spent.

## 4. Dependency DAGs (Phase 4)

Multi-stage pipelines, e.g. `fetch_data → build_features → backtest_sweep → aggregate_report`.
- `depends_on` in the JobSpec forms edges; `outputs`/inputs pass artifacts (via provider Volume / a
  declared path). Build the DAG, **topologically order**, run independent branches in parallel (still
  under caps + budget).
- **Per-stage resources:** each node is its own JobSpec → each gets its own `ResourcePlan` (features on
  big-mem CPU, training on a GPU, aggregation on a tiny CPU box). This is a core value: *right hardware
  per stage*, not one size for the pipeline.
- **Failure semantics:** a failed node blocks its descendants; independent branches continue. Support
  `on_failure: {retry, skip_descendants, fail_fast}`. Partial DAG re-run from the failed node (skip
  already-succeeded, idempotent nodes).
- **Whole-DAG budget:** estimate the full DAG cost up front (sum of node `est.high`) and guard it before
  starting, so you don't get 80% through a pipeline and hit the wall.
- Keep the engine minimal; if it grows, the interface is designed so a real orchestrator (Prefect/Dagster)
  or Modal-native flow could back it later without changing JobSpecs.

## Cross-cutting behaviors

- **Idempotency:** before submit, check the store for a completed run with the same `idempotency_key`;
  skip (or return cached outputs) unless `--force`. Protects against double-spend on reruns.
- **Retries & failure classification:** classify errors as `transient` (capacity, preemption, timeout →
  retry, maybe on a different GPU/region) vs `deterministic` (bug, OOM-repeatable → don't burn budget
  retrying; OOM → retry once with the memory-escalation ladder, then fail). See [08](08-edge-cases.md).
- **Observability:** unified status view (`hwsched status`, `hwsched queue`), per-job logs, and a
  **cost/budget dashboard** (`hwsched budget`) — spend, committed, remaining, per-experiment breakdown.
- **Graceful shutdown:** on Ctrl-C / crash, in-flight handles + queue persist in the store so a restart
  reconnects rather than orphaning (and double-paying for) running containers.
- **Modal-native building blocks:** `modal.Queue`/`modal.Dict` can back the queue/DAG state if you want
  the scheduler itself to run serverlessly rather than on the user's laptop.
