"""Run store / ledger protocols + the ledger state object (docs/05).

Protocols keep the profiler and scheduler decoupled from the concrete SQLite store:
the profiler depends only on ``HistoryStore``; the budget guard reads a ``LedgerState``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from hwsched.spec import HistorySignals, NativeCron, QueueEntry, RunRecord, Schedule
from hwsched.spec.enums import JobState


def current_billing_window(now: datetime | None = None) -> str:
    """Monthly window key (``"YYYY-MM"``). Modal credits reset monthly and do not
    roll over; the ledger sums actual cost within the current window."""
    now = now or datetime.now(UTC)
    return f"{now.year:04d}-{now.month:02d}"


class LedgerState(BaseModel):
    """Snapshot the budget guard evaluates against."""

    model_config = ConfigDict(validate_assignment=True)

    window: str
    monthly_budget_usd: float = 30.0
    reserve_usd: float = 3.0
    spent_this_month: float = 0.0
    committed: float = 0.0

    @property
    def remaining(self) -> float:
        """Budget still available for new commitments (never negative for callers)."""
        return self.monthly_budget_usd - self.spent_this_month - self.committed - self.reserve_usd

    @property
    def used_fraction(self) -> float:
        if self.monthly_budget_usd <= 0:
            return 1.0
        return (self.spent_this_month + self.committed) / self.monthly_budget_usd


@runtime_checkable
class HistoryStore(Protocol):
    """Narrow interface the profiler depends on (Stage 0 history lookup)."""

    def lookup_history(self, signature: str) -> HistorySignals: ...


@runtime_checkable
class LedgerStore(Protocol):
    def ledger_state(self) -> LedgerState: ...

    def commit(self, job_id: str, amount_usd: float) -> None: ...

    def reconcile(self, record: RunRecord) -> None: ...


@runtime_checkable
class QueueStore(Protocol):
    """Persisted priority queue surface (docs/06 section 2). Survives restarts so the
    dispatcher reconnects in-flight work instead of orphaning it."""

    def enqueue(self, entry: QueueEntry) -> None: ...

    def update_queue_entry(self, entry: QueueEntry) -> None: ...

    def get_queue_entry(self, entry_id: str) -> QueueEntry | None: ...

    def list_queue(
        self, states: Iterable[JobState] | None = None, limit: int = 200
    ) -> list[QueueEntry]: ...

    def pending_entries(self) -> list[QueueEntry]: ...

    def active_entries(self) -> list[QueueEntry]: ...


@runtime_checkable
class ScheduleStore(Protocol):
    """Persisted recurring-schedule surface (docs/06 section 3). Survives restarts so
    the scheduler resumes without double-firing."""

    def add_schedule(self, schedule: Schedule) -> None: ...

    def update_schedule(self, schedule: Schedule) -> None: ...

    def get_schedule(self, schedule_id: str) -> Schedule | None: ...

    def list_schedules(self, *, enabled_only: bool = False) -> list[Schedule]: ...

    def remove_schedule(self, schedule_id: str) -> bool: ...


@runtime_checkable
class NativeCronStore(Protocol):
    """Tracks provider-native crons so hwsched can honor the deployed-cron cap
    (Modal Starter = 5) without a failed deploy (docs/08 C4)."""

    def record_native_cron(self, cron: NativeCron) -> None: ...

    def list_native_crons(self) -> list[NativeCron]: ...

    def remove_native_cron(self, key: str) -> bool: ...


@runtime_checkable
class RunStore(
    HistoryStore, LedgerStore, QueueStore, ScheduleStore, NativeCronStore, Protocol
):
    """Full store surface used by the scheduler."""

    def record_run(self, record: RunRecord) -> None: ...

    def get_run(self, run_id: str) -> RunRecord | None: ...

    def list_runs(self, limit: int = 20) -> list[RunRecord]: ...

    def completed_run_for_key(self, idempotency_key: str) -> RunRecord | None: ...
