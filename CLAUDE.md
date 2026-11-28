# CLAUDE.md — guide for future sessions

This repo builds **`hwsched`**, a provider-agnostic layer that decides *what compute to run* (GPU/CPU,
type, worker count, memory), *what it costs* against a budget, and *when/how to schedule it*, for
quant/trading/research workloads on serverless clouds (**Modal** first). Read
[docs/00-overview.md](docs/00-overview.md) then [docs/01-architecture.md](docs/01-architecture.md)
before writing code.

## Project state

- **Field-lessons layer landed (2026-11-28)** — [docs/12-field-lessons.md](docs/12-field-lessons.md):
  CPU pinned `cpu=(n, n)` by default; stall guard + connection-drop handling in `ModalProvider`;
  `providers/remote.py` call guards; live-bill reconciliation (`budget/billing.py`, `budget --live`);
  budget policies (`budget/policy.py`); fair-share leases (`scheduler/share.py`, `share`);
  content-versioned services + volume bundling; account pool + failover; result cache; per-job
  attribution; `doctor`. Account-level errors classify as `budget` (never retried). **427 tests
  (incl. dashboard) pass; ruff + import-linter clean.** Keep these invariants when you change the
  adapter: never emit an unpinned `cpu`, and never let a connection drop count as a task failure.
- **Phase 0 + Phase 1 implemented, Phase 2 in progress** (see [docs/09-roadmap.md](docs/09-roadmap.md)).
  The `hwsched` package has the full vertical slice: `JobSpec`/`ResourcePlan`/`Signals` pydantic models,
  rule-based **planner** (incl. Stage-2 history refinement), static-introspection **profiler**, **cost**
  estimator, **budget guard** + downgrade ladder, **ModalProvider** (validate/translate/submit — SDK
  lazily imported) and a **FakeProvider**, a SQLite **run store** + ledger, the **on-demand runner**, and
  the `plan`/`run`/`validate`/`budget`/`runs` **CLI** + Python API.
- **Phase 2 complete:** persisted `queue` table + `QueueEntry` (`hwsched/spec/queue.py`); `Dispatcher`
  (`hwsched/scheduler/dispatcher.py`) with admission control on `plan.concurrent_gpus`/
  `concurrent_containers` + budget (honors `reserved_*` headroom), priority -> EDF -> aging ordering,
  head-of-line backpressure (never `ResourceExhausted`, never priority inversion), non-blocking submit +
  `reap`; **failure classification + retry/escalation ladders** (`hwsched/failure.py`: `classify_failure`
  + `decide_retry`; transient/timeout/capacity/preemption retry to `spec.retries`, OOM walks the
  memory-escalation ladder then fails, `deterministic` never retries — invariant #3); CLI
  `submit`/`queue`/`dispatch`/`status`/`cancel` and Python `submit()`/`dispatch()`/`cancel()`.
  **253 tests pass; ruff clean.**
- **Runs end-to-end via `--provider fake`** (no creds): `python -m hwsched run examples/job-sweep.yaml
  --provider fake`, or `submit` + `dispatch`.
- **Live Modal path VERIFIED (2026-07-24):** `hwsched run examples/job-smoke.yaml --provider modal`
  ran a real CPU job end-to-end (plan -> cost -> budget -> deploy -> spawn -> poll -> telemetry ->
  reconcile), outcome `succeeded`. Two adapter fixes were needed and made: `@app.function(serialized=
  True)` (the runner is a closure) and `image.add_local_python_source(<entrypoint top pkg>)` (so the
  container can import the entrypoint). Smoke entrypoint is the dep-free top-level module `smoke_entry.py`
  (mounting the `hwsched` package would drag in pydantic, absent from the default image). `actual_cost`
  is `None` from Modal synchronously (reconciled from billing later, B2). **Follow-up (not yet done):**
  on-demand `run` uses `app.deploy()` and leaves a `deployed` app behind -- the adapter should stop it
  on completion or use an ephemeral app for waited runs (currently cleaned up manually via
  `modal app stop -y <id>`).
- **Phase 3 recurring scheduler landed:** `hwsched/scheduler/cron.py` (dep-free 5-field cron + period
  tokens), `Schedule` model + persisted `schedules` table, `RecurringScheduler` (`scheduler/recurring.py`)
  — each due fire is materialized (per-fire idempotency key) and enqueued on the priority queue so the
  dispatcher budget-/cap-checks every tick; catch-up `skip`/`run_once`/`backfill`. CLI
  `schedule add|list|tick|rm`; Python `schedule_add/list/tick/remove`. **288 tests pass; ruff clean.**
- **Phase 3 LLM-assisted planner landed:** `hwsched/planner/llm.py` — DeepSeek via stdlib HTTP (no SDK
  dep) behind an injectable `LLMClient`; `clamp_proposal` bounds the reply to [rule floor, caps] + budget,
  rejects unjustified/over-cost-delta upgrades, floors memory; silent fallback on any failure; runs on low
  confidence or forced via `--llm`; prompt/response saved on the RunRecord. Verified live vs DeepSeek.
  **302 tests pass; ruff clean.**
- **Phase 4 DAG engine landed:** `hwsched/scheduler/dag.py` `DagRunner` — `plan_dag` sums per-stage
  `est.high` and budget-guards the whole DAG before running (E3); `run_dag` executes the topological
  order with per-stage plans, failed-node-blocks-descendants + independent-branches-continue (E2),
  `on_failure` retry/skip_descendants/fail_fast, partial re-run via idempotent skips (D3). CLI `plan`/
  `run` auto-detect pipelines; Python `plan_pipeline`/`run_pipeline`. **322 tests pass; ruff clean.**
- **Core roadmap (Phases 0-4) is now functionally complete.** The polish/enhancement backlog in
  **[docs/11-backlog.md](docs/11-backlog.md)** is mostly cleared: **B1-B7 and B9 are done** (2026-07-24) —
  budget alerts + conservative mode (`hwsched/budget/alerts.py`), native-cron 5-slot tracking
  (`hwsched/scheduler/native_cron.py` + `native_crons` store table), DAG parallel branches
  (`DagRunner._run_parallel` via the dispatcher), DAG artifact passing (`JobSpec.inputs` +
  `providers/modal.py` volumes), pipeline-schedule wiring (`Schedule.spec: JobSpec|PipelineSpec`),
  per-task partial-sweep retry / D5 (`hwsched/scheduler/partial_retry.py`), Modal deployed-app cleanup
  (`Provider.cleanup` from `runner._finalize`; live-verify pending), and import-linter isolation
  (`include_external_packages` + `allow_indirect_imports`, `.github/workflows/ci.yml`). **Only B8 (a live
  Modal fan-out test — needs credentials) remains.** **360 tests pass; ruff clean; import-linter contract
  green.** Keep the invariants below on every phase.
- **Dashboard now serves REAL live-Modal data (2026-07-24).** `dashboard/backend` gained a live-Modal
  source: `modal_live.py` fetches real per-account month-to-date spend (`WorkspaceBillingSummary` +
  the stable `WorkspaceBillingReport`), running/deployed apps (`AppList`), and per-resource cost
  breakdown straight from each Modal workspace (creds in the git-ignored `accounts.json` as
  `token_id`/`token_secret`); `live.py` maps snapshots -> the same JSON contract, plus a new
  `/api/spend` endpoint and additive live fields (`source`, `data_source`, `spend_series`,
  `spend_by_resource`, `workspace`, app `environment`/`app_id`). Read-only: the Modal SDK is imported
  only in `modal_live.py` and only reads. Frontend wired through (KpiStrip real spend sparkline,
  new `SpendBreakdown` card, `Live · Modal` pill); verified end-to-end against 6 real Modal accounts
  incl. a live-running app.
  (Modal does not expose remaining prepaid balance via its API, so "remaining" = configured
  `monthly_budget_usd` − live spend.)
- **Dashboard sources are MERGED, not ranked (2026-07-24).** Modal and the hwsched store are
  joined per endpoint (`dashboard/backend/merge.py`) rather than modal *shadowing* the store —
  the old precedence meant a finished hwsched run appeared nowhere (gone from current jobs once
  its app stopped, absent from history because Modal's billing report lags a day). Modal stays
  authoritative for spend/live app state; the store supplies history, outcomes and plans. Apps
  named `hwsched-<job>` join to run records by name + nearest start time, so a row carries the
  hwsched outcome *and* the real Modal cost. Four live-Modal defects fixed alongside: `_ts` only
  parsed protobuf timestamps (current SDKs return floats, so every app time was `None`); the
  daily billing report omits the open day, so today billed $0 (now daily + hourly ≤7d split);
  Modal **rate-limits** `WorkspaceBillingReport` and the 12s refresher tripped it, silently
  blanking spend/history (now a 30-min TTL, closed days cached, one account at a time, last-good
  rows retained + a "spend data is stale" alert); and stopped apps were dropped from both tabs.
  The repo-default store is claimed by exactly one account (`accounts.store_owner_ids`, matched
  on the ambient Modal token) so its runs are not duplicated across every workspace.
  **Backend: 30 dashboard tests pass, ruff clean; frontend: tsc clean.**

## The user

- Runs backtests, strategy research, and ML in **Python**, on **Modal's $30/month Starter plan**.
- Wants to stop hand-asking an LLM "GPU or CPU? how many workers?" every time. This layer is that answer.
- The **$30 budget is tight and hard-stops** — treat cost-awareness as a correctness requirement, not a
  nicety. A plan that silently risks overspend is a bug.

## Non-negotiable design principles

1. **Provider-agnostic core.** Nothing outside `providers/` may import the Modal SDK or assume Modal.
   All provider specifics live behind the `Provider` interface ([docs/04-provider-adapter.md](docs/04-provider-adapter.md)).
2. **Transparent, deterministic core planner.** The rule-based planner must explain *why* it chose a
   plan (human-readable `rationale`). History/LLM only *refine within* rule + budget bounds; they never
   override the budget guard.
3. **Dry-run before spend.** Every path can produce a `ResourcePlan` + cost estimate **without launching**.
   `plan` and `run` share one code path; `run` = `plan` + submit.
4. **Budget is a hard ceiling.** The budget guard can *downgrade* or *refuse* a plan but must never be
   bypassed. Estimates use base rates **times a configurable safety multiplier** (Modal has region /
   preemptible multipliers — see [docs/reference/modal-facts.md](docs/reference/modal-facts.md)).
5. **Idempotent & reproducible.** Same JobSpec + same inputs ⇒ same plan; don't silently re-run
   identical completed jobs; pin images and seeds.
6. **Respect provider limits.** Free-tier caps (10 GPU / 100 containers, `.map` ≤1000, 2k pending
   inputs) are enforced by the scheduler, not discovered by crashing.

## Facts, not memory

- **Never quote Modal pricing/limits from memory.** Use [docs/reference/modal-facts.md](docs/reference/modal-facts.md);
  if a number there is marked `(verify)` and it matters, web-check it and update the file (bump as-of date).

## Conventions (once code exists)

- Python ≥ 3.11. Type-hinted. Prefer `pydantic` for the JobSpec/ResourcePlan schemas.
- Package layout mirrors the components in [docs/01-architecture.md](docs/01-architecture.md):
  `hwsched/{spec,profiler,planner,cost,budget,providers,scheduler,store,cli}`.
- Keep the rule-based planner **pure and unit-testable** (no I/O): `signals -> ResourcePlan`.
- Config via `hwsched.toml` + env for secrets; never commit credentials (see `.gitignore`).

## When given a task

- Locate it in the roadmap phase; if it jumps ahead, say so and propose the smaller slice first.
- If a design doc is ambiguous or contradicted by a new requirement, **update the doc in the same
  change** — the docs are the contract.
- No emoji in code. Match surrounding style. Tests alongside any planner/cost logic (it's the risky part).
