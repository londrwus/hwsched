# 02 · JobSpec — the declarative job description

The **JobSpec** is the single input to `hwsched`. It says **what to run and the constraints**, never the
hardware directly (that's the planner's job) — though it allows optional overrides for when you know
better. Expressed as YAML/TOML (CLI) or a pydantic model (Python). Everything except `entrypoint` and
`workload` has a sensible default so a minimal spec is tiny.

## Minimal example

```yaml
name: sma-crossover-sweep
entrypoint: strategies.sma:run          # "module:function" (or "path/to/script.py:function")
workload: param_sweep                   # drives resource heuristics
params:                                  # the sweep grid → fanned out across workers
  fast: [5, 10, 20]
  slow: [50, 100, 200]
  symbol: [BTCUSDT, ETHUSDT]
data:
  size_gb: 2.0
deadline: 1h                             # soft target; planner balances cost vs speed to hit it
```

## Full field reference

### Identity & entrypoint
| Field         | Type   | Default | Meaning |
|---------------|--------|---------|---------|
| `name`        | str    | required| Human/id label; used for dedup + telemetry keys. |
| `entrypoint`  | str    | required| `module:function` or `script.py:function` to invoke per task. |
| `args`/`kwargs`| any   | `{}`    | Static args passed to every invocation. |
| `image`       | str/ref| default | Container image or requirements ref; pin for reproducibility. |
| `env`         | map    | `{}`    | Non-secret env vars. Secrets go via `secrets` (names only, never values). |
| `secrets`     | list   | `[]`    | Named secrets to attach (provider secret store). |

### Workload classification (drives sizing)
| Field         | Type   | Default | Meaning |
|---------------|--------|---------|---------|
| `workload`    | enum   | required| One of the WorkloadType values below. The primary sizing signal. |
| `framework`   | str    | auto    | Optional hint (`vectorbt`, `xgboost`, `pytorch`, `lightgbm`, `cvxpy`…) to sharpen rules. |
| `precision`   | enum   | auto    | `fp32`/`fp16`/`bf16` — affects GPU memory + which GPU suffices. |

**WorkloadType enum** (see [07-workload-hardware-map.md](07-workload-hardware-map.md) for each):
`vectorized_backtest`, `event_backtest`, `param_sweep`, `walk_forward`, `monte_carlo`,
`portfolio_opt`, `ml_train_trees`, `ml_train_dnn`, `ml_train_rl`, `feature_eng`, `etl`,
`inference`, `generic`.

### Fan-out / parallelism
| Field            | Type   | Default | Meaning |
|------------------|--------|---------|---------|
| `params`         | map    | none    | Grid of lists → Cartesian product = the task list (for sweeps). |
| `tasks`          | list   | none    | Explicit list of task inputs (alternative to `params`). |
| `n_tasks`        | int    | derived | Override/short-circuit for count when not enumerable up front. |
| `chunk_size`     | int    | auto    | Tasks per container invocation (amortize cold start). Planner sets if unset. |
| `max_parallel`   | int    | auto    | Cap on simultaneous workers (also clamped to provider limits). |

### Data hints (help sizing & data-locality decisions)
| Field            | Type   | Default | Meaning |
|------------------|--------|---------|---------|
| `data.size_gb`   | float  | 0       | Total input size → memory & whether to stream/shard. |
| `data.rows`      | int    | none    | Row count if known (dataframe workloads). |
| `data.source`    | str    | none    | `volume://…`, `s3://…`, `local://…` — affects upload time/egress. |
| `data.locality`  | enum   | auto    | `remote`/`volume`/`upload` — where data lives relative to compute. |

### Optional resource overrides (escape hatch)
Set any of these to **pin** the planner's hand; leave unset to let it decide.
| Field            | Type   | Meaning |
|------------------|--------|---------|
| `resources.device`      | enum   | Force `cpu`/`gpu`. |
| `resources.gpu_type`    | str    | e.g. `T4`, `A100-80GB`, or a fallback list. |
| `resources.gpu_count`   | int    | GPUs per container. |
| `resources.cpu`         | float  | Cores (or `[request, limit]`). |
| `resources.memory_gb`   | float  | RAM. |
| `resources.disk_gb`     | float  | Ephemeral disk. |

### Objective, budget & policy
| Field            | Type   | Default          | Meaning |
|------------------|--------|------------------|---------|
| `objective`      | enum   | `balanced`       | `balanced`/`min_cost`/`min_time`/`max_throughput`. Default from config. |
| `deadline`       | dur    | none             | Soft target completion time; planner trades cost for speed to meet it. |
| `budget.max_usd` | float  | from config      | Hard cap for **this** job; guard refuses/downgrades above it. |
| `priority`       | int    | 0                | Queue priority (higher first). |
| `preemptible`    | bool   | provider default | Allow cheaper preemptible/spot (needs retries/checkpointing). |
| `retries`        | int    | 2                | Automatic retries on failure. |
| `timeout`        | dur    | auto             | Per-task timeout; planner sets from estimate if unset. |
| `region`         | str    | none             | Pin region (affects price multiplier/availability). |
| `provider`       | str    | `modal`          | Which adapter to target. |

### Scheduling & orchestration
| Field            | Type   | Default | Meaning |
|------------------|--------|---------|---------|
| `schedule`       | str    | none    | Cron (`"0 8 * * *"`) or period (`"6h"`); makes it recurring. |
| `depends_on`     | list   | `[]`    | Names of JobSpecs that must finish first (DAG edges). |
| `outputs`        | map    | none    | Named artifacts this job produces (consumed by dependents). |
| `idempotency_key`| str    | derived | Dedup key; default = hash(spec + inputs + image). |

## Design notes

- **Declared hints are signals, not commands** — except `resources.*` overrides, which are hard pins.
  The planner merges declared + static + history (see [03](03-resource-planner.md)).
- **`idempotency_key`** lets the scheduler skip re-running an identical completed job (see
  [08-edge-cases.md](08-edge-cases.md)). Default derivation must include the image + code version so a
  code change invalidates the cache.
- **Durations** (`deadline`, `timeout`) accept `"90s"`, `"30m"`, `"2h"`, `"1d"`.
- **Validation**: reject a spec whose `resources.*` overrides violate provider capabilities early (fail
  fast, not at submit). Warn if `params` grid × est. per-task cost obviously blows `budget.max_usd`.
- Keep the schema in `hwsched/spec/` as the **one** definition; CLI YAML and Python API both parse into it.
