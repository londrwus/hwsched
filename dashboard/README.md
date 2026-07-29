# hwsched dashboard

A read-only web dashboard for **hwsched** — see what compute is running *right now*
across all your Modal accounts: the workload, the entrypoint file, the hardware the
planner chose, and what it costs against the hard monthly budget.

- **Frontend** — React + TypeScript + Vite, Tailwind CSS v4, shadcn/ui components.
  Industrial design system ("concrete × safety orange"); Archivo for UI, JetBrains
  Mono for every machine value (IDs, `file:func`, GPU specs, `$` costs). The design
  source lives in Paper (`hwsched — Compute Scheduler Dashboard`).
- **Backend** — `dashboard/backend/`, a small FastAPI service that serves **real data**
  from one of three sources, richest first: **live Modal** (month-to-date spend, running
  apps and billing breakdown pulled straight from each account's Modal control plane),
  the local hwsched SQLite store, or a built-in sample dataset. Read-only throughout.
  See `dashboard/backend/README.md`.

Accounts are modeled as **workspaces**: configure them in
`dashboard/backend/accounts.json` (see `accounts.example.json`). Give an account a
`token_id` + `token_secret` and the dashboard reads that Modal workspace **live**; the
header pill then reads `Live · Modal`. With no live source it falls back to the sample
dataset, so the dashboard is never blank — the header shows `Live · Modal` /
`Live · store` / `Sample data` / `Offline · demo` so the source is always honest.

## Run it (one command)

From the repo root, `./run.sh` starts backend + frontend together, waits for both to
answer, and prints the URLs. It works in Git Bash on Windows and on Linux.

```bash
./run.sh              # backend + frontend, localhost only
./run.sh --sample     # force the sample dataset (no Modal calls)
./run.sh --test       # backend tests + frontend typecheck, then exit
./run.sh --stop       # free ports 8787 / 5173 and exit
./run.sh --host       # bind 0.0.0.0 for a remote box (exposes real spend - firewall it)
```

### Ubuntu / Debian first-time setup

Ubuntu has no bare `python` and no `venv` until `python3-venv` is installed, and 24.04
ships Node 18 while the frontend wants Node 20+. Run the installer once:

```bash
./install-ubuntu.sh          # apt deps + Node 20 LTS + backend venv + node_modules
./install-ubuntu.sh --verify # re-check an existing install
./run.sh
```

It is idempotent, so re-running it is safe. On a headless/remote box, reach the
dashboard over an SSH tunnel rather than `--host`:

```bash
ssh -N -L 5173:localhost:5173 -L 8787:localhost:8787 <user>@<host>
```

## Run it manually (two terminals)

**1. Backend** (from the repo root):

```bash
# one-time: create the venv + install (see dashboard/backend/README.md)
dashboard/backend/.venv/bin/python -m dashboard.backend        # Linux/macOS
dashboard/backend/.venv/Scripts/python.exe -m dashboard.backend  # Windows
# serves http://127.0.0.1:8787 ; force the sample dataset with HWSCHED_DASH_SAMPLE=1
```

**2. Frontend** (from `dashboard/`):

```bash
npm install       # one-time
npm run dev        # http://localhost:5173  (proxies /api -> :8787)
```

Open http://localhost:5173. If the backend is down the app falls back to bundled
sample data automatically.

## Build

```bash
npm run build      # tsc --noEmit + vite build -> dist/
npm run preview    # serve the production build
```

Point the app at a non-default API with `VITE_API_URL` (build time) or
`HWSCHED_API_URL` (dev-proxy target).

## Layout

```
dashboard/
  src/
    lib/         types.ts (mirrors the API), api.ts (client + mock fallback),
                 mock.ts (offline sample), status.ts + utils.ts (formatting)
    components/
      ui/        shadcn/ui primitives (card, badge, button, dropdown-menu, avatar…)
      Header, KpiStrip, JobsTable, JobDetail, BudgetByAccount, SpendBreakdown,
      SchedulesCard, AccountSwitcher …
    App.tsx      react-query wiring, account switcher state, hash routing, page layout
  backend/       FastAPI read-only API over live Modal + the hwsched store (separate README)
```

The **Current jobs** card has a `Current | History` toggle (History = completed apps this
month, deep-linkable at `#/history`). Clicking any row opens a **job detail page**
(`#/job/<account>/<app_id>`) with state, timeline, cost-by-resource breakdown, copyable
identifiers, and an **Open in Modal** deep-link to that app's logs/metrics. The detail
page is also designed in the Paper file as the `Job Detail — Desktop` artboard.
