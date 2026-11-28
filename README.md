<div align="center">

# hwsched

### Stop guessing "GPU or CPU?" — `hwsched` decides, prices it, and refuses to blow your budget.

A compute scheduler for research and trading workloads on **[Modal](https://modal.com)**.
You say *what* to run. It decides *what hardware*, *what it costs*, and *when* — in writing, **before anything starts**.

</div>

<p align="center"><a href="https://modal.com"><img src="https://img.shields.io/badge/built%20for-Modal-7B3FE4?style=flat-square" alt="Built for Modal"></a> <a href="https://www.python.org"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+"></a> <img src="https://img.shields.io/badge/tests-427%20passing-2ea44f?style=flat-square" alt="427 tests passing"> <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-black?style=flat-square" alt="MIT license"></a></p>

![hwsched dashboard — overview](docs/images/dashboard-overview.png)

---

## The problem

Every job starts with the same five questions:

> GPU or CPU? *Which* GPU? How many workers? What will it cost? Will it eat this month's budget?

Most people paste the question into an LLM and hope. On Modal's **$30/month Starter plan** that hope is
expensive — the credit **hard-stops** when it runs out, and one oversized card can burn a week of research.

`hwsched` replaces the guess with an answer you can read, argue with, and audit.

---

## What it does

### 1 · It sizes the job — and shows its reasoning

Point it at a job. Get hardware, a price, and the *why* behind every choice. Nothing launches.

```console
$ hwsched plan examples/job-train.yaml

job:        orderbook-transformer-finetune  [ml_train_dnn]
plan:       gpu:T4 16GiB single ~$0.46 ~30m25s (conf 0.60)
cost:       $0.40 / $0.46 / $0.64  (low / expected / high)
budget:     APPROVE -- approved: est high $0.64 <= cap $6.00 (remaining $27.00)
why:
  - ml_train_dnn is GPU-bound.
  - bf16 halves memory -> a cheaper GPU fits.
  - smallest GPU covering ~8 GB: T4 (16 GB).
  - single invocation (not a fan-out workload).
  - preemptible=True (base rate for batch work), region=none.
```

The same code as a **parameter sweep** gets a completely different answer — cheap CPU workers, fanned
out, chunked so each container runs about a minute:

```console
$ hwsched plan examples/job-sweep.yaml

plan:       cpu:2 core 8.5GiB 5w x 4t ~$0.01 ~1m7s
why:
  - param_sweep: CPU, no GPU framework imported.
  - memory ~ data 2 GB x 4 (vectorbt) + headroom.
  - chunk_size=4 targets ~64s/container (objective balanced).
```

---

### 2 · The budget is a wall, not a warning

<img src="docs/images/budget-guard.png" align="right" width="330" alt="Budget by account, with an alert at 95% of the monthly ceiling">

Every plan is priced **before** it runs, with a safety margin on top. If it doesn't fit, `hwsched`
downgrades it — smaller card, fewer workers — and if it still doesn't fit, it simply says no:

```console
budget:  REFUSE -- cheapest feasible plan still $1.86 > cap $0.60.
         Options: switch to CPU if the workload allows;
         raise this job's budget.max_usd above $0.60.
```

It tracks spend per account, warns as you approach the ceiling, and flips into **conservative mode**
past 95% — no GPU upgrades, cheapest plan only. There is no flag to bypass it.

<br clear="right">

---

### 3 · It queues, retries, and runs on a schedule

<img src="docs/images/schedules.png" align="right" width="330" alt="Upcoming schedules with cron expressions and DAG badges">

Submit jobs and walk away. `hwsched` holds them in a priority queue, respects Modal's concurrency caps
(10 GPUs / 100 containers on Starter) instead of discovering them by crashing, and releases work as room
opens up — highest priority first, then earliest deadline, with aging so nothing starves.

When something fails it reads *why* before reacting: a network blip is retried, a timeout is retried,
an out-of-memory kill gets **more memory** on the next attempt, and a genuine bug in your code is
**never** retried in a loop that bills you six times for the same crash.

Recurring work runs on plain cron — `0 6 * * *` — and every fire goes through the same budget check.

<br clear="right">

---

### 4 · Multi-step pipelines, priced as one

Chain stages into a pipeline and the **whole thing** is costed and approved up front, so you never
discover the budget ran out halfway through:

```console
$ hwsched plan examples/pipeline-dag.yaml

pipeline:  daily-strategy-research  (4 stages, topological order)
  fetch_data             cpu:4 core 25.5GiB single   ~$0.01
  build_features         cpu:4 core 25.5GiB single   ~$0.01
  backtest_sweep         cpu:2 core 12.5GiB 3w x 3t  ~$0.01
  aggregate_report       cpu:1 core 1GiB single      ~$0.00
total:     est $0.02  (high $0.03)  ~3m39s
budget:    pipeline OK: 4 stages, est $0.02 (high $0.03)
```

If one branch fails, independent branches keep going. Re-running skips the stages that already succeeded.

---

### 5 · A dashboard that watches every account at once

Connect all your Modal workspaces and see them on one screen: what's running, on what hardware, what
it has cost so far, and how much of the month is left.

![Run history with outcomes and real billed cost](docs/images/dashboard-history.png)

<img src="docs/images/spend-breakdown.png" align="right" width="330" alt="Spend broken down by GPU type and CPU">

Switch to **History** for finished work — outcome, real billed cost, and the plan that produced it.
The **spend breakdown** shows exactly which GPU class is eating the month, so the next decision is
informed by the last one.

Click any job for a detail page: state, timeline, cost by resource, and a direct link into Modal's
own logs and metrics.

The dashboard is **read-only**. It never launches, stops, or modifies anything in your account.

<br clear="right">

---

### 6 · Guards from the field

Every rule here cost real money or a stalled run in a month of heavy Modal fan-out (millions of
short CPU tasks, 100 containers, several prepaid accounts). Each one is now code, with the numbers
in [docs/12-field-lessons.md](docs/12-field-lessons.md):

| Guard | Why |
|-------|-----|
| CPU pinned `cpu=(n, n)` by default | unpinned containers burst and bill the burst: real spend ran ~3-4x the estimate |
| `hwsched budget --live`: `used = max(ledger, bill)`, read now, timestamped, loud when unreadable | a cached card said $86 left when $6.64 was |
| Stall guard: deadline, re-attach on drop, cancel + re-spawn, silent-stream watchdog | each unguarded hang stalled a run for 26-35 min |
| Fair-share container leases (`hwsched share`) | one big job took all 100 containers; the others queued behind it |
| Priority reserve, raise-only lane/program caps, measured per-unit reservations, pacing | exploration drained the account before the runs that decided anything |
| Content-versioned deployed service + content-addressed volume + tarball bundling | 60-70 s overhead per batch; 2,931 small uploads took 175-420 s, now ~40 s |
| Content-keyed result cache | identical tasks run once, ever |
| Account pool with failover; account errors never retried | dead accounts, and a shared config that fell back to someone else's profile |
| `hwsched doctor --url` | one egress line ran at 0.3 MB/s and left containers ~96% idle |

---

## Built for Modal. Runs fine on your laptop.

|                                 | **Modal** | **Local** |
|---------------------------------|-----------|-----------|
| Plan & price a job              | ✅ | ✅ |
| Budget guard                    | ✅ | ✅ |
| Queue, retries, cron, pipelines | ✅ | ✅ |
| Dashboard                       | ✅ live spend & running apps | ✅ sample / local data |
| Actually runs the work          | ✅ real containers & GPUs | ✅ built-in simulator |
| Credentials required            | Modal account | none |

Everything works **without any credentials** through a built-in simulator — plan, queue, schedule and
run whole pipelines end to end on your own machine. Add `--provider modal` and the exact same job runs
on real hardware. Same command, same plan, same budget rules.

Modal is the first-class target, but nothing outside the provider adapter knows Modal exists — so
another cloud is a new adapter, not a rewrite.

---

## Quickstart

```bash
pip install -e ".[modal]"

hwsched plan examples/job-sweep.yaml     # what would this cost? (nothing runs)
hwsched run  examples/job-sweep.yaml     # plan + launch
hwsched budget                           # spent / committed / remaining
```

No Modal account yet? Add `--provider fake` and everything above still works.

**The dashboard**, from the repo root:

```bash
./run.sh              # backend + frontend, opens at localhost:5173
./run.sh --sample     # explore with the demo dataset, no Modal calls
```

To point it at your real workspaces, copy `dashboard/backend/accounts.example.json` to `accounts.json`
and fill in your Modal tokens. That file is git-ignored — credentials never enter the repo.

---

## How it fits together

```
   your job description
            │
            ▼
      ┌───────────┐   what kind of work is this?
      │  Profiler │   how big is the data? which framework?
      └─────┬─────┘
            ▼
      ┌───────────┐   GPU or CPU · which card · how many workers
      │  Planner  │   …and a written reason for every choice
      └─────┬─────┘
            ▼
      ┌───────────┐   priced with a safety margin
      │  Budget   │   downgrade → or refuse. never bypassed.
      └─────┬─────┘
            ▼
      ┌───────────┐   queue · retries · cron · pipelines
      │ Scheduler │   respects Modal's concurrency caps
      └─────┬─────┘
            ▼
          Modal ─────▶ results + real cost ─┐
                                            │
            ┌───────────────────────────────┘
            ▼
      every run is recorded — so the next estimate is
      based on what actually happened, not on a guess
```

---

## Status

Working end to end and **verified against live Modal**: planning, budget guard, queueing, retries,
cron schedules, pipelines, and the dashboard. 427 tests passing.

Deeper design notes live in [`docs/`](docs/) — start with
[the overview](docs/00-overview.md) or [the architecture](docs/01-architecture.md).

Screenshots on this page are the real app running its built-in demo dataset.

---

<div align="center">

MIT licensed · built for people running real research on a small budget

</div>
