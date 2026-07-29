# Modal Platform Facts (verified reference)

> **As-of date:** 2026-07-12. Source: web research against modal.com/pricing, Modal docs, and
> third-party pricing trackers. **Figures marked `(verify)` are uncertain or came from third-party
> sites — re-check on Modal's official pages before relying on them for budgeting or limits.**
> This file is the single source of truth for Modal numbers used elsewhere in `docs/`. When Modal
> changes pricing/limits, update *here* and bump the as-of date.

---

## 1. Pricing (per-second billing, no idle charge)

Modal bills **per millisecond of active execution** and scales to zero — you pay only while a
container is actively running. Cost of a job ≈ `(GPU rate + CPU rate·cores + mem rate·GiB) × seconds`.

### GPU rate card

All prices **confirmed from modal.com/pricing (2026-07-12)**. These are **BASE rates** — what you pay at
the default (preemptible execution, no region pin). See §1.3 for the multipliers that apply only if you
opt into non-preemptible or region pinning.

| GPU            | $/second     | ≈ $/hour | Notes                                    |
|----------------|--------------|----------|------------------------------------------|
| Nvidia T4      | $0.000164    | $0.59    | Cheapest GPU; great for small DNN / inference |
| Nvidia L4      | $0.000222    | $0.80    | Efficient inference / small training     |
| Nvidia A10     | $0.000306    | $1.10    | Up to 4 GPUs/container                    |
| Nvidia L40S    | $0.000542    | $1.95    | Strong mid-tier training                  |
| A100 40GB      | $0.000583    | $2.10    | Request as `gpu="A100"` or `"A100-40GB"` |
| A100 80GB      | $0.000694    | $2.50    | Request as `gpu="A100-80GB"`             |
| RTX PRO 6000   | $0.000842    | $3.03    | Newer SKU                                 |
| Nvidia H100    | $0.001097    | $3.95    | High-end training                         |
| Nvidia H200    | $0.001261    | $4.54    |                                           |
| Nvidia B200    | $0.001736    | $6.25    | Top-end                                   |
| Nvidia B300    | $0.001972    | $7.10    | Newest; most expensive                    |

Up to **8 GPUs/container** for B300/B200/H200/H100/A100/L4/T4/L40S (A10 up to 4). Requesting **>2 GPUs
per container usually means longer scheduling waits.** All GPUs in a container share one physical machine.
No evidence that GPU *types* are gated by plan tier — the Starter constraint is **concurrency (10 GPUs)**,
not which GPUs you may request. `(verify only if it matters for a top-end GPU on the free tier.)`

### CPU / memory / disk

| Resource            | Rate                          | ≈ $/hour       | Notes |
|---------------------|-------------------------------|----------------|-------|
| CPU (physical core) | $0.0000131 / core / second    | ~$0.047/core   | Min request 0.125 cores; default soft limit = request + 16 cores |
| Memory              | $0.00000222 / GiB / second    | ~$0.008/GiB    | Billed on **max(request, actual usage)** |
| Volume storage      | $0.09 / GiB-month             | —              | First **1 TiB/month free** |
| Ephemeral disk      | included w/ container (verify) | —             | Set via `ephemeral_disk=` (MiB) |

### 1.3 Cost multipliers — CONFIRMED (conditional, not automatic)

Confirmed from modal.com/pricing and the [region-selection guide](https://modal.com/docs/guide/region-selection):

| Multiplier            | Value        | When it applies |
|-----------------------|--------------|-----------------|
| **Default execution** | **1.0× (base)** | Modal's default is **preemptible** and **region-agnostic** — this is the base rate. |
| Region pinning        | **1.5×–1.75×**| **Only if you set `region=`.** The region guide's example uses ×1.75 (us-west); broader region groups are cheaper. If you list multiple regions spanning categories, Modal charges the *smaller* multiplier. |
| Non-preemptible       | **3×**       | **Only if you opt into guaranteed (non-interruptible) execution** — needed for latency-sensitive inference, not for batch work. |
| Sandboxes             | **3× CPU**   | `modal.Sandbox` **forces** non-preemptible CPU ($0.00003942/core/s). Avoid Sandboxes for cost-sensitive batch. |

Multipliers **stack** (e.g. non-preemptible + pinned US region ≈ 1.5–1.75 × 3 ≈ 4.5–5.25×).

**Key design implication:** the user's workloads (backtests, sweeps, Monte Carlo, checkpointed training)
are **batch / fault-tolerant → keep the default preemptible + no region pin → pay BASE rate.** The
planner must **default `preemptible=true` and `region=None`**, and only cost in the 3× / 1.75× multiplier
when a job explicitly needs guaranteed execution or a pinned region. The cost estimator's
`region_multiplier` and `preemptible_multiplier` therefore default to **1.0** and are raised only by an
explicit `region=`/non-preemptible choice on the JobSpec.

---

## 2. The $30 "Starter" plan (the user's plan)

- **$0/month subscription + $30/month in compute credits.** No credit card required.
- Credits **reset monthly, do not roll over.**
- **Hard stop, not overage:** if you exhaust $30 *without* a payment method on file, workloads **stop**
  rather than incurring charges. Adding billing lets you exceed the free credit (pay-as-you-go).
- **What $30 buys at the default (preemptible, no region pin = base rate):** ≈ **50h T4**,
  ≈ **12h A100-80GB**, ≈ **7.6h H100**, ≈ **5h B200**, or *much* more CPU-only time (CPU min is 0.125
  cores). Opting into **non-preemptible (3×)** roughly thirds these (~16h T4); pinning a region (1.75×)
  cuts them further. Since the planner defaults to base-rate execution for batch work, the optimistic
  numbers are the *realistic* ones here. Still treat $30 as **tight** — cost-awareness is a first-class
  feature.

### Starter plan limits

| Limit                     | Starter (free) | Team ($250/mo) |
|---------------------------|----------------|----------------|
| Monthly compute credit    | $30            | $100           |
| **Container concurrency** | **100**        | 1,000          |
| **GPU concurrency**       | **10**         | 50             |
| Deployed cron jobs        | 5              | (verify)       |
| Deployed web endpoints    | 8              | (verify)       |
| Workspace seats           | 3              | unlimited      |
| Log retention             | 1 day          | (verify)       |
| Rollback versions         | 3              | (verify)       |

These are **hard caps**. Startups/researchers can apply for extra credits (startups up to ~$25k;
students/labs up to ~$10k) — worth noting but out of scope for the default plan.

### Per-function limits (all plans)

- **2,000 pending inputs** per function (inputs not yet assigned to a container).
- **1,000,000 pending inputs** allowed when created via `.spawn()` (async jobs).
- **25,000 total inputs** (running + pending) per function.
- **`.map()` processes at most 1,000 inputs concurrently.**
- Exceeding these → `ResourceExhausted` error; retry later. **The scheduler must chunk large sweeps.**

---

## 3. SDK: resource & scaling API (`@app.function`)

```python
@app.function(
    image=...,               # container image
    gpu="A100-80GB",         # str | list[str]; "T4", "A100:2", "H100:8", ["H100","A100"], "any", None
    cpu=2.0,                 # fractional cores; or (request, limit) tuple. default request 0.125
    memory=32768,            # MiB; or (request, limit). billed on max(request, usage)
    ephemeral_disk=10240,    # MiB
    min_containers=0,        # keep-warm pool (>0 avoids cold starts but bills while idle)
    max_containers=10,       # upper bound on concurrent containers for THIS function
    buffer_containers=0,     # extra warm buffer while active
    scaledown_window=60,     # seconds a container may idle before scaledown
    retries=3,               # automatic retries; NOTE timeout restarts per retry attempt
    timeout=300,             # seconds; default 300, CONFIRMED range 1s–24h (86400s max)
    region="us-east",        # optional region pin (affects multiplier/availability)
    schedule=modal.Cron("0 8 * * *"),  # or modal.Period(hours=1); Starter allows 5 cron jobs
    volumes={...}, secrets=[...],
)
def f(...): ...
```

- **Runtime autoscaler override (no redeploy):**
  `modal.Function.from_name("app","f").update_autoscaler(max_containers=100)` — reverts to decorator
  config on next deploy. **This is how the scheduler can dynamically throttle to respect budget/quota.**

### Fan-out APIs

| API                     | Use                                                              |
|-------------------------|-----------------------------------------------------------------|
| `f.map(iterable)`       | Parallel map; ≤1000 concurrent inputs. Core sweep primitive.    |
| `f.starmap(iter)`       | Like map but unpacks tuples as args.                            |
| `f.spawn(*args)`        | Fire-and-forget async; returns handle; up to 1M pending inputs. |
| `f.for_each(iter)`      | Map, discard results (side effects).                            |
| `@modal.batched(...)`   | Server-side dynamic batching of inputs (great for inference).   |
| `@modal.concurrent(...)`| Multiple inputs concurrently *within one container* (I/O-bound).|

### Native scheduling & primitives

- **`modal.Cron("min hr dom mon dow")`** and **`modal.Period(days=/hours=/minutes=)`** via `schedule=`.
- **`modal.Queue`**, **`modal.Dict`** — distributed queue / KV primitives usable to build a job queue,
  DAG state, or a run store on top of Modal itself.

### Long-job / timeout gotchas (CONFIRMED)

- Per-execution **timeout max is 24h**; the timeout **restarts on each retry** (`retries=3` + 100s
  timeout ⇒ up to 400s total).
- **`.remote()` Function Calls expire after 24h.** For jobs longer than 24h, make them **interruptible +
  resumable via checkpointing** and use **`.spawn(...).get()`** (not `.remote`) so the handle doesn't
  expire. The scheduler's long-job/DAG paths should follow this.

### Cold starts & keep-warm `(verify exact numbers)`

- Cold start ranges from **seconds (CPU) to tens of seconds (large GPU image + weights load)**.
- Mitigations: **memory snapshots**, `@modal.enter()` for one-time warmup (load model once per
  container), and **`min_containers` / keep-warm** pools.
- **Tradeoff:** keep-warm containers are **billed while warm**. For sporadic quant research, scale-to-zero
  is usually right; keep-warm only for latency-sensitive live inference. The planner must weigh
  cold-start amortization vs keep-warm cost for short/frequent jobs.

---

## 4. Verification log (2026-07-12)

**Resolved (confirmed against Modal's own pages):**
- ✅ Cost **multipliers**: region 1.5–1.75× (only if `region=` set), non-preemptible 3× (opt-in);
  **default is preemptible at base rate**. Sandboxes force 3× CPU. (modal.com/pricing + region-selection guide)
- ✅ **Timeout**: 1s–24h, default 300s; restarts per retry; `.remote` expires at 24h (use `.spawn().get()`).
- ✅ **Prices** for B300 ($0.001972/s), B200, H200, RTX PRO 6000 — all confirmed on pricing page.
- ✅ **Plan limits**: Starter 100 containers / 10 GPU / 5 crons / 3 seats; Team ($250 + $100 credit)
  1000 / 50 / unlimited / unlimited.
- ✅ **Caps are per-WORKSPACE** (confirmed by user 2026-07-12). The 10-GPU / 100-container limits are a
  single pool shared across all apps/functions in the workspace — **not** per-app or per-region. The
  scheduler's admission control therefore tracks one global running-GPU / running-container tally for
  the workspace.

**Still open (low priority):**
- Whether any top-end GPU (e.g. B300/B200) is capacity-gated in practice on the free tier (no policy
  gating found; concurrency is the real limit).

## Sources

- [Modal Pricing](https://modal.com/pricing) — prices, plan limits, multipliers (confirmed)
- [Region selection](https://modal.com/docs/guide/region-selection) — region multiplier + default preemptible
- [Timeouts](https://modal.com/docs/guide/timeouts) + [long training](https://modal.com/docs/examples/long-training) — 24h cap, `.spawn().get()`
- [Configuring CPU, memory, and disk](https://modal.com/docs/guide/resources)
- [Scaling out](https://modal.com/docs/guide/scale)
- [GPU acceleration](https://modal.com/docs/guide/gpu)
- [Cold start performance](https://modal.com/docs/guide/cold-start)
- [modal.Function API](https://modal.com/docs/sdk/py/latest/modal.Function)
