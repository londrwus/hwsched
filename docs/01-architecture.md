# 01 · Architecture

## Design tenets

- **Thin core, fat edges.** The core is a pure function `signals -> ResourcePlan`. Everything with I/O
  (providers, store, LLM, telemetry) is a plug at the edge.
- **Provider-agnostic.** Only `providers/` knows about Modal. The rest speaks in abstract
  `ResourcePlan` + `Capabilities` terms.
- **Everything is dry-runnable.** `plan()` never launches; `run()` = `plan()` + `submit()`.
- **Budget is a gate, not a hint.** The budget guard sits between plan and submit and can veto.

## Component map

```
                          ┌──────────────────────────────────────────────────────────┐
                          │                        hwsched                            │
                          │                                                           │
  user code / CLI ─JobSpec▶  spec ──▶ profiler ──▶ planner ──▶ budget guard ──▶ scheduler ──▶ providers ─▶ Modal
                          │   │          │            │             │              │             │        │
                          │   │      signals:     ResourcePlan   cost est.     on-demand /   translate   submit/
                          │   │      static +     (+rationale,   vs budget     queue / cron  plan→native  status/
                          │   │      history +     confidence)   → ok/downgrade / DAG         config      logs/cancel
                          │   │      declared                    /refuse                                   │
                          │   │                                                                            │
                          │   └────────────────────────── run store (telemetry) ◀───────────────────────┘
                          │                                     │                                          
                          │                          plan vs actual usage, cost, outcome                   
                          │                                     │                                          
                          │                              feeds right-sizing ─▶ planner (history signal)     
                          └──────────────────────────────────────────────────────────┘
```

## Modules

Proposed package layout (`hwsched/`). Each maps to a doc.

| Module            | Responsibility                                                             | Doc |
|-------------------|----------------------------------------------------------------------------|-----|
| `spec/`           | `JobSpec`, `ResourcePlan`, enums (WorkloadType, Device) — pydantic models. | [02](02-job-spec.md) |
| `profiler/`       | Gather **signals**: static introspection, history lookup, declared hints.  | [03](03-resource-planner.md) |
| `planner/`        | `signals -> ResourcePlan`: rule engine + history refine + LLM (guardrailed).| [03](03-resource-planner.md) |
| `cost/`           | Pricing model per provider; `ResourcePlan -> cost + duration estimate`.     | [05](05-cost-and-budget.md) |
| `budget/`         | Monthly + per-job budget tracking; guard that ok/downgrades/refuses a plan. | [05](05-cost-and-budget.md) |
| `providers/`      | `Provider` interface + `ModalProvider`: capabilities, translate, submit.    | [04](04-provider-adapter.md) |
| `scheduler/`      | On-demand runner, priority queue, cron, DAG engine. Honors limits+budget.   | [06](06-scheduler.md) |
| `store/`          | Run store: persist plans, telemetry, budget ledger (SQLite/JSON; Modal opt).| [05](05-cost-and-budget.md), [06](06-scheduler.md) |
| `cli/` + `api.py` | CLI (`hwsched …`) and Python entrypoints (`plan`, `run`, decorator).        | [10](10-interfaces.md) |
| `config.py`       | Load `hwsched.toml` + env; provider creds; defaults; safety multiplier.     | [10](10-interfaces.md) |

## Key data objects

- **`JobSpec`** — declarative *what to run*: entrypoint, `workload_type`, params/grid, data hints,
  optional resource overrides, fan-out, deadline/priority, budget, retries/timeout, schedule, `depends_on`,
  provider preference. Full schema in [02](02-job-spec.md).
- **`Signals`** — normalized inputs to the planner: `{declared, static, history}` — merged view of what
  the user said, what the code/data imply, and what past runs measured.
- **`ResourcePlan`** — the decision: `device`, `gpu_type`, `gpu_count`, `cpu_cores`, `memory_mib`,
  `ephemeral_disk_mib`, `n_workers`/`max_containers`, `chunking`, `timeout`, `retries`, `region`,
  `preemptible`, `est_cost_usd`, `est_duration_s`, `confidence`, `rationale`, `provider`.
- **`Capabilities`** — what a provider offers: GPU catalog + prices, concurrency caps, limits, regions.
- **`RunRecord`** — telemetry: the plan used + measured `peak_mem`, `cpu_util`, `gpu_util`, `duration`,
  `actual_cost`, `outcome`, `error_class`. Feeds history + budget ledger.

## End-to-end flow (on-demand run)

1. **Load JobSpec** (CLI file / Python object / decorator).
2. **Profile** → build `Signals` (declared hints + static introspection + history for this job signature).
3. **Plan** → rule engine produces a base `ResourcePlan` with rationale; history refines it; optional LLM
   proposal is clamped to rule/budget bounds; result carries `confidence`.
4. **Cost** → estimate `est_cost_usd` / `est_duration_s` using the provider's pricing model × safety
   multiplier.
5. **Budget guard** → compare to remaining monthly budget + per-job cap → `ok` | `downgrade` (re-plan
   cheaper) | `refuse` (explain).
6. **(Dry-run stops here** and prints the plan + cost.)
7. **Provider adapter** → `translate(plan)` to Modal-native config, enforce provider limits (chunk the
   sweep to ≤1000 `.map`, ≤10 GPU, ≤100 containers), **submit**.
8. **Scheduler** → for on-demand, run now; else enqueue / schedule / place in DAG.
9. **Telemetry** → on completion, write `RunRecord`, update budget ledger and history.

## What lives where (guardrails)

- **Pure & unit-testable, no I/O:** `spec/`, `planner/` rule engine, `cost/` pricing math, `budget/` policy.
- **I/O boundary:** `providers/`, `store/`, `profiler/` (history lookup, file stat, LLM call), `scheduler/`.
- **Testing seam:** a `FakeProvider` implementing `Capabilities`/`submit` lets the whole flow run without
  touching Modal. Ship it in Phase 1 for tests + local dry-run demos.

## Extensibility seams

- **New provider** → add a `Provider` subclass; register it. (See [04](04-provider-adapter.md).)
- **New workload type** → add an enum value + a rule branch + a row in
  [07-workload-hardware-map.md](07-workload-hardware-map.md).
- **New sizing strategy** → add a `Signal` source or a planner refinement stage; keep the rule engine as
  the deterministic floor.
- **New scheduler mode** → the queue/cron/DAG are additive layers over the on-demand runner.
