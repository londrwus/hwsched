# 10 · Interfaces — CLI, Python API, config

Three ways in, one core. All parse into the same `JobSpec` and go through the same
plan → cost → guard → submit path. **`plan` and `run` differ only in whether they submit.**

## CLI

```bash
# Preview: size + cost + rationale, no spend (the trust builder)
hwsched plan examples/job-sweep.yaml
hwsched plan examples/job-sweep.yaml --objective min_cost --json

# Run on-demand
hwsched run examples/job-sweep.yaml
hwsched run examples/job-sweep.yaml --dry-run          # alias for plan
hwsched run examples/job-sweep.yaml --max-spend 2.00   # per-invocation kill switch
hwsched run examples/job-sweep.yaml --force            # ignore idempotency cache

# Queue / schedule (Phase 2+)
hwsched submit job.yaml --priority 10                  # enqueue
hwsched queue                                          # show queued/running/done
hwsched status <job|handle>                            # detail + logs tail
hwsched cancel <job|handle>

# Budget & telemetry
hwsched budget                                         # spent / committed / remaining, by experiment
hwsched runs --last 20                                 # recent RunRecords (plan vs actual)
hwsched reproduce <run-id>                             # re-run with pinned image/seed/spec

# Recurring / pipeline (Phase 3/4)
hwsched schedule job.yaml --cron "0 8 * * *"
hwsched run pipeline-dag.yaml                          # DAG spec
```

Global flags: `--provider`, `--config`, `--json` (machine-readable output for scripting/agents),
`--verbose`.

Exit codes: `0` ok; `2` refused by budget guard (with cheapest alternative on stderr); `3` validation
error; `4` provider/capacity error.

## Python API

```python
import hwsched as hw

spec = hw.JobSpec(
    name="sma-crossover-sweep",
    entrypoint="strategies.sma:run",
    workload="param_sweep",
    params={"fast": [5, 10, 20], "slow": [50, 100, 200]},
    data={"size_gb": 2.0},
    deadline="1h",
)

plan = hw.plan(spec)          # ResourcePlan — no spend
print(plan.rationale, plan.est_cost_usd, plan.confidence)

result = hw.run(spec)         # plan + budget guard + submit; blocks or returns handle
print(result.actual_cost, result.outputs)
```

Decorator sugar (wraps a Python function as an entrypoint + spec):

```python
@hw.schedule(workload="param_sweep", data_gb=2.0, deadline="1h")
def run(fast, slow, symbol):
    ...

run.sweep(fast=[5, 10, 20], slow=[50, 100, 200], symbol=["BTCUSDT", "ETHUSDT"])
# → builds a JobSpec, plans, guards, and fans out on the chosen hardware
```

Design rules:
- `plan()` is **pure-ish** (reads history/static signals, no submit) so it's safe to call anywhere,
  including from an LLM agent as a tool.
- `run()` returns a `RunResult` with `handle`, `plan`, `actual_cost`, `outputs`, `status`.
- Everything is typed; `JobSpec`/`ResourcePlan`/`RunResult` are the public surface.

## Config (`hwsched.toml`)

```toml
[general]
provider = "modal"
objective = "balanced"                 # balanced | min_cost | min_time | max_throughput

[budget]
monthly_usd = 30.0                     # Modal Starter credit
reserve_usd = 3.0                      # safety buffer kept unspent
per_job_max_usd = 5.0                  # default cap; overridable per JobSpec
safety_multiplier = 1.2                # conservative cost padding
allow_overage = false                  # true only if a card is attached and you accept charges
alert_thresholds = [0.5, 0.8, 0.95]

[planner]
target_container_seconds = 60          # chunk sizing target (amortize cold start)
use_history = true
use_llm = false                        # Phase 3; guardrailed
llm_provider = "deepseek"              # LLM for the guardrailed proposal stage
llm_model = "deepseek-chat"            # cheap; or "deepseek-reasoner" for harder cases
# DEEPSEEK_API_KEY comes from env — NEVER commit it (see .gitignore)

[modal]
# credentials come from env / `modal token` — NEVER commit tokens here
# default execution is preemptible + region-agnostic = BASE rate (leave these unset)
# region = "us-east"                   # setting a region adds a 1.5–1.75x multiplier
# preemptible = true                   # false => 3x non-preemptible multiplier

[store]
backend = "sqlite"                     # sqlite | jsonl | modal
path = ".hwsched_runs/runs.db"
```

Precedence: **CLI flags > JobSpec fields > `hwsched.toml` > built-in defaults.** Secrets/credentials
come from the environment or the provider's own auth (`modal token`), never from committed config
(see `.gitignore`).

## Output contract (for humans and agents)

`plan`/`run --json` emit a stable JSON: `{spec, plan, cost:{low,expected,high,breakdown}, budget:{remaining,
decision}, rationale, confidence}`. This is the surface an LLM agent or CI would consume — keep it stable
and versioned.
