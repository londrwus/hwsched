"""Reconcile the two live sources into a single view.

The dashboard can see the same work from two angles:

* **hwsched's run store** -- what was planned, why (rationale), the estimated cost, and
  how the run ended (outcome, failed tasks, error class).
* **Modal's control plane** -- which apps actually ran, when they stopped, and what they
  really cost.

Neither is complete alone: hwsched never learns the real cost synchronously (Modal
reconciles it from billing hours later), and Modal never learns the outcome or the plan.
Serving one *instead of* the other is what made finished jobs disappear -- live-Modal
mode ignored the store entirely, so an hwsched run that had already completed showed up
nowhere once its app stopped.

So the runs/jobs lists are the **join** of the two. hwsched launches apps named
``hwsched-<job name>``, which gives a reliable key; repeated runs of the same job are
disambiguated by picking the closest start time.
"""

from __future__ import annotations

from datetime import datetime

from dashboard.backend.models import JobView, RunView, SummaryResponse

APP_PREFIX = "hwsched-"
# How far apart an hwsched run and a Modal app may start and still be the same work.
MATCH_WINDOW_S = 3600.0

_ACTIVE_JOB_STATES = {"running", "admitted", "submitted", "retrying"}
_PENDING_JOB_STATES = {"queued", "deferred"}
_SUCCESS_OUTCOMES = {"succeeded"}
_FAILURE_OUTCOMES = {"failed", "partial"}


def _epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def job_key(name: str) -> str:
    """Strip the ``hwsched-`` app prefix so both sides key on the job name."""
    return name[len(APP_PREFIX) :] if name.startswith(APP_PREFIX) else name


def _closest(candidates: list, started: float | None):
    """The candidate starting nearest ``started``, within MATCH_WINDOW_S."""
    if not candidates:
        return None
    if started is None:
        return candidates[0]
    best, best_delta = None, MATCH_WINDOW_S
    for cand in candidates:
        cand_started = _epoch(getattr(cand, "created_at", None) or getattr(cand, "enqueued_at", None))
        if cand_started is None:
            continue
        delta = abs(cand_started - started)
        if delta <= best_delta:
            best, best_delta = cand, delta
    return best


def _index(items: list) -> dict[str, list]:
    out: dict[str, list] = {}
    for item in items:
        out.setdefault(job_key(item.name), []).append(item)
    return out


def merge_runs(modal_runs: list[RunView], store_runs: list[RunView], limit: int) -> list[RunView]:
    """Join hwsched run records with the Modal apps that executed them.

    A matched pair is emitted once, as the hwsched record (it knows the outcome, the
    workload and the estimate) enriched with Modal's real cost, duration and app id.
    Unmatched rows from either side are kept -- work Modal ran that hwsched did not
    launch is still history, and an hwsched run whose app has aged out still happened.
    """
    by_key = _index(modal_runs)
    consumed: set[int] = set()
    merged: list[RunView] = []

    for run in store_runs:
        pool = [c for c in by_key.get(job_key(run.name), []) if id(c) not in consumed]
        match = _closest(pool, _epoch(run.created_at))
        if match is None:
            merged.append(run)
            continue
        consumed.add(id(match))
        merged.append(
            run.model_copy(
                update={
                    "actual_cost_usd": (
                        run.actual_cost_usd if run.actual_cost_usd is not None else match.actual_cost_usd
                    ),
                    "duration_s": run.duration_s if run.duration_s is not None else match.duration_s,
                    "finished_at": run.finished_at or match.finished_at,
                    "app_id": match.app_id,
                    "environment": match.environment,
                }
            )
        )

    merged.extend(m for m in modal_runs if id(m) not in consumed)
    merged.sort(key=lambda v: (v.finished_at or v.created_at or ""), reverse=True)
    return merged[:limit]


def merge_jobs(modal_jobs: list[JobView], store_jobs: list[JobView], limit: int) -> list[JobView]:
    """Join in-flight hwsched queue entries with the Modal apps currently up.

    Prefers the hwsched view (real plan: cores, memory, fan-out, rationale) and carries
    over the Modal app id so the row still deep-links to the live app.
    """
    by_key = _index(modal_jobs)
    consumed: set[int] = set()
    merged: list[JobView] = []

    for job in store_jobs:
        pool = [c for c in by_key.get(job_key(job.name), []) if id(c) not in consumed]
        match = _closest(pool, _epoch(job.enqueued_at))
        if match is None:
            merged.append(job)
            continue
        consumed.add(id(match))
        merged.append(
            job.model_copy(
                update={
                    "app_id": match.app_id,
                    "environment": match.environment,
                    "actual_cost_usd": (
                        job.actual_cost_usd if job.actual_cost_usd is not None else match.actual_cost_usd
                    ),
                }
            )
        )

    merged.extend(m for m in modal_jobs if id(m) not in consumed)
    merged.sort(key=lambda v: v.enqueued_at, reverse=True)
    merged.sort(key=lambda v: 0 if v.state in _ACTIVE_JOB_STATES else 1)
    return merged[:limit]


def merge_summary(base: SummaryResponse, jobs: list[JobView], runs: list[RunView]) -> SummaryResponse:
    """Recount the job/run KPIs from the merged lists.

    Budget and spend on ``base`` are left untouched -- those come from Modal and are the
    authoritative figures the budget guard is judged against. Only the counts that the
    billing report alone could not answer are recomputed. Runs whose outcome Modal does
    not expose ("finished") count toward the total but are excluded from the success
    rate rather than being optimistically scored as successes.
    """
    succeeded = sum(1 for r in runs if r.outcome in _SUCCESS_OUTCOMES)
    failed = sum(1 for r in runs if r.outcome in _FAILURE_OUTCOMES)
    known = succeeded + failed
    return base.model_copy(
        update={
            "active_jobs": sum(1 for j in jobs if j.state in _ACTIVE_JOB_STATES),
            "queued_jobs": sum(1 for j in jobs if j.state in _PENDING_JOB_STATES),
            "succeeded_jobs": succeeded,
            "failed_jobs": failed,
            "runs_this_month": len(runs),
            "success_rate": round(succeeded / known, 4) if known else 0.0,
        }
    )
