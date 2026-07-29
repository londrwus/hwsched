# hwsched dashboard backend

A small, **read-only** FastAPI service that serves monitoring data as stable JSON for
the dashboard frontend. It draws on:

1. **live Modal** — for accounts configured with a `token_id` + `token_secret`, it pulls
   real month-to-date spend, running/deployed apps, and the per-app/per-resource billing
   breakdown straight from each account's Modal control plane (`modal_live.py`).
2. **live hwsched store** — the local SQLite run store / ledger via the `hwsched` package.
3. **sample** — a rich built-in dataset spanning three accounts, so the dashboard is
   never blank.

Modal and the hwsched store are **combined, not ranked** (`merge.py`): Modal is
authoritative for spend and live app state, while the store supplies run history,
outcomes and plans that Modal does not know. Serving one *instead of* the other is what
made finished jobs disappear from the dashboard entirely.

It is **read-only everywhere**: it never writes to or creates a store, and — although it
now imports the Modal SDK for the live path — it only *reads* (identity, billing, app
list); it never deploys, submits, or mutates anything on Modal.

## Layout

```
dashboard/backend/
  app.py                 FastAPI app + endpoints + source resolution (modal|hwsched|sample)
  __main__.py            `python -m dashboard.backend` -> uvicorn on :8787
  accounts.py            Account model + resolution (accounts.json -> default) + store ownership
  modal_live.py          Live Modal fetch (workspace, spend, apps, billing) + TTL caches
  live.py                Builders: ModalSnapshot -> response models (the live-Modal path)
  data.py                AccountData + live store loader + flatten/aggregate helpers
  merge.py               Joins hwsched runs/jobs with the Modal apps that executed them
  sample_data.py         3-account sample dataset (real hwsched model instances)
  models.py              Pydantic response models (the JSON contract)
  requirements.txt       fastapi, uvicorn[standard], pydantic, pyyaml, modal
  accounts.example.json  copy to accounts.json to point at real stores / Modal accounts
  tests/                 pytest: live builders, billing windows, source merge, API in modal mode
```

## Install

From the repository root (`C:\Users\Lenovo\Documents\hardware-scheduler`):

```powershell
python -m venv dashboard/backend/.venv
dashboard/backend/.venv/Scripts/python.exe -m pip install -r dashboard/backend/requirements.txt
```

`hwsched` itself is **not** pip-installed into this venv; `app.py` adds the repo root to
`sys.path` so `import hwsched` resolves from source regardless of the current directory.

## Run

From the repository root:

```powershell
# option A (module entrypoint)
dashboard/backend/.venv/Scripts/python.exe -m dashboard.backend

# option B (uvicorn directly)
dashboard/backend/.venv/Scripts/python.exe -m uvicorn dashboard.backend.app:app --port 8787
```

Server: **http://127.0.0.1:8787** (port **8787**). Interactive docs at `/docs`.

CORS is enabled for the dev/preview frontends `http://localhost:5173` and
`http://localhost:4173` (GET only).

## Environment variables

| Variable                | Effect                                                                 |
|-------------------------|------------------------------------------------------------------------|
| `HWSCHED_DASH_SAMPLE=1` | Force **sample** mode regardless of live stores.                       |
| `HWSCHED_DASH_HOST`     | Bind host for `python -m dashboard.backend` (default `127.0.0.1`).     |
| `HWSCHED_DASH_PORT`     | Bind port for `python -m dashboard.backend` (default `8787`).          |
| `HWSCHED_STORE_PATH`    | (from hwsched) overrides the default account's store path.             |
| `HWSCHED_MONTHLY_USD`   | (from hwsched) overrides the monthly budget used by `load_config()`.   |

## Accounts

The dashboard models "accounts" as a thin config layer, resolved in this order:

1. `dashboard/backend/accounts.json` if present (git-ignored — **holds the Modal API
   tokens; never commit it**). Copy `accounts.example.json` to `accounts.json` and edit.
   A **live Modal** account (real data):
   ```json
   {
     "id": "prod", "name": "Prod Signals", "plan": "Starter $30",
     "monthly_budget_usd": 30.0, "color": "#f472b6",
     "token_id": "ak-...", "token_secret": "as-..."
   }
   ```
   A **store-backed** account (local hwsched SQLite):
   ```json
   {
     "id": "research", "name": "Research Fund",
     "config_path": "hwsched.research.toml", "store_path": ".hwsched_runs/research.db",
     "monthly_budget_usd": 30.0, "color": "#a78bfa"
   }
   ```
   All non-`id`/`name` fields are optional. `token_id`+`token_secret` select the live
   Modal path; `store_path` overrides the config's `[store] path`.
2. Otherwise a single `default` account using `load_config()` on the repo default.

## Source selection

- `HWSCHED_DASH_SAMPLE=1` -> **sample**.
- Otherwise, if **any** account has Modal credentials and its live fetch succeeds ->
  **live · modal** (real Modal data across all such accounts), with the hwsched store
  merged in for history/outcomes/schedules.
- Otherwise the local hwsched stores are read; if any has queue entries or runs ->
  **live · store**. If all are empty -> **sample**.
- Reported by `/api/health` as `mode` (`"live"` | `"sample"`) and `source`
  (`"modal"` | `"hwsched"` | `"sample"`).

**Store ownership.** hwsched keeps one run store, for whichever workspace it is
authenticated against, so the repo-default store is claimed by exactly one account —
the one whose `token_id` matches `MODAL_TOKEN_ID` or the active `~/.modal.toml` profile
(`accounts.store_owner_ids`). Accounts naming their own `config_path`/`store_path`
always own those. Without this, one local store's runs would be duplicated under every
configured account.

Reading is strictly read-only. Live Modal fetches are cached per account (~10s TTL) so
frequent polling never hammers Modal, and any single account's failure (bad token,
network) degrades to that account showing no data rather than failing the whole request.

**Spend.** Month-to-date spend is the larger of Modal's **billing report** total and the
summary's `metered_cost`, so neither a lagging report nor a failed summary call can
under-report against a hard budget. The report is fetched as a **daily** window for the
closed part of the month plus an **hourly** window for the last ≤7 days — daily
resolution omits the current, still-open day, which meant anything run today billed $0.
Because Modal rate-limits the billing report, it is on its own long TTL (30 min; closed
days are cached and never refetched) and fetched one account at a time; a rate limit
retains the last good rows and raises a "spend data is stale" alert instead of silently
showing $0. Remaining balance/credits is not exposed by Modal's API, so "remaining" =
`monthly_budget_usd - spend` against the budget you configure per account.

## Endpoints

All endpoints are `GET`, read-only, and return JSON. List endpoints accept an optional
`?account=<id>` to scope to one account; omitted = all accounts aggregated.

### `GET /api/health`
```json
{
  "mode": "sample",
  "accounts": [{"id": "starter", "name": "Starter", "plan": "Starter $30"}],
  "generated_at": "2026-07-24T10:35:41.360974+00:00"
}
```

### `GET /api/accounts`
Array of account rows:
```json
[{
  "id": "starter", "name": "Starter", "plan": "Starter $30", "color": "#22d3ee",
  "monthly_budget_usd": 30.0, "spent_usd": 12.4, "committed_usd": 1.1,
  "remaining_usd": 13.5, "used_fraction": 0.45, "active_jobs": 2, "queued_jobs": 1
}]
```

### `GET /api/summary?account=`
Aggregate KPIs (see the sample below). `gpu_used`/`containers_used` are summed from
`plan.concurrent_gpus`/`plan.concurrent_containers` over **active** queue entries;
`gpu_cap`/`containers_cap` are the per-workspace Modal free-tier caps (10 / 100) summed
across accounts in scope. `succeeded_jobs`/`failed_jobs`/`runs_this_month`/`success_rate`
are computed over run records. `alerts` are per-account budget-threshold strings.

### `GET /api/jobs?account=&state=&workload=&limit=`
Array of `JobView` (queue entry + embedded JobSpec + ResourcePlan flattened). `state`
and `workload` filter by exact value; `limit` defaults to 50, most-recent first, with
non-terminal jobs kept ahead of terminal ones.

### `GET /api/runs?account=&limit=`
Array of `RunView` (RunRecord flattened). `limit` defaults to 100, most-recent first.

### `GET /api/budget?account=`
```json
{
  "ledgers": [{
    "account_id": "starter", "account_name": "Starter", "window": "2026-07",
    "monthly_budget_usd": 30.0, "reserve_usd": 3.0, "spent_this_month": 12.4,
    "committed": 1.1, "remaining": 13.5, "used_fraction": 0.45
  }],
  "totals": {
    "monthly_budget_usd": 90.0, "reserve_usd": 9.0, "spent_this_month": 62.9,
    "committed": 4.1, "remaining": 14.0, "used_fraction": 0.7444
  }
}
```

### `GET /api/schedules?account=`
```json
{
  "schedules": [{
    "id": "…", "account_id": "starter", "account_name": "Starter",
    "name": "morning-refresh", "expr": "0 6 * * *", "timezone": "UTC",
    "next_run": "…", "last_run": "…", "catchup": "skip",
    "enabled": true, "is_pipeline": true, "workload": ""
  }],
  "native_crons": {"used": 3, "cap": 15}
}
```
Live Modal accounts have no hwsched schedules, so `schedules` is `[]` there.

### `GET /api/spend?account=`
Real month-to-date spend detail (from Modal's billing report in live mode; derived from
run records otherwise). Powers the frontend's spend chart + top-apps card.
```json
{
  "window": "2026-07",
  "total_usd": 0.0494,
  "series": [{"date": "2026-07-17", "usd": 0.0303}, {"date": "2026-07-19", "usd": 0.0018}],
  "by_resource": [{"resource": "CPU", "usd": 0.043}, {"resource": "A10G", "usd": 0.0}],
  "by_app": [{"app_id": "ap-…", "name": "beacon-train", "environment": "main",
              "device": "cpu", "usd": 0.0302}]
}
```

**Live-mode enrichment on existing endpoints:** `/api/health` adds `source`
(`modal|hwsched|sample`); `/api/summary` adds `data_source`, `spend_series`,
`spend_by_resource`; `/api/accounts` adds `workspace`, `running_tasks`, `ok`; each live
`JobView` (a running Modal app) adds `environment` and `app_id`. All are additive and
default safely for the store/sample paths.

### `GET /api/job/{account}/{app_id}`
Deep detail for one app (the frontend detail page): identity + live state, cost total /
`cost_by_resource` / `cost_by_day`, tasks, device, timeline (`created_at`/`stopped_at`/
`duration_s`), and `modal_url` — a deep-link into Modal's own dashboard for that app
(logs & metrics). Works for both running apps (`AppList`) and completed ones (billing
report). `found=false` when the app isn't in this workspace's current window.
The frontend's **History** tab is powered by `/api/runs` (one row per billed app), and
each history/current row links to this endpoint.

## Response field reference

**JobView**: `id, account_id, account_name, name, workload, framework, entrypoint,
module, function, state, device, gpu_type, gpu_count, cpu_cores, memory_gib, n_workers,
n_tasks, waves, priority, est_cost_usd, actual_cost_usd, data_size_gb, data_source,
deadline_s, preemptible, enqueued_at, updated_at, duration_s, message, rationale[]`.

**RunView**: `id, account_id, account_name, name, workload, device, gpu_type, outcome,
actual_cost_usd, duration_s, n_tasks, n_failed_tasks, peak_mem_mib, gpu_util, cpu_util,
finished_at, created_at, error_class, error_message`.

The full, typed shapes live in [`models.py`](models.py) — mirror them as TypeScript.
