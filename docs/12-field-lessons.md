# 12 · Field lessons: what a month of heavy Modal fan-out taught us

These come from a month-long competition workload on Modal: CPU-only, 100-container workspace
cap, millions of short deterministic simulation tasks (~1-5 CPU-seconds each), dozens of
concurrent clients (agents, daemons, sweeps), several prepaid-credit accounts, one small shared
client box. Every rule below exists because breaking it cost real money or 20-35 minutes of a run.
Each lesson names the hwsched module that now encodes it, so the fix is code, not a note.

| # | Lesson | Module |
|---|--------|--------|
| L1 | Pin CPU: `cpu=(n, n)` | `providers/modal.py` (`modal.pin_cpu`, default on) |
| L2 | Money truth comes from the bill, read now | `budget/billing.py`, `hwsched budget --live`, `cost/attribution.py` |
| L3 | Split the container cap fairly between jobs that are playing | `scheduler/share.py`, `hwsched share`, `modal.fair_share` |
| L4 | Every remote call gets a deadline, a bounded re-spawn and a fallback | `providers/remote.py`, stall guard in `ModalProvider.status` |
| L5 | Reserve the money that decides things; pace the rest | `budget/policy.py`, `store/result_cache.py` |
| L6 | Deploy once, version by content; bundle small files | `providers/service.py`, `providers/volume_sync.py` |
| L7 | An explicit account pool with failover | `providers/accounts.py`, `failure.py` (account errors -> `budget`) |
| L8 | Measure the pipe before you fill it | `doctor.py`, `hwsched doctor --url` |

---

## L1 — Pin CPU (`cpu=(n, n)`)

**What happened.** A bare `cpu=2` is a *request*. Containers burst to 10-17 cores and Modal bills
the burst. The real bill ran **~3-4x** the ledger, and two accounts hit Modal's workspace spend
limit on the same day.

**Rule.** Request == limit on every function: `cpu=(n, n)`. hwsched now emits the pinned tuple by
default (`[modal] pin_cpu = true`); `hwsched doctor` warns if it is off. Turn it off only when you
really want bursting and are ready to pay for it.

## L2 — Money truth comes from the bill, read now

**What happened.**
- A status card computed "credit left" from a stale cache and said **~$86 when $6.64 was left**.
- Unpinned containers made the ledger **under**-report (L1). Padded estimates made it
  **over**-report elsewhere (**4.4x** above the real bill: reserves settled at the full padded
  estimate, and container-seconds counted once per caller on a shared service).
- A failed billing read returned `0.0` silently. Every number after it was the padded ledger, quoted
  as if it were the bill.

**Rules.**
- `used = max(ledger, bill)`. That fails closed both ways. Count open (not yet billed) commitments
  at the *measured* bill/estimate ratio, clamped to [0.1, 1].
- An unreadable bill is **loud**: `BillReader` warns once per account and process, and every report
  says `LEDGER FALLBACK`.
- Quote a credit number only from a bill read in the same step, with its timestamp
  (`hwsched budget --live` prints `read <UTC time>` and the source).
- On a shared deployment, charge each job only its own container-seconds:
  `cost.attribution.job_billed` counts its call spans, its short dispatch gaps, the boot when its
  call started the container, and one scaledown window per container.

## L3 — Split the container cap fairly between jobs that are playing

**What happened.** One big job split into hundreds of small calls took every container. The other
jobs queued FIFO behind it, so parallel jobs added no throughput. Per-task cost does not depend on
concurrency (container-seconds are the same), so an idle slot is lost wall time. A slot one job hogs
is wall time lost by every other job.

**Rule.** Every job that is *running remote work* holds a lease. Its share is the max-min fair
(water-filling) level of the cap: one job alone gets 100, five equal jobs get 20 each, and a job
that declares `want=10` leaves 90 to the others. Count jobs that are playing, not agents that are
thinking. Leases die with their process (pid check) or a TTL, because orphan leases would hold
shares forever. Size each job as one call per container: `ShareBoard.chunk_for(n, lo=...)`.

Measured after the change, together with L6: **12,768 tasks in 67 s on 25 containers (~11k/min)**,
up from 1-2k/min. We treated anything under ~10k/min as a speed fault.

## L4 — Every remote call gets a deadline, a bounded re-spawn and a fallback

Each of these stalled a run for **26-35 minutes** before it was guarded:

| Hang | Fix (in `providers/remote.py`) |
|------|-------------------------------|
| `FunctionCall.get` long-polled forever (3 hung calls in one day) | `guarded_call`: poll in slices; past `stall_s` (we used 900 s for 1-3 min calls), cancel and re-spawn with the **same args**, at most 2 times |
| Dropped client connection | `wait_call`: **re-attach** to the same call (`FunctionCall.from_id`). The call is still running and billing, so never spawn it twice for this |
| A result stream stopped delivering **without raising** (384 of 6,257 stuck) | `guard_stream`: read the stream in a helper thread; after `stall_s` of silence, raise `StreamStalled` so the caller retries the pending inputs |
| A retry reused a dead connection: "SSL connection is closed" x10,499 lines, 35 min | `run_isolated`: network retries run in a fresh subprocess with a hard timeout |
| A consumer stopped early and its calls kept billing | `bounded_spawn` cancels everything still in flight on exit |
| Upload subprocess with a 1,800 s timeout hung 26 min | deadlines a few times the normal duration, not 30x |

In the adapter, `ModalProvider.status` now treats a dropped connection as "still running", not as a
failed task. A call still not back `timeout_s x waves + stall_grace_s` after submit is cancelled and
reported as `timed out ... (stalled)`. That maps to `ErrorClass.timeout`, so the normal retry ladder
re-runs it. `results()` is bounded by `results_timeout_s`.

General rule: (1) a deadline well above the normal duration, (2) a bounded retry or re-spawn with
deterministic arguments, (3) a fallback path, (4) a process-level watchdog on log progress for the
paths you have not guarded yet (we killed a daemon's children after 40 min with no log change and
re-ran the step). Test every guard with a mock stall (see `tests/test_field_remote.py`).

## L5 — Reserve the money that decides things; pace the rest

**What happened.**
- Exploratory work burned **~$9.8/h**, the account ran dry, and the final, decisive runs had no
  money left.
- A program cap was an env var fixed at daemon start. Five raises in two days never reached the
  running daemons. The program sum also covered *all days and all accounts*, so a run planned on a
  fresh account was charged with yesterday's account.
- A static worst-case reservation (~$0.089 per build, while builds settled at $0.004-0.010) made
  lane caps refuse whole batches.
- Caps checked against the x1.3-padded ledger cut 5 of 22 runs at their decisive step, with real
  money still left.
- About 1,400 uncached builds cost ~$18 in one day.

**Rules** (`budget/policy.py`):
- `priority_reserve`: p75 of what priority lanes have measurably cost, clamped. `check_reserve`
  stops non-priority jobs from spending it.
- `LaneCaps`: per-lane and per-program caps with a **raise-only** override file that is re-read on
  **every** check. Every refusal states the cap's scope.
- `measured_unit_cost`: reserve the p90 of settled history x 1.5 (capped at 2x), never above the
  static ceiling. Use the ceiling until there are 20 samples.
- `pace`: the cap for a new batch is `(left - reserve) / (running + new) / horizon`. `blocked` when
  less than one typical batch is left.
- Padding belongs in the **forecast**, not in the **cut-off**: settle at the real or billed cost.
- `store/result_cache.py`: key every deterministic task by (code version, canonical args). Run
  identical tasks once and write the result to every requester. Change `fn_version` whenever results
  could change.
- `WarnOnce`: one warning per (account, limit, UTC day), at 70% of any limit.

Other cost levers that paid: skip work that plays identically (same artifact means the same
result); sample the expensive exactness cross-check (1 in 20) instead of running it on every task;
stop at the first failed gate. Measure the per-call fixed cost before building a shortcut: a
truncation shortcut saved only 0.67x, because ~700 container-seconds per job were fixed (cold start,
load, tail).

## L6 — Deploy once, version by content; bundle small files

**What happened.** Each batch created an ephemeral app whose image mounted a 43 MB data tree:
~60-70 s of overhead per batch (a 400-task batch took 74 s for 53 container-seconds of work), and
parallel clients hit the app-create rate limit. Separately, uploading 2,931 files of ~300 B each
with one volume RPC per file through a ~300 ms RTT line took **175-420 s**, longer than the work.

**Rules.**
- One deployment whose image holds nothing local. Inputs live on a Volume under content-addressed
  names (`volume_sync.content_name`), and the client uploads only what is missing (`plan_upload`).
- Version = sha256 of everything the container runs (`service.content_version`). On a mismatch,
  redeploy under a file lock (`ServiceRegistry.ensure`) so N clients that start together deploy
  once. A different checkout deploys a side app (`app_name_for`) instead of flipping the shared
  deployment under other clients' running jobs. Do not edit a shared service's source under running
  jobs; put the fix in the client.
- Idle costs nothing: `min_containers=0`, short `scaledown_window` (`service.IDLE_FREE_KWARGS`).
- At >= 100 missing small files, send them as **one gzip tarball** to a tiny function that writes
  each file atomically and commits (`volume_sync.push_bundle_modal`). 300 files took 14.9 s and a
  full set ~40 s. Latency-bound transfers: bundle.
- Compress result payloads on the wire (we measured 6.2x less, and the client used 45% less CPU).

## L7 — An explicit account pool with failover

**What happened.** Prepaid accounts ran dry in the middle of runs. A shared `~/.modal.toml` that
also held other projects' profiles silently fell back to the **first** profile in the file, which
was someone else's account.

**Rules** (`providers/accounts.py`, `failure.py`):
- An explicit, ordered list of *our* accounts. Nothing outside it is ever used.
- An account is exhausted when the provider says so ("spend limit", "workspace disabled", "exceeded
  its", 402) or its known credit is below `min_credit`. The next healthy account is chosen in list
  order, and exhaustion is persisted with a timestamp.
- Account-level errors classify as `ErrorClass.budget`: never retried, because a retry on the same
  account fails the same way. `guard_stream` re-raises them unchanged instead of falling back.
- Fewer than `min_healthy` accounts left: one alert per 6 h asks a human for the next one. The pool
  never adds an account itself.
- Pin `MODAL_PROFILE` in long-running daemons. They keep their account until restarted.

## L8 — Measure the pipe before you fill it

**What happened.** All provider traffic went through an account-specific egress line. One line gave
**263-369 KB/s** against 24.6 MB/s direct: containers sat **~96% idle**, gRPC streams dropped, and
whole chunks retried from zero. Nothing reported it; runs were just slow.

**Rule.** After binding any new account or line, run `hwsched doctor --url <a ~5 MB file>`. Under
~1 MB/s, size jobs to the line (fewer concurrent jobs, smaller payloads, compressed results) and
tell a human. If a job shows no progress after ~10 minutes, diagnose it at once.

---

## Client-box hygiene (not in hwsched, but it bit us)

- **RAM.** 18 concurrent clients plus 10 idle sessions hit the OOM killer 325 times in a day. Gate
  launches on measured RAM per client. Stream results to disk instead of holding them in lists: one
  client held 0.4-1.8 GB of raw results, >100x the data it actually needed. Pause the biggest local
  jobs below a threshold and resume them above another.
- **Disk.** Keep big artifacts (logs, datasets, caches, replays) on remote storage. Caches with
  manifests (pip/uv, ccache, zig, torch-compile) are **all-or-nothing**: deleting part of one by age
  broke every build. When offloading with `rsync --remove-source-files`, use `--files-from` with
  relative paths. A flat list overwrote same-name files after their sources were already deleted.
