# 09 · Roadmap

Build in thin vertical slices. Each phase is independently useful and ends with something the user can
actually run. **Do not build breadth before Phase 1 works end-to-end.**

## Phase 0 — Scaffolding (small)
- Package skeleton per [01-architecture.md](01-architecture.md): `hwsched/{spec,profiler,planner,cost,budget,providers,scheduler,store,cli}`.
- `JobSpec` + `ResourcePlan` + enums as pydantic models ([02](02-job-spec.md)).
- `config.py` (`hwsched.toml` + env), `FakeProvider` for tests, CI with import-linter (no Modal import
  outside `providers/`), ruff + mypy + pytest.
- **Exit:** `hwsched validate examples/job-sweep.yaml` parses and echoes a normalized spec.

## Phase 1 — On-demand vertical slice (the MVP) ⭐
The core value: *JobSpec → right-sized, costed, submitted run on Modal, no manual guessing.*
- **Rule-based planner** ([03](03-resource-planner.md) Stage 1) for all WorkloadTypes ([07](07-workload-hardware-map.md)).
- **Static introspection** (imports + data `stat`) and **declared hints** as signals.
- **Cost estimator** + **budget guard** with the downgrade ladder ([05](05-cost-and-budget.md)).
- **ModalProvider**: capabilities, validate, translate (incl. `.map` fan-out chunking), submit, status,
  logs, collect_telemetry ([04](04-provider-adapter.md)).
- **Run store** (SQLite) writing `RunRecord` + ledger.
- CLI `plan` (dry-run: plan + cost + rationale) and `run`; Python `plan()`/`run()` ([10](10-interfaces.md)).
- **Exit:** `hwsched run examples/job-sweep.yaml` sizes a CPU sweep, shows cost, runs it on Modal under
  budget, records telemetry. `hwsched plan …` previews without spending.

## Phase 2 — Learn + queue
- **History refinement** ([03](03-resource-planner.md) Stage 2): p95 memory, util-based device
  downgrade, measured `$/task` estimates, timeout tuning. **[done — Phase 1]**
- **Priority queue + dispatcher** ([06](06-scheduler.md) §2): admission control under GPU/container caps
  + budget; persistence; EDF + aging. **[done]** Persisted `queue` table + `QueueEntry`; `Dispatcher`
  admits on `concurrent_gpus`/`concurrent_containers` + budget with `reserved_*` headroom; priority ->
  EDF -> aging order; head-of-line backpressure (no priority inversion); non-blocking submit + `reap`.
  CLI `submit`/`queue`/`dispatch`/`status`/`cancel`; Python `submit()`/`dispatch()`/`cancel()`.
- **Idempotency** [done — Phase 1] + **failure classification + retry/escalation ladders**. **[done]**
  `hwsched/failure.py`: `classify_failure` (message/exit-code/hint -> `ErrorClass`) + `decide_retry`;
  the dispatcher retries `transient`/`timeout`/`capacity`/`preemption` up to `spec.retries`, walks the
  **OOM memory-escalation ladder** (`scheduler.oom_memory_ladder`, default x1.5/x2.5 of original) then
  fails, and **never retries `deterministic`** (invariant #3). Providers surface `error_message`;
  ModalProvider classifies real failures.
- `hwsched queue`, `hwsched status`, `hwsched budget` dashboards. **[done]**
- **Exit: MET** — submit 50 jobs; system runs them within caps and budget, right-sizing from history,
  never hitting `ResourceExhausted` or overspending; transient failures retry, OOM escalates memory,
  deterministic failures fail fast. (Per-task retry of a partial sweep — D5 — is deferred to a later
  slice; today a partial-failure job is retried at the job level.)

## Phase 3 — Recurring + LLM assist
- **Cron/recurring** ([06](06-scheduler.md) §3): native Modal cron for ≤5 simple schedules;
  hwsched-managed scheduler with per-tick planning + budget for the rest; catch-up policy. **[done —
  hwsched-managed]** `hwsched/scheduler/cron.py` (dep-free 5-field cron + period tokens),
  `Schedule` model + persisted `schedules` table, `RecurringScheduler.add/due/tick`: each due fire is
  materialized (per-fire idempotency key) and **enqueued on the priority queue**, so the dispatcher
  budget-/cap-checks every tick (auto-defers when broke); catch-up `skip`/`run_once`/`backfill`. CLI
  `schedule add|list|tick|rm`; Python `schedule_add/list/tick/remove`. *Native Modal cron flows through
  the existing submit path (a spec with `schedule` deploys `modal.Cron`/`Period`); the 5-slot Starter
  cap tracking is still **[todo]**.*
- **LLM-assisted planner** ([03](03-resource-planner.md) Stage 3), fully guardrailed; used on low
  confidence or on request. **[done]** `hwsched/planner/llm.py`: DeepSeek via stdlib HTTP (no SDK dep),
  behind an injectable `LLMClient`; strict JSON schema; `clamp_proposal` bounds the reply to
  [rule floor, caps] + budget, rejects unjustified/over-cost-delta upgrades, floors memory at the rule
  sizing; silent fallback to the rule plan on any parse/network failure; prompt+response recorded on the
  RunRecord. Runs on `confidence < planner.llm_confidence_threshold` or forced via `--llm`. *Verified
  live against DeepSeek (2026-07-24): it kept the CPU rule plan for a generic job rather than upgrading.*
- **Alerts** at 50/80/95% budget; conservative mode automation. **[done — B1/B2]** `hwsched/budget/
  alerts.py` emits one-time threshold-crossing alerts proactively on `run`/`dispatch`/`schedule tick`
  (before/after ledger transition, no persisted alert-set); conservative mode (>= `budget
  .conservative_fraction`, default 95%) forces `min_cost`, suppresses GPU/LLM upgrades in the planner and
  defers low-priority queued jobs in the dispatcher. Native-cron 5-slot tracking landed too (B2):
  `hwsched/scheduler/native_cron.py` + a `native_crons` store table refuse a 6th deploy and steer to
  `schedule add`.
- **Exit:** a nightly re-fit runs on schedule, re-planned and budget-checked each night; low-confidence
  novel jobs get an LLM proposal clamped to safe bounds. **[met]** (Scheduling + LLM both in; alerting is
  the remaining polish.)

## Phase 4 — Pipelines (DAGs)
- **DAG engine** ([06](06-scheduler.md) §4): `depends_on`, per-stage resource plans, artifact passing,
  whole-DAG budget guard, partial re-run, failure policies. **[done — core]** `hwsched/scheduler/dag.py`
  `DagRunner`: `plan_dag` sums per-stage `est.high` and guards the whole DAG **before** running (E3);
  `run_dag` executes `PipelineSpec.topological_order()`, each node with its own ResourcePlan; a failed
  node blocks its descendants while independent branches continue (E2); `on_failure` =
  retry / skip_descendants(default) / fail_fast; partial re-run resumes from the failed node via
  idempotent skips (D3). CLI `plan`/`run` auto-detect a pipeline; Python `plan_pipeline`/`run_pipeline`.
  *Follow-ups landed (B3/B4/B5):* independent branches now run **in parallel** through the dispatcher's
  admission control (`DagRunner._run_parallel`); a downstream node receives its upstream deps' `outputs`
  as `inputs` (`JobSpec.inputs`), with Modal Volumes materialized in `providers/modal.py`; and a
  `PipelineSpec` can be registered on the recurring scheduler (`schedule add`) to run the whole DAG per
  due fire through the whole-DAG budget guard.
- **Exit:** `fetch → features → backtest_sweep → report` runs as one command; each stage on its own
  right-sized hardware; a mid-pipeline failure resumes from the failed node. **[met]** (verified via
  `hwsched run examples/pipeline-dag.yaml`.)

> **Deferred polish from Phases 2–4** was captured as tasks **B1–B9** in
> [11-backlog.md](11-backlog.md). As of 2026-07-24 **B1–B7 and B9 are done** (budget alerts +
> conservative mode, native-cron 5-slot tracking, DAG parallel branches + artifact passing +
> pipeline scheduling, per-task partial-sweep retry, Modal deployed-app cleanup, import-linter
> isolation). Only **B8** (a live Modal fan-out test — needs credentials) remains.

## Phase 5+ — Enhancements (backlog, prioritize later)
- **Multi-provider cost arbitrage:** second adapter (e.g. RunPod/Lambda/SkyPilot-backed) + meta-planner
  picking cheapest-that-meets-deadline ([04](04-provider-adapter.md) deferred section).
- **Result caching / memoization** of expensive deterministic backtests (skip recompute).
- **Checkpointing helpers** for preemptible long jobs (resume after interruption).
- **Cost forecasting** for a whole sweep before running; "what-if" objective comparison
  (min_cost vs min_time side by side).
- **Bin-packing** many tiny tasks into shared containers automatically.
- **TUI / web dashboard**; **Slack/email budget alerts**.
- **Local runner** (`--local`) for trivial/dev jobs to save cloud overhead.
- **Agent/tool interface**: expose `plan()`/`run()` as an LLM tool so an agent can size + launch work.
- **Reproduce-run** command; experiment tagging + cost attribution reports.

## Guiding principles for sequencing
- Every phase keeps the **budget guard** and **provider caps** invariants ([08](08-edge-cases.md)).
- Prefer **deterministic core** first; history and LLM are refinements, never prerequisites.
- Ship the **dry-run/plan** path in Phase 1 — trust is built by showing the decision + cost before spend.
