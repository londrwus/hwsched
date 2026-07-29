# 03 · Resource Planner — how hardware is chosen

The planner is the brain: **`Signals -> ResourcePlan`**. It is layered by *trust*, so the system is
transparent and safe even before history or an LLM are involved.

```
   Profiler builds Signals                Planner (layered)                    Guard
   ┌───────────────────┐     ┌──────────────────────────────────────┐   ┌──────────────┐
   │ declared (JobSpec)│     │ 1. Rule engine   → base ResourcePlan  │   │ provider caps│
   │ static (code/data)│ ──▶ │ 2. History refine→ adjust size/count  │──▶│ + budget     │──▶ final plan
   │ history (past runs)│    │ 3. LLM propose   → within rule bounds │   │ clamp/veto   │
   └───────────────────┘     └──────────────────────────────────────┘   └──────────────┘
        each stage is optional and only ever tightens toward correctness; the rule engine is the floor
```

## Stage 0 — Signals (the Profiler)

The profiler produces a normalized `Signals` object by merging three sources (later sources refine, never
silently override, earlier hard pins):

- **Declared** — from the JobSpec: `workload`, `framework`, `precision`, `data.*`, `params`/`n_tasks`,
  and any `resources.*` overrides (**hard pins**).
- **Static introspection** (no execution) — best-effort, cheap:
  - Parse the entrypoint module's imports → GPU frameworks (`torch`, `tensorflow`, `jax`, `cupy`,
    `cudf`, `xgboost[gpu]`) vs CPU (`pandas`, `numpy`, `polars`, `vectorbt`, `cvxpy`, `numba`).
  - `stat()` the `data.source` (or local files) → real `size_gb` if not declared.
  - Count the `params` grid → `n_tasks`. Detect `.map`/loops for parallelism shape.
  - Detect obvious memory needs (e.g. "load full parquet into pandas" → mem ≈ 3–10× file size).
- **History** — look up prior `RunRecord`s by `job signature` (name + workload + framework + rounded
  data size). Provides measured `peak_mem`, `cpu_util`, `gpu_util`, `duration`, `actual_cost`.

Confidence is **data-driven**: it starts from binary signal facts (entrypoint resolved, known framework,
not `generic`) and adds a history term scaled by **how many** past runs there are (saturating `n/(n+3)`)
and **how consistent** they were (`1 − CV`). One noisy run barely moves it; many tight runs move it a lot.
This matters because confidence sets the analytic cost range the budget guard gates on.

## Stage 1 — Rule engine (deterministic core, always runs)

A transparent decision tree that maps `Signals -> ResourcePlan` with a written `rationale`. This is the
**floor**: it must produce a sane, safe, budget-respecting plan on its own. Full per-workload rules live
in [07-workload-hardware-map.md](07-workload-hardware-map.md); the shape:

```
if resources.device pinned:            use it (validate against caps)
elif workload in {ml_train_dnn, ml_train_rl} or GPU framework imported:
        device = gpu
        gpu_type = smallest GPU whose memory ≥ model+batch estimate, ordered by $/perf:
                   T4 → L4 → A10 → L40S → A100-40 → A100-80 → H100 …
        gpu_count = 1 unless model too big (then escalate; warn: >2 GPU = long waits)
elif workload == ml_train_trees:
        device = cpu (many cores); switch to gpu only if data.rows > ~5M AND gpu-hist requested
elif workload in {param_sweep, walk_forward, monte_carlo, vectorized_backtest, event_backtest}:
        device = cpu, embarrassingly parallel
        per-worker: cpu 1–2 cores, memory ≈ f(data.size_gb, framework)
        n_workers = fan-out sizing (below)
elif workload in {feature_eng, etl}:
        device = cpu, memory-heavy (size for peak dataframe); few big workers or streaming
elif workload == inference:
        device from model (GPU for DNN, CPU for trees); consider @batched + concurrency
else generic:
        device = cpu, 1 worker, conservative memory; low confidence → recommend dry-run
```

**Fan-out sizing** (for parallel workloads), objective-aware and limit-aware:
- `n_tasks` from grid; `chunk_size` chosen so each container runs long enough to amortize cold start
  (target per-container runtime ≈ 30–120s, tunable).
- `n_workers = min(ceil(n_tasks / chunk_size), max_parallel, provider GPU/container cap, .map ≤1000)`.
- Objective knob:
  - `min_time` → more workers (up to caps/budget), fastest wall-clock.
  - `min_cost` / `max_throughput` → fewer, cheaper workers; bigger chunks; prefer preemptible.
  - `balanced` → knee of the cost/time curve, then clamp to deadline + budget.

**Memory sizing** heuristics: start from history if present; else `data.size_gb × framework factor`
(pandas ~5×, polars ~2×, streaming ~1×) with a floor; round up to provider granularity; leave headroom
to avoid OOM (the #1 failure — see [08](08-edge-cases.md)).

Output: a `ResourcePlan` with `confidence` and a plain-English `rationale` (e.g. *"CPU: no GPU framework
imported; param_sweep of 18 tasks → 6 workers × 3 tasks, 2 cores / 4 GB each; balanced objective under 1h
deadline; est $0.31 / ~14 min"*).

## Stage 2 — History refinement (right-sizing)

If `RunRecord`s exist for this signature (each refinement is **skipped when the user hard-pinned that
field** via `resources.*`/`timeout` — pins always win):
- **Memory:** set to `p95(peak_mem) × 1.15` headroom (fixes chronic over/under-provisioning). Skipped if
  `resources.memory_gb` is pinned.
- **Device:** if past GPU jobs showed `gpu_util < ~15%`, downgrade to CPU. Skipped if `resources.device`
  is pinned.
- **Timeout:** `timeout = p95(duration) × 1.5`, and only ever **raised**, never shrunk into a premature
  kill. Skipped if the JobSpec pins `timeout`.
- **Cost/runtime:** feed the measured **per-task runtime** to the cost estimator, which re-prices it at
  the current plan's rates + multipliers (see [05](05-cost-and-budget.md)) — never a frozen `$/task`.
Refinement only moves the plan toward what actually happened; it records *why* in the rationale.

## Stage 3 — LLM-assisted proposal (optional, guardrailed)

**Model: DeepSeek** (e.g. `deepseek-chat` for the structured proposal; `deepseek-reasoner` if deeper
reasoning is wanted). Chosen for low cost — apt since this stage runs only on low-confidence jobs. Access
via the DeepSeek API; key from `DEEPSEEK_API_KEY` (never committed). The provider is pluggable, but
DeepSeek is the default.

Replaces the user's current ad-hoc "ask an LLM." Used when confidence is low (novel workload, no history,
ambiguous code) **or** explicitly requested. The model receives: the Signals, the rule-engine plan, the
provider capabilities, and the remaining budget; it returns a **structured** proposed plan + reasoning.
**Hard guardrails:**
- The LLM's plan is **clamped** to `[rule-engine floor, provider caps]` and **cannot** exceed the budget
  guard — it may only pick within the safe envelope (e.g. choose L4 vs A10, chunk size, worker count).
- Any GPU-type upgrade beyond the rule engine's choice requires a stated justification and is capped by
  cost delta.
- Its output is **advisory**; on parse failure/timeout, fall back to the rule-engine plan silently.
- Use **DeepSeek** with a strict JSON schema (DeepSeek supports JSON-mode / structured output); log the
  prompt+response in the RunRecord for audit. Keep the call cheap and bounded (short prompt, low tokens).

## Stage 4 — Budget & capability clamp (always)

The final plan passes through the **budget guard** ([05](05-cost-and-budget.md)) and **provider
capability check** ([04](04-provider-adapter.md)):
- Enforce provider limits: GPU/container concurrency, `.map` ≤1000, 2k pending inputs → **chunk** the
  sweep, don't crash.
- If `est_cost > remaining budget` or `> job.budget.max_usd`: try **downgrade** (cheaper GPU, fewer
  workers, preemptible, CPU) and re-estimate; if still over, **refuse** with an explanation and the
  cheapest feasible alternative.

## The ResourcePlan (output)

```python
ResourcePlan(
    provider="modal",
    device="cpu" | "gpu",
    gpu_type=None | "T4" | "A100-80GB" | ["L4","A10"],   # ordered fallbacks
    gpu_count=0,
    cpu_cores=2.0, memory_mib=4096, ephemeral_disk_mib=0,
    n_workers=6, chunk_size=3, max_containers=6,          # fan-out
    timeout_s=900, retries=2, region=None, preemptible=True,
    est_cost_usd=0.31, est_duration_s=840, confidence=0.82,
    rationale="…human-readable why…",
    signals_digest="…for reproducibility/audit…",
)
```

## Testing the planner

- The rule engine is **pure**: table-driven unit tests `Signals -> expected ResourcePlan` per workload.
- Golden tests for the example specs in `examples/`.
- A `FakeProvider` supplies capabilities so tests never hit Modal.
- History refinement tested with synthetic `RunRecord` sets (over- and under-provisioned cases).
- LLM stage tested with a stub that returns fixed/malformed JSON to prove clamping + fallback.
