"""Per-task retry of a partial sweep (docs/08 D5).

When a fan-out job finishes ``partial`` -- some tasks succeeded, some failed -- retrying
the *whole* job would rerun the tasks that already succeeded (wasted spend, and for
non-idempotent work, wrong). Instead the scheduler spawns a follow-up run over *only*
the failed task inputs.

This module is the pure part: given the original JobSpec and the failed task indices it
builds a new single-purpose JobSpec whose ``tasks`` are exactly the failed inputs. It is
provider-agnostic and I/O-free; the dispatcher enqueues the result so it flows through
the normal admission-control + budget path (its cost then reflects only the retried
tasks). Bounding the number of follow-ups lives in the dispatcher (``partial_generation``
vs ``scheduler.max_partial_retries``) so a deterministically-failing subset can't loop.
"""

from __future__ import annotations

from hwsched.spec import JobSpec

_GEN_SEP = "#pt"


def _base_name(name: str) -> str:
    """Strip any prior ``#ptN`` suffix so retry names don't grow unbounded."""
    return name.split(_GEN_SEP, 1)[0]


def build_partial_retry_spec(
    spec: JobSpec, failed_indices: list[int], *, generation: int
) -> JobSpec | None:
    """A JobSpec that runs ONLY *failed_indices* of *spec*'s fan-out, or None if there is
    nothing to retry (no valid indices, or a single-task job that can't be partial)."""
    inputs = list(spec.enumerate_tasks())
    if len(inputs) <= 1:
        return None
    seen: set[int] = set()
    subset = []
    for i in failed_indices:
        if 0 <= i < len(inputs) and i not in seen:
            seen.add(i)
            subset.append(inputs[i])
    if not subset:
        return None

    retry = spec.model_copy(deep=True)
    # A retry is an explicit task list; clear the grid/count so validation accepts it and
    # ``resolved_n_tasks`` reflects only the failed subset (its cost is the subset's cost).
    retry.params = {}
    retry.tasks = subset
    retry.n_tasks = None
    retry.name = f"{_base_name(spec.name)}{_GEN_SEP}{generation}"
    retry.schedule = None  # a one-shot recovery run, never a native cron (docs/08 C4)
    # Distinct task set -> a distinct idempotency key (recomputed), so it is not treated as
    # a duplicate of the original and is not skipped (docs/08 D3).
    retry.idempotency_key = None
    return retry
