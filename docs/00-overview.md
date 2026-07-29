# 00 · Overview

## The problem

The user runs trading/quant work — **backtests, strategy research, ML training, Monte Carlo, feature
pipelines** — on **Modal** (serverless GPU/CPU cloud), on the **$30/month Starter plan**. Before each run
they must decide, usually by asking an LLM ad-hoc:

- CPU or GPU? Which GPU (T4 … H100)?
- How many CPU cores / how much memory?
- How many parallel workers/containers, and how to split the work?
- Will this fit the $30 budget?

This is **slow, repetitive, error-prone, and expensive when wrong** — the budget hard-stops at $30, so
an over-sized plan (or an accidental keep-warm pool) can burn a week's compute in an hour.

## The solution

A **decision + orchestration layer**, `hwsched`, that turns a declarative **JobSpec** ("run this
walk-forward sweep over 3 GB of data by tonight") into a concrete, costed **ResourcePlan** ("48 T4-free
CPU workers, 2 cores / 4 GB each, ~$0.90, ~22 min, here's why") and then submits/schedules it on Modal
— behind a provider adapter so other clouds can be added later.

It combines four sizing strategies, layered by trust:

1. **Rule-based profile (core, deterministic):** you declare a workload type + a few hints; a decision
   tree maps that to hardware. Transparent and always explainable.
2. **Learn from history:** past runs' actual CPU/GPU/mem/time/cost right-size future runs.
3. **Static introspection:** inspect imports, data size, and code to infer needs with no manual profile.
4. **LLM-assisted (guardrailed):** an LLM may *propose* within hard rule + budget bounds — replacing the
   ad-hoc "ask the LLM" flow, but on a leash.

Default objective: **balance cost and speed under a hard budget cap.**

## Goals

- **G1 — Right hardware, automatically.** Given a JobSpec, choose device/GPU-type/cores/memory/workers
  with a stated rationale and confidence.
- **G2 — Never overspend.** Estimate cost before launch; enforce a hard monthly + per-job budget;
  downgrade or refuse plans that would exceed it.
- **G3 — Provider-agnostic.** Modal is the first adapter; adding a provider must not touch the core.
- **G4 — Scale the fan-out correctly.** Chunk sweeps to respect `.map` ≤1000 / 2k-pending / 10-GPU /
  100-container limits; pick worker counts that maximize throughput per dollar.
- **G5 — Orchestrate.** On-demand now → priority queue → cron → dependency DAGs.
- **G6 — Learn.** Record plan-vs-actual telemetry and improve sizing over time.
- **G7 — Trustworthy.** Dry-run previews, reproducibility, idempotency, clear logs & cost attribution.

## Non-goals (for now)

- **Not** a backtesting engine, data platform, or trading system — it *schedules* those, it isn't them.
- **Not** a general Kubernetes/Ray replacement; it targets serverless task/fan-out workloads.
- **Not** multi-cloud cost arbitrage on day one (designed for, deferred — see roadmap).
- **Not** a hosted service; it's a Python library + CLI the user runs locally (or from CI/Modal).
- **Not** responsible for the correctness of the user's strategies — only for running them efficiently.

## Who uses it

- **Primary persona — the quant/researcher (the user).** Wants "run this, cheaply, correctly, without
  babysitting resource choices." Values dry-run cost preview and not blowing $30.
- **Secondary — future collaborators / CI.** Submit jobs programmatically or on a schedule.
- **Tertiary — an LLM agent (future).** Could call `hwsched.plan()` as a tool to size and launch work.

## Success criteria

- A new backtest sweep goes from JobSpec → running on correctly-sized workers with **one command** and a
  **cost estimate shown first**, with **no manual GPU/worker guessing**.
- Over a month, **stays within $30** without manual tracking (budget guard + telemetry).
- Adding a second provider is a **single new adapter class**, no core changes.

## Naming

Working name **`hwsched`** (package import + CLI). It's provisional — candidates if you want to rename:
`quantsched`, `dispatch`, `provisioner`, `rightsize`. Pick before Phase 1 code; update `CLAUDE.md`,
`README.md`, and `docs/10-interfaces.md` if changed.
