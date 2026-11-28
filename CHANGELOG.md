# Changelog

All notable changes to `hwsched`. Newest first.

## Unreleased

### Added — field-tested guards from a month of heavy Modal fan-out ([docs/12](docs/12-field-lessons.md))

- **CPU pinning** (`[modal] pin_cpu = true`, default): `@app.function(cpu=(n, n))`. A bare
  float is only a request; containers burst and Modal bills the burst (~3-4x the estimate).
- **Stall guard in `ModalProvider`**: `status()` no longer counts a dropped client connection
  as a failed task. A call still running `timeout_s x waves + stall_grace_s` after submit is
  cancelled and reported as a timeout, so the retry ladder re-runs it. `results()` is bounded by
  `results_timeout_s`.
- **`hwsched/providers/remote.py`**: `wait_call` (poll slices, re-attach on drop),
  `guarded_call` (cancel + re-spawn a stalled deterministic call), `bounded_spawn` (width-capped
  fan-out that cancels stragglers), `guard_stream` (silent-stream watchdog), `run_isolated`
  (fresh-process retries with a hard timeout).
- **Live bill** (`hwsched/budget/billing.py`, `ModalProvider.billed_usd`, `hwsched budget
  --live`): `used = max(ledger, bill)`, TTL-cached, timestamped, and loud when unreadable (never a
  silent $0).
- **Budget policies** (`hwsched/budget/policy.py`): priority reserve, raise-only lane/program
  caps re-read at every check, measured per-unit reservations, pacing, burn rate and runway,
  bill/estimate ratio, one warning per limit per day.
- **Fair-share leases** (`hwsched/scheduler/share.py`, `hwsched share`, `[modal] fair_share`):
  max-min water-filling of the workspace container cap across the jobs that are running.
- **Deployed services** (`hwsched/providers/service.py`): content versioning, a lock-guarded
  redeploy, side apps per checkout. **Volume sync** (`providers/volume_sync.py`):
  content-addressed names, and one gzip tarball call for many small files.
- **Account pool** (`providers/accounts.py`): an ordered list of our accounts, exhaustion
  detection, failover, and a runway alert. Account-level errors (spend limit, disabled workspace,
  402) now classify as `ErrorClass.budget` and are never retried.
- **Per-job attribution** (`cost/attribution.py`) of container-seconds on a shared deployment.
  **Result cache** (`store/result_cache.py`): content-keyed, so identical tasks run once.
- **`hwsched doctor [--url]`**: checks the SDK and CLI, CPU pinning, the stall guard, egress and
  line throughput.
- 30 new tests (`tests/test_field_*.py`), including mock stalls.

### Fixed — the dashboard stopped losing finished jobs, spend and history

After running jobs, only *current jobs* updated: history stayed empty, spend and the
breakdown stayed flat, and a job vanished from the dashboard entirely the moment it
finished. Five distinct causes, all verified against live Modal accounts:

- **Sources were ranked, not merged.** With Modal credentials present the dashboard
  served Modal data *instead of* the hwsched store, so runs hwsched had recorded —
  names, outcomes, plans, estimates — were never shown. Modal and the store are now
  joined per endpoint (`dashboard/backend/merge.py`): Modal stays authoritative for
  spend and live app state, the store supplies history and outcomes. Apps named
  `hwsched-<job>` are matched to run records by name + nearest start time, so one row
  carries the hwsched outcome *and* the real Modal cost.
- **Today's spend was always $0.** The billing report was requested at daily
  resolution, which omits the current, still-open day. It is now a daily window for the
  closed part of the month plus an hourly window for the last ≤7 days (Modal's cap),
  split on a UTC midnight so no interval is counted twice.
- **Modal rate-limits the billing report.** The 12-second background refresh across 6
  accounts tripped `ResourceExhaustedError`, and the failure was swallowed — leaving an
  empty report that read as "$0 spent, no history". Billing now has its own 30-minute
  TTL (closed days are cached and never refetched), goes out one account at a time, and
  on failure retains the last good rows and raises a **"spend data is stale"** alert
  instead of silently showing zero. Headline spend also falls back to the summary's
  `metered_cost`, so the budget figure stays live even while the report is throttled.
- **Every app timestamp was `None`.** `_ts()` only understood protobuf `Timestamp`
  messages; current Modal SDKs return plain epoch floats, so `created_at`/`stopped_at`
  silently decoded to `None` and jobs fell back to "now".
- **Finished apps were dropped from both tabs** — filtered out of current jobs as
  non-live, and missing from history until billing caught up a day later. Apps that have
  stopped are now history immediately, with cost attached once billing reconciles.
  Their outcome is reported as `finished`, not `succeeded`: `AppList` does not say
  whether the work itself passed, and unknown outcomes are excluded from the success
  rate rather than scored optimistically.

Also: the repo-default hwsched store is now claimed by exactly one account (matched on
`MODAL_TOKEN_ID` / the active `~/.modal.toml` profile) instead of being read once per
configured account, which would have duplicated one store's runs across all six.
`RunView` gains `est_cost_usd`, `source`, `environment` and `app_id`; the history table
shows `~$x est` until Modal reconciles the real figure, then `$x billed`.

### Added — research fan-out enablement

Two additions that together make hwsched usable for **research fan-outs** (before: a container
had no way to bring its dependencies *and* no way to hand results back, so a data/backtest sweep
could not actually use it):

- **Result collection.** `run(spec, collect_results=True)` now pulls the fan-out's per-task
  **return values** back onto `RunResult.results` (in task order) once the run finishes. New
  `Provider.results(handle)` contract, implemented by `ModalProvider` (fetches each spawned
  `FunctionCall`, flattens per-chunk lists; a failed chunk is padded with `None` from the
  new `chunk_lens` in the handle so the list stays index-aligned) and `FakeProvider` (echoes
  task inputs as stand-ins, since it runs no user code). Off by default — the common
  fire-and-forget / persist-to-Volume path pays no `fc.get()` round-trip.
  *Live-verified on Modal:* `square(7)` → `[{"x": 7, "square": 49}]`.

- **`pip` dependencies on the image.** New `JobSpec.pip: list[str]` layers extra requirements
  (`["pandas", "yfinance"]`) onto the base image (registry `image` or the default debian-slim)
  before the local source is mounted, so a job can bring its research stack without pre-baking
  a custom image. Folded into the idempotency key (a dependency-set change is a new run).
  *Live-verified on Modal:* a 4-task numpy Monte-Carlo fan-out (`pip=["numpy"]`,
  `collect_results=True`) returned four π estimates (mean 3.1407).

Combined, these let a real downstream project fan its screen out over a CPU pool: a 10-security
SEC-fundamentals screen (militia `research.modal_screen:growth_for_cik`, `pip=["pandas","numpy"]`,
package mounted, `collect_results=True`) ran on Modal and returned rows matching the local run.

### Notes
- The live Modal submit path (previously "written, needs credentials") is now exercised
  end-to-end on an authenticated account.
- `RunResult.results` is `None` when not collected and `[]` when collection was attempted but
  empty; per-task payloads must be picklable/JSON-able — large artifacts still belong on a Volume.
