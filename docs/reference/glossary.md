# Glossary

- **JobSpec** — declarative description of *what* to run and its constraints. Input to `hwsched`.
  ([02](../02-job-spec.md))
- **Signals** — normalized planner input merging *declared* (JobSpec), *static* (code/data
  introspection), and *history* (past runs). ([03](../03-resource-planner.md))
- **Planner** — `Signals -> ResourcePlan`; layered rule engine → history refine → LLM (guardrailed).
- **ResourcePlan** — the decision: device, GPU type/count, cores, memory, workers, chunking, timeout,
  cost/duration estimate, confidence, rationale.
- **Rule engine** — deterministic decision tree; the transparent *floor* of the planner.
- **Right-sizing** — adjusting resources from measured historical utilization.
- **Provider / adapter** — a cloud backend behind the `Provider` interface (Modal first).
- **Capabilities** — a provider's GPU catalog, prices, concurrency caps, and limits; the only thing the
  core reads about a provider.
- **Cost estimator** — `ResourcePlan -> CostEstimate(low, expected, high, breakdown, duration)`.
- **Budget guard** — gate between plan and submit; approves / downgrades / refuses against remaining
  budget. ([05](../05-cost-and-budget.md))
- **Downgrade ladder** — ordered cost-reduction steps (preemptible → cheaper GPU → CPU → fewer workers →
  scope → defer).
- **Ledger** — running record of `spent_this_month` + `committed` (in-flight estimates) vs monthly budget.
- **Committed** — reserved cost of submitted-but-unfinished jobs; prevents concurrent overspend.
- **Run store** — persisted `RunRecord`s + ledger + per-signature stats (SQLite/JSONL/Modal).
- **RunRecord** — telemetry for one run: plan used + actual mem/util/duration/cost/outcome.
- **Idempotency key** — hash(spec + inputs + image + code version); dedups reruns.
- **Fan-out / `.map`** — parallel execution of many tasks (Modal `.map`/`.starmap`/`.spawn`); capped at
  1000 concurrent inputs.
- **Chunking** — grouping tasks per container so each runs long enough to amortize cold start.
- **Cold start** — time to boot a container + load image/weights before work begins.
- **Keep-warm** — `min_containers > 0`; avoids cold starts but bills while idle.
- **Preemptible / spot** — cheaper interruptible compute; needs retries/checkpointing.
- **Admission control / backpressure** — dispatcher holding jobs until GPU/container slots + budget free,
  instead of hitting `ResourceExhausted`.
- **DAG** — dependency graph of JobSpecs (`depends_on`), each node right-sized independently.
- **Objective** — optimization target: `balanced` (default) / `min_cost` / `min_time` / `max_throughput`.
- **Safety multiplier** — conservative padding on cost estimates so the guard leans toward not
  overspending.
- **Starter plan** — Modal's free tier: $30/mo credit, 10 GPU / 100 container concurrency, 5 crons.
  ([reference/modal-facts.md](modal-facts.md))
