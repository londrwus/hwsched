"""QueueEntry -- one persisted, prioritized job awaiting dispatch (docs/06 section 2).

The priority queue holds JobSpecs submitted faster than the free tier can run them (or
when the user wants to cap spend rate). Each entry is persisted in the store so a crash
or restart reconnects rather than orphaning work (docs/06 "Graceful shutdown"). The
dispatcher admits entries under the workspace concurrency caps + budget, ordered by
priority, then earliest deadline, with an aging bump so low-priority work never starves.

The entry embeds the whole ``JobSpec`` (the queue is provider-agnostic); ``priority`` and
``deadline_s`` are denormalized copies kept only so the store can index/order cheaply.
Once admitted, ``plan`` records the ResourcePlan we reserved capacity for, so an
in-flight entry's footprint can be recomputed after a restart without re-planning.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.enums import JobState
from hwsched.spec.job import JobSpec
from hwsched.spec.plan import ResourcePlan
from hwsched.spec.telemetry import Handle

# State groupings for the queue lifecycle. Pending entries are dispatch candidates;
# active entries occupy workspace capacity; terminal entries are done.
PENDING_STATES: frozenset[JobState] = frozenset(
    {JobState.queued, JobState.deferred, JobState.retrying}
)
ACTIVE_STATES: frozenset[JobState] = frozenset(
    {JobState.admitted, JobState.submitted, JobState.running}
)
TERMINAL_STATES: frozenset[JobState] = frozenset(
    {JobState.succeeded, JobState.failed, JobState.canceled}
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class QueueEntry(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: uuid4().hex)
    spec: JobSpec
    state: JobState = JobState.queued

    # Denormalized from the spec for cheap ordering/indexing (set by ``of``).
    priority: int = 0
    deadline_s: int | None = None

    enqueued_at: str = Field(default_factory=_now_iso)
    updated_at: str = Field(default_factory=_now_iso)
    attempts: int = 0  # how many times this job has been run (admitted + submitted)
    oom_retries: int = 0  # memory-escalation ladder steps already taken (docs/08 A1)
    oom_base_mib: int | None = None  # original plan memory the ladder multiplies
    partial_generation: int = 0  # per-task-retry lineage depth for a partial sweep (D5)

    # Set once admitted+submitted: the plan whose footprint we reserved, its handles,
    # and the committed ``high`` estimate (so the ledger reservation can be traced).
    plan: ResourcePlan | None = None
    handle: Handle | None = None  # kept so a restart can reap an in-flight job
    run_id: str | None = None
    handle_id: str | None = None
    est_cost_high: float | None = None

    last_error: str | None = None
    message: str | None = None

    # ------------------------------------------------------------------ #
    @classmethod
    def of(cls, spec: JobSpec) -> QueueEntry:
        """Build a fresh queued entry from a spec (copies priority + deadline out)."""
        return cls(spec=spec, priority=spec.priority, deadline_s=spec.deadline)

    @property
    def is_pending(self) -> bool:
        return self.state in PENDING_STATES

    @property
    def is_active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def touch(self, **changes: Any) -> None:
        """Apply field changes and bump ``updated_at`` in one step."""
        for key, value in changes.items():
            setattr(self, key, value)
        self.updated_at = _now_iso()
