# 07 · Workload → Hardware map (the heuristics)

This is the knowledge the rule engine ([03](03-resource-planner.md)) encodes: for each quant/research
workload, what hardware it wants, how it parallelizes, and the **signals** that detect it. Prices are
Modal Starter base rates (see [reference/modal-facts.md](reference/modal-facts.md)); the planner picks the
**cheapest option that meets the deadline within budget**.

## Quick table

| WorkloadType          | Device (default)      | Memory profile          | Parallelism                        | Detection signals |
|-----------------------|-----------------------|-------------------------|------------------------------------|-------------------|
| `vectorized_backtest` | **CPU** (1–2 cores)   | ~3–8× data size (pandas)| single or small fan-out            | `vectorbt`,`pandas`,`numpy`,`polars`; no GPU import |
| `event_backtest`      | **CPU** (1 core)      | modest, state-heavy     | fan-out across symbols/params      | event-loop code; `backtrader`/`nautilus`/custom |
| `param_sweep`         | **CPU** many workers  | per-worker = one backtest| **embarrassingly parallel** (`.map`)| `params` grid; loop over configs |
| `walk_forward`        | **CPU** many workers  | per-fold                | parallel across folds/windows      | rolling/expanding windows; CV splits |
| `monte_carlo`         | **CPU** many workers (GPU if array-vectorized) | low per path | **embarrassingly parallel** paths | `numpy` RNG loops; `numba`; large N sims |
| `portfolio_opt`       | **CPU** (few cores)   | small–medium            | small fan-out (per date/universe)  | `cvxpy`,`scipy.optimize`,`mosek`,`osqp` |
| `ml_train_trees`      | **CPU** many cores (GPU only if huge) | fits in RAM; ~data size | one job; internal threads | `xgboost`,`lightgbm`,`catboost`,`sklearn` |
| `ml_train_dnn`        | **GPU** (size by model)| model+batch+activations | one GPU (multi-GPU only if needed) | `torch`,`tensorflow`,`jax`,`keras`; `.cuda()` |
| `ml_train_rl`         | **GPU** + CPU actors  | env-dependent           | vectorized envs (CPU) + GPU learner| `gym`,`stable-baselines3`,`rllib` |
| `feature_eng`         | **CPU** big-mem       | **high** (peak dataframe)| shard by symbol/time; or streaming | `pandas`/`polars` groupby/rolling; large joins |
| `etl`                 | **CPU** big-mem/IO    | high or streaming       | shard by file/partition            | read/write parquet; `pyarrow`; tick data |
| `inference`           | GPU (DNN) / CPU (trees)| model-sized             | `@batched` + input concurrency     | load-model-then-predict; live signals |
| `generic`             | **CPU** 1 worker      | conservative default    | none unless declared               | fallback; low confidence → dry-run |

## GPU selection ladder (when device = GPU)

Pick the **smallest GPU whose memory covers model + batch + activations**, ordered by $/perf:
`T4 (16 GB, $0.59) → L4 (24 GB, $0.80) → A10 (24 GB, $1.10) → L40S (48 GB, $1.95) → A100-40GB ($2.10) →
A100-80GB ($2.50) → H100 (80 GB, $3.95) → H200 → B200`.
- Small models / fine-tunes / inference → **T4 or L4** (cheapest that fits). Don't reach for an A100 by
  reflex — it's ~4× the price of a T4.
- Mixed-precision (`fp16`/`bf16`) roughly halves memory → often lets a cheaper GPU fit.
- `gpu_count > 1` only when a single GPU can't hold the model; **warn: >2 GPUs = longer scheduling waits**
  and multiplied cost. Prefer a bigger single GPU over many small ones for training.

## Heuristic rules of thumb (encode these)

1. **No GPU framework imported and workload isn't DNN/RL ⇒ CPU.** Don't pay for a GPU that sits at ~0% util.
2. **Tree models (XGBoost/LightGBM/CatBoost) ⇒ CPU with many cores** (they're multithreaded). Consider
   `gpu_hist`/GPU only if `data.rows` is very large (≳5M) **and** the user opts in — GPU tree training
   often isn't worth it at quant data sizes.
3. **Vectorized backtest / MC / sweep ⇒ many cheap CPU workers via `.map`.** Throughput/$ beats one big
   box. Chunk so each container runs ~30–120s (amortize cold start).
4. **DNN training ⇒ one right-sized GPU**, smallest that fits; scale batch to fill it; `fp16/bf16` to fit
   a cheaper card. Multi-GPU is a last resort.
5. **Memory is the #1 crash cause.** Size from history p95 if available, else `data.size_gb × framework
   factor` (pandas ~5×, polars ~2×, streaming ~1×) + headroom. On OOM, escalate memory then fail (don't
   loop). See [08](08-edge-cases.md).
6. **RL ⇒ split roles:** many CPU workers for env rollouts + one GPU for the learner. Detect vectorized
   envs.
7. **Feature engineering / ETL ⇒ big-memory CPU or stream.** If peak dataframe > affordable RAM, shard by
   symbol/date or switch to a streaming/`polars`-lazy path instead of a huge box.
8. **Inference ⇒ batch it.** Use `@modal.batched` + input concurrency; T4/L4 usually plenty. Keep-warm
   **only** if latency-sensitive and frequent (it bills while idle).
9. **Tiny jobs (est. < cold-start + a few cents) ⇒ suggest running locally** or batch several into one
   container — cloud overhead can exceed the work.
10. **Deadline vs cost:** `min_time` widens the worker pool (up to caps/budget); `balanced` finds the
    knee then clamps to deadline+budget; `min_cost`/`max_throughput` favors fewer, cheaper, preemptible
    workers with bigger chunks.

## Worked examples

- **SMA sweep, 18 configs, 2 GB data, deadline 1h, balanced:** CPU; 6 workers × 3 tasks, 2 cores / 4 GB;
  preemptible; ≈ **$0.30**, ≈ 14 min. (No GPU import; embarrassingly parallel; cheap.)
- **Fine-tune a small transformer on order-book data, bf16:** GPU **L4/T4** if it fits, else A10; 1 GPU;
  batch to fill memory; ≈ **$1–3/hr**. (torch import + `.cuda`; single job.)
- **10k-path Monte Carlo VaR, numpy:** CPU; 20 workers × 500 paths; 1 core / 2 GB each; preemptible;
  pennies. (numpy RNG loop; embarrassingly parallel.)
- **LightGBM on 8M rows:** CPU, 8–16 cores, memory ≈ data in RAM; single job; GPU only if user opts in.
- **Daily feature build over 50 GB tick data:** CPU, shard by symbol OR polars-lazy streaming, high mem
  per shard; scheduled via cron. (Large parquet IO; groupby/rolling.)

> Keep this table and the rule engine in lockstep: adding a WorkloadType means adding a row here **and** a
> branch in `planner/`, plus a golden test.
