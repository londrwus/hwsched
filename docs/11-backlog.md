# 11 · Backlog — polish & enhancements (post-Phase-4)

The core roadmap (**Phases 0–4**) in [09-roadmap.md](09-roadmap.md) is functionally complete and tested
(**360 tests, ruff clean, import-linter contract green**; live-verified against Modal + DeepSeek). What
remains is **polish and enhancements** — deferred deliberately, none of it on the critical path.

Each item below is written to be picked up **standalone in a future session**: it says what, why, which
files, and *done-when*. Ordered roughly by value for the tight **$30/month** budget. Every item must keep
the [08-edge-cases.md](08-edge-cases.md) invariants (budget guard, provider caps, classify-before-retry,
never orphan a container, always dry-runnable, always explain).

A one-line session prompt like *"do backlog item B1 in docs/11-backlog.md"* should be enough to start.

## Status (updated 2026-07-24)

**B1–B7 and B9 are DONE.** Only **B8** (live Modal fan-out test) remains — it needs live Modal
credentials to run and is verification, not code. Per-item status:

| Item | Status | Landed in |
|------|--------|-----------|
| B1 budget alerts + conservative mode | **done** | `hwsched/budget/alerts.py`, guard/runner/dispatcher/recurring wiring; `tests/test_alerts.py` |
| B2 native-cron 5-slot tracking | **done** | `hwsched/scheduler/native_cron.py`, `NativeCron` store table, runner admission; `tests/test_native_cron.py` |
| B3 DAG parallel branches | **done** | `DagRunner._run_parallel` routes ready nodes through the `Dispatcher`; `tests/test_dag_parallel.py` |
| B4 DAG artifact passing | **done** | `JobSpec.inputs`, `DagRunner._with_upstream_inputs`, `providers/modal.py` volume mounts; `tests/test_dag_artifacts.py` |
| B5 pipeline schedule wiring | **done** | `Schedule.spec: JobSpec\|PipelineSpec`, `RecurringScheduler._run_pipeline_fire`; `tests/test_recurring_pipeline.py` |
| B6 per-task partial retry (D5) | **done** | `hwsched/scheduler/partial_retry.py`, dispatcher reap/apply hooks, per-run failure snapshot in `FakeProvider`; `tests/test_partial_retry.py` |
| B7 Modal deployed-app cleanup | **done (code); live verify pending** | `Provider.cleanup` hook fired from `runner._finalize`, `ModalProvider.cleanup` via `modal app stop`; `tests/test_cleanup.py` |
| B8 live Modal fan-out test | **todo** | needs creds; see below |
| B9 import-linter isolation | **done** | `include_external_packages` + `allow_indirect_imports` in pyproject, `.github/workflows/ci.yml`; `tests/test_import_linter.py` |
| B10 field-lessons layer (docs/12) | **done (code); live verify pending** | `providers/{remote,service,volume_sync,accounts}.py`, `budget/{billing,policy}.py`, `scheduler/share.py`, `store/result_cache.py`, `cost/attribution.py`, `doctor.py`; `tests/test_field_*.py` |
| B11 wire policies into the guard/dispatcher | **todo** | see below |
| B12 live verify of the field layer | **todo** | needs creds; see below |

---

## B1 — Proactive budget alerts + conservative-mode automation  ·  small  ·  Phase 3
**Why:** the $30 hard-stops; the user should be warned *before* they hit it, and the system should get
conservative near the ceiling automatically (docs/05, docs/08 B1).

**What exists:** `config.budget.alert_thresholds = [0.5, 0.8, 0.95]`; `cmd_budget` (hwsched/cli/main.py)
already prints `ALERT: past X%`; `LedgerState.used_fraction` (hwsched/store/base.py); the budget guard
already computes `conservative_mode` in `GuardOutcome` (hwsched/budget/guard.py) at ≥95%.

**What to add:**
- Emit alerts *proactively* on `run`/`dispatch`/`schedule tick` when a spend crosses a threshold — not
  only when the user runs `budget`. Put the threshold-crossing check in one place (e.g. a
  `hwsched/budget/alerts.py` helper taking a `LedgerState`) and call it from the runner/dispatcher.
- Conservative-mode automation at ≥95%: force `min_cost` objective, no GPU upgrades, no LLM upgrades,
  defer non-urgent (low-priority) jobs to next reset. Thread `conservative_mode` from the guard into the
  planner/dispatcher so it actually changes behavior, not just a flag.

**Done when:** crossing 50/80/95% surfaces a one-time alert on the next command; at ≥95% new GPU/LLM
upgrades are refused and low-priority queued jobs auto-defer; unit tests drive a ledger past each
threshold and assert the alert + the conservative clamp. Keep it in the deterministic core (no I/O).

---

## B2 — Native Modal cron: track the 5-deployed-cron Starter cap  ·  small  ·  Phase 3 (docs/08 C4)
**Why:** Starter allows only **5 deployed cron jobs**; exceeding it fails at deploy. hwsched should track
usage and warn near the cap, and steer to the hwsched-managed scheduler beyond 5.

**What exists:** a JobSpec with `schedule` already deploys `modal.Cron`/`modal.Period` via the normal
submit path (hwsched/providers/modal.py `_native_config`/`_to_function_kwargs`); `caps.cron_limit = 5`
(hwsched/constants.py); the hwsched-managed scheduler (hwsched/scheduler/recurring.py) has no such cap.

**What to add:** count deployed native crons (query Modal app list, or track locally in the store); warn
at 4/5; refuse a 6th native-cron deploy with a clear message that points to `schedule add`
(hwsched-managed). Surface count in `hwsched schedule list`.

**Done when:** deploying a 6th native cron is refused with guidance; `schedule list` shows native-cron
usage `n/5`; a test with a stubbed count asserts the warn+refuse.

---

## B3 — DAG: run independent branches in parallel  ·  medium  ·  Phase 4 (docs/06 §4)
**Why:** today `DagRunner.run_dag` (hwsched/scheduler/dag.py) executes the topological order **serially**.
Independent branches could run concurrently under caps + budget for wall-clock wins.

**What to add:** schedule ready nodes (all deps succeeded) concurrently instead of one-by-one — either by
**enqueuing ready nodes onto the priority queue** and letting the existing `Dispatcher` admit them under
caps/budget (preferred — reuses admission control), or a bounded local executor. Respect the failure
rules already implemented (failed node blocks descendants; fail_fast aborts).

**Done when:** a diamond DAG (`a → {b,c} → d`) runs b and c concurrently; caps are never exceeded (assert
via a holding provider like `tests/test_dispatcher.py::HoldingProvider`); failure semantics unchanged.
Consider routing DAG execution through the dispatcher so there's one admission-control path.

---

## B4 — DAG: first-class artifact passing between stages  ·  medium  ·  Phase 4 (docs/06 §4)
**Why:** cross-node data currently flows only through each node's declared `outputs` volume paths
(e.g. `volume://pipeline/features`); the engine records them but does nothing structural. Real pipelines
want a downstream stage to *receive* upstream outputs.

**What to add:** thread an artifact context through `run_dag` — map each node's `outputs` to the inputs of
its dependents (by convention or an explicit `inputs:` map on JobSpec), and materialize Modal Volumes in
the provider so bytes actually flow. Keep it provider-agnostic in the core; volume specifics live in
`providers/modal.py`.

**Done when:** a two-stage pipeline where stage 2 reads stage 1's output runs live on Modal via a shared
Volume; a fake-provider test asserts the context wiring (stage 2's spec sees stage 1's output path).

---

## B5 — Wire a pipeline `schedule` into the recurring scheduler  ·  small  ·  Phase 3+4
**Why:** `PipelineSpec` has a `schedule` field (see `examples/pipeline-dag.yaml`: `"0 6 * * *"`) but the
recurring scheduler (hwsched/scheduler/recurring.py) only handles single JobSpecs today.

**What to add:** let `schedule add` accept a PipelineSpec; on each due tick, materialize + run the whole
DAG (via `DagRunner`) through the budget guard. Reuse the per-fire idempotency-key approach so a re-tick
is safe.

**Done when:** `schedule add examples/pipeline-dag.yaml` registers it; a `schedule tick` at/after the due
time runs the DAG once; catch-up policies behave as for single jobs; tests cover due + budget-defer.

---

## B6 — Per-task retry of a partial sweep (D5)  ·  medium  ·  Phase 2 (docs/08 D5)
**Why:** when 30 of 1000 fan-out tasks fail, hwsched currently retries the **whole job**. It should retry
only the failed tasks and not rerun the 970 that succeeded (idempotent chunks).

**What exists:** `Outcome.partial`, `RunRecord.n_failed_tasks`; the dispatcher's `_on_failure`
(hwsched/scheduler/dispatcher.py) classifies + retries at the **job** level.

**What to add:** on a `partial` outcome, identify failed task indices/inputs (needs the provider to report
per-task failures — extend `collect_telemetry`/`JobStatus`), and re-submit only those as a follow-up run.
Requires per-task idempotency so succeeded chunks aren't rerun.

**Done when:** a fake provider that fails a subset of tasks drives a retry that re-runs only the failed
subset; the ledger reflects only the retried tasks' cost.

---

## B7 — Modal adapter: clean up deployed apps after on-demand runs  ·  small  ·  Phase 1 hardening
**Why:** `ModalProvider.submit` (hwsched/providers/modal.py) uses `app.deploy()` so FunctionCall handles
outlive the process (docs/08 E4) — but a one-shot `run` then leaves a **`deployed`** app behind, eating a
deployed-app slot. Found during the 2026-07-24 live smoke test; cleaned up manually with
`modal app stop -y <id>`.

**What to add:** for a *waited* on-demand run, stop the app on completion (or use an **ephemeral**
`app.run()` context); keep the deploy-for-durability path only when the caller detaches (dispatcher
`max_wait_s=0`). Don't reintroduce the orphan risk E4 guards against.

**Done when:** `hwsched run <job> --provider modal` leaves no lingering `deployed` app after a synchronous
completion; the detached (queue) path still reconnects via `reap`. (Verify live on a real workspace.)

---

## B8 — Live Modal fan-out test (`.map`/spawn, multiple tasks, waves)  ·  small  ·  Phase 1 verification
**Why:** the 2026-07-24 live smoke ran a **single** task. The chunking/waves/spawn path
(`translate` + `submit` in hwsched/providers/modal.py) has never run live.

**What to add:** a small multi-task spec (e.g. `smoke_entry:square` over `params`/`n_tasks` ~10) run live;
verify chunks fan out, results collect, telemetry/reconcile hold. Keep it cheap (CPU, `--max-spend`).

**Done when:** a >1-task job runs live on Modal, all tasks succeed, telemetry reconciles; note actual cost.

---

## B9 — Make import-linter enforce provider isolation in CI  ·  tiny  ·  infra
**Why:** the `[tool.importlinter]` "no modal SDK outside providers/" contract (pyproject.toml) **does not
actually run** — it needs `include_external_packages = true`, and once enabled it flags the *intended*
lazy `api → providers → providers.modal → modal` imports (import-linter counts transitive/function-level
imports). The runtime guard `tests/test_provider_isolation.py` currently carries the invariant.

**What to add:** either (a) restructure so `providers/__init__.py` doesn't transitively import
`providers.modal` at module import (lazy `get_provider`), then enable `include_external_packages`; or
(b) switch the contract to a `layers`/`independence` shape that tolerates the lazy import; or (c) formally
document that the runtime test is the enforcement and drop the misleading contract.

**Done when:** CI has a *green, meaningful* static check for provider isolation, or the dead contract is
removed with a note.

---

### Bigger backlog
Longer-horizon ideas (multi-provider cost arbitrage, result caching, checkpointing, `--local` runner,
TUI/dashboard, agent tool interface, reproduce-run) live in **[09-roadmap.md](09-roadmap.md) Phase 5+**.


---

## B11 — Wire the field policies into the guard and dispatcher  ·  medium
**Why:** `budget/policy.py` and `budget/billing.py` are tested library code, but `BudgetGuard`
and the `Dispatcher` do not call them yet. Today only `hwsched budget --live` uses the bill.

**What to add:**
- `runner`/`dispatcher`: build the `LedgerState` through `billing.reconcile` when the provider
  has `billed_usd` (cache the reader per process; fall back loudly).
- Priority reserve: a `JobSpec.priority` at or above `[budget] reserve_priority` may spend
  `reserve_usd`; other jobs are refused by `check_reserve`. Optionally size `reserve_usd` with
  `priority_reserve` from the run history.
- `LaneCaps` keyed by a new `JobSpec.lane` tag, with `[budget] caps_override_path`.
- Settle at the actual or billed cost, never at the padded estimate (L5).
- `Dispatcher` sizes fan-out with `ShareBoard` when `modal.fair_share` is on.

**Done when:** a job below the reserve priority is refused when it would eat into the reserve; a
raise in the override file reaches a running dispatcher on its next tick; tests cover both.

## B12 — Live verify of the field layer  ·  small  ·  needs creds
- `hwsched budget --live` against a real workspace: compare with the Modal dashboard.
- A job with `timeout_s=30` whose function sleeps past it: the stall guard cancels it and the
  ladder re-runs it. Check that no call is left running (`modal app list`).
- Two `hwsched run`s at once with `fair_share = true`: `hwsched share` shows two leases, and
  `max_containers` adds up to the cap or less.
- `push_bundle_modal` with 300 small files: one call, all files present after `vol.commit()`.
