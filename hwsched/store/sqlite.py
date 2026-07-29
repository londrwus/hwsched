"""SQLite run store + budget ledger (docs/05 "Run store & ledger").

Local-first, provider-agnostic persistence for ``RunRecord``s plus the monthly
budget ledger. Backs the frozen ``RunStore`` Protocol (``hwsched/store/base.py``).

Design points tied to the edge-case catalog:
- **D3 idempotency:** ``completed_run_for_key`` returns the most recent *succeeded*
  run for an ``idempotency_key`` so the scheduler can skip identical reruns.
- **B3 committed accounting:** ``commit`` reserves an in-flight estimate; ``reconcile``
  drops the commitment and records the actuals, so ``committed`` never double-counts.
- **B6 billing window:** every run is filed under the monthly window derived from its
  own completion timestamp (``current_billing_window``), so spend is not misattributed
  across a credit reset.

The whole ``RunRecord`` is serialized to a JSON text column (``model_dump_json`` /
``model_validate_json``); the extra scalar columns exist only to index/aggregate.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from hwsched.spec import (
    ACTIVE_STATES,
    PENDING_STATES,
    HistorySignals,
    NativeCron,
    QueueEntry,
    RunRecord,
    Schedule,
)
from hwsched.spec.enums import JobState, Outcome
from hwsched.store.base import LedgerState, current_billing_window


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _window_for_record(record: RunRecord) -> str:
    """Monthly window a run's spend belongs to -- from its completion time (B6).

    Prefer ``finished_at`` (when the cost was actually incurred); fall back to
    ``created_at``; fall back to the current window if neither parses.
    """
    stamp = record.finished_at or record.created_at
    if not stamp:
        return current_billing_window()
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return current_billing_window()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return current_billing_window(dt)


def _p95(values: list[float]) -> float | None:
    """Ceil-index p95 over a plain Python list (small histories; no numpy)."""
    if not values:
        return None
    ordered = sorted(values)
    idx = math.ceil(0.95 * len(ordered)) - 1
    idx = min(max(idx, 0), len(ordered) - 1)
    return ordered[idx]


def _mean(values: list[float]) -> float | None:
    """Mean ignoring ``None`` entries; ``None`` when nothing remains."""
    present = [v for v in values if v is not None]
    if not present:
        return None
    return sum(present) / len(present)


def _cv(values: list[float]) -> float | None:
    """Coefficient of variation (population stdev / mean) over present values.

    ``None`` when fewer than 2 samples or the mean is non-positive. Measures how
    consistent past runs were -> drives data-driven confidence + the cost range."""
    present = [v for v in values if v is not None]
    if len(present) < 2:
        return None
    mean = sum(present) / len(present)
    if mean <= 0:
        return None
    var = sum((v - mean) ** 2 for v in present) / len(present)
    return math.sqrt(var) / mean


class SqliteStore:
    """Concrete ``RunStore`` backed by a single long-lived sqlite3 connection.

    The connection is opened with ``check_same_thread=False`` and kept for the
    store's lifetime so an in-memory (``":memory:"``) database survives across calls.
    """

    def __init__(
        self, path: str, *, monthly_budget_usd: float = 30.0, reserve_usd: float = 3.0
    ) -> None:
        self.path = path
        self._monthly_budget_usd = float(monthly_budget_usd)
        self._reserve_usd = float(reserve_usd)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._create_tables()

    # ------------------------------------------------------------------ #
    # Schema
    # ------------------------------------------------------------------ #
    def _create_tables(self) -> None:
        with self._conn:
            self._conn.execute(
                'CREATE TABLE IF NOT EXISTS runs ('
                "  id TEXT PRIMARY KEY,"
                "  signature TEXT NOT NULL,"
                "  idempotency_key TEXT,"
                '  "window" TEXT NOT NULL,'
                "  actual_cost REAL,"
                "  outcome TEXT NOT NULL,"
                "  finished_at TEXT,"
                "  created_at TEXT NOT NULL,"
                "  json TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_signature ON runs(signature)"
            )
            self._conn.execute(
                'CREATE INDEX IF NOT EXISTS idx_runs_window ON runs("window")'
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_key ON runs(idempotency_key)"
            )
            self._conn.execute(
                'CREATE TABLE IF NOT EXISTS commitments ('
                "  job_id TEXT PRIMARY KEY,"
                "  amount REAL NOT NULL,"
                '  "window" TEXT NOT NULL,'
                "  created_at TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS queue ("
                "  id TEXT PRIMARY KEY,"
                "  state TEXT NOT NULL,"
                "  priority INTEGER NOT NULL,"
                "  deadline_s INTEGER,"
                "  enqueued_at TEXT NOT NULL,"
                "  updated_at TEXT NOT NULL,"
                "  json TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_queue_state ON queue(state)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schedules ("
                "  id TEXT PRIMARY KEY,"
                "  enabled INTEGER NOT NULL,"
                "  next_run TEXT NOT NULL,"
                "  created_at TEXT NOT NULL,"
                "  json TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS native_crons ("
                "  key TEXT PRIMARY KEY,"
                "  provider TEXT NOT NULL,"
                "  created_at TEXT NOT NULL,"
                "  json TEXT NOT NULL"
                ")"
            )

    # ------------------------------------------------------------------ #
    # RunStore
    # ------------------------------------------------------------------ #
    def record_run(self, record: RunRecord) -> None:
        """Upsert a run by ``record.id``. A non-null ``actual_cost`` counts as spend
        for the run's billing window."""
        row = (
            record.id,
            record.signature,
            record.idempotency_key,
            _window_for_record(record),
            record.actual_cost_usd,
            record.outcome.value,
            record.finished_at,
            record.created_at,
            record.model_dump_json(),
        )
        with self._conn:
            self._conn.execute(
                "INSERT INTO runs ("
                '  id, signature, idempotency_key, "window", actual_cost,'
                "  outcome, finished_at, created_at, json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "  signature=excluded.signature,"
                "  idempotency_key=excluded.idempotency_key,"
                '  "window"=excluded."window",'
                "  actual_cost=excluded.actual_cost,"
                "  outcome=excluded.outcome,"
                "  finished_at=excluded.finished_at,"
                "  created_at=excluded.created_at,"
                "  json=excluded.json",
                row,
            )

    def lookup_history(self, signature: str) -> HistorySignals:
        """Roll up past runs for *signature* into planner history signals.

        Empty ``HistorySignals()`` when no run has that signature.
        """
        rows = self._conn.execute(
            "SELECT json FROM runs WHERE signature = ? "
            'ORDER BY created_at DESC, rowid DESC',
            (signature,),
        ).fetchall()
        if not rows:
            return HistorySignals()
        records = [RunRecord.model_validate_json(r[0]) for r in rows]
        cost_per_task = [r.cost_per_task_usd for r in records if r.cost_per_task_usd is not None]
        durations = [r.duration_s for r in records if r.duration_s is not None]
        task_times = [r.task_time_s for r in records if r.task_time_s is not None]
        return HistorySignals(
            n_runs=len(records),
            p95_peak_mem_mib=_p95([r.peak_mem_mib for r in records if r.peak_mem_mib is not None]),
            mean_cpu_util=_mean([r.cpu_util for r in records]),
            mean_gpu_util=_mean([r.gpu_util for r in records]),
            p95_duration_s=_p95(durations),
            mean_cost_per_task_usd=_mean([r.cost_per_task_usd for r in records]),
            last_outcome=records[0].outcome.value,  # rows are most-recent-first
            mean_task_time_s=_mean(task_times),
            task_time_cv=_cv(task_times),
            cost_cv=_cv(cost_per_task),
            duration_cv=_cv(durations),
        )

    def ledger_state(self) -> LedgerState:
        """Snapshot of the current billing window for the budget guard."""
        window = current_billing_window()
        spent = self._conn.execute(
            'SELECT COALESCE(SUM(actual_cost), 0.0) FROM runs '
            'WHERE "window" = ? AND actual_cost IS NOT NULL',
            (window,),
        ).fetchone()[0]
        committed = self._conn.execute(
            "SELECT COALESCE(SUM(amount), 0.0) FROM commitments"
        ).fetchone()[0]
        return LedgerState(
            window=window,
            monthly_budget_usd=self._monthly_budget_usd,
            reserve_usd=self._reserve_usd,
            spent_this_month=float(spent),
            committed=float(committed),
        )

    def commit(self, job_id: str, amount_usd: float) -> None:
        """Reserve an in-flight estimate against the budget (commit-on-submit, B3)."""
        with self._conn:
            self._conn.execute(
                'INSERT INTO commitments (job_id, amount, "window", created_at) '
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET "
                "  amount=excluded.amount,"
                '  "window"=excluded."window",'
                "  created_at=excluded.created_at",
                (job_id, float(amount_usd), current_billing_window(), _now_iso()),
            )

    def reconcile(self, record: RunRecord) -> None:
        """Drop the run's commitment then record its actuals (reconcile-on-finish, B3).

        Matches the commitment on ``record.id`` or ``record.handle_id`` so committed
        estimate is replaced by measured spend.
        """
        keys = [k for k in (record.id, record.handle_id) if k]
        if keys:
            placeholders = ",".join("?" for _ in keys)
            with self._conn:
                self._conn.execute(
                    f"DELETE FROM commitments WHERE job_id IN ({placeholders})",
                    tuple(keys),
                )
        self.record_run(record)

    def get_run(self, run_id: str) -> RunRecord | None:
        row = self._conn.execute(
            "SELECT json FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        return RunRecord.model_validate_json(row[0]) if row else None

    def list_runs(self, limit: int = 20) -> list[RunRecord]:
        rows = self._conn.execute(
            "SELECT json FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [RunRecord.model_validate_json(r[0]) for r in rows]

    def completed_run_for_key(self, idempotency_key: str) -> RunRecord | None:
        """Most recent *succeeded* run for an idempotency key, else ``None`` (D3)."""
        row = self._conn.execute(
            "SELECT json FROM runs WHERE idempotency_key = ? AND outcome = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (idempotency_key, Outcome.succeeded.value),
        ).fetchone()
        return RunRecord.model_validate_json(row[0]) if row else None

    # ------------------------------------------------------------------ #
    # QueueStore (docs/06 section 2)
    # ------------------------------------------------------------------ #
    def enqueue(self, entry: QueueEntry) -> None:
        """Persist a new queue entry (insert; upserts on id for restart-safety)."""
        self._save_queue_entry(entry)

    def update_queue_entry(self, entry: QueueEntry) -> None:
        """Persist a state/field change to an existing entry."""
        self._save_queue_entry(entry)

    def _save_queue_entry(self, entry: QueueEntry) -> None:
        row = (
            entry.id,
            entry.state.value,
            entry.priority,
            entry.deadline_s,
            entry.enqueued_at,
            entry.updated_at,
            entry.model_dump_json(),
        )
        with self._conn:
            self._conn.execute(
                "INSERT INTO queue ("
                "  id, state, priority, deadline_s, enqueued_at, updated_at, json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "  state=excluded.state,"
                "  priority=excluded.priority,"
                "  deadline_s=excluded.deadline_s,"
                "  updated_at=excluded.updated_at,"
                "  json=excluded.json",
                row,
            )

    def get_queue_entry(self, entry_id: str) -> QueueEntry | None:
        row = self._conn.execute(
            "SELECT json FROM queue WHERE id = ?", (entry_id,)
        ).fetchone()
        return QueueEntry.model_validate_json(row[0]) if row else None

    def list_queue(
        self, states: Iterable[JobState] | None = None, limit: int = 200
    ) -> list[QueueEntry]:
        """Entries filtered by *states* (all if None), oldest-first for a stable view.

        The dispatcher applies the full priority/EDF/aging order itself (it depends on
        wall-clock); this listing is for display and for reconstructing tallies.
        """
        if states is not None:
            values = [s.value for s in states]
            if not values:
                return []
            placeholders = ",".join("?" for _ in values)
            rows = self._conn.execute(
                f"SELECT json FROM queue WHERE state IN ({placeholders}) "
                "ORDER BY enqueued_at ASC, rowid ASC LIMIT ?",
                (*values, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT json FROM queue ORDER BY enqueued_at ASC, rowid ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [QueueEntry.model_validate_json(r[0]) for r in rows]

    def pending_entries(self) -> list[QueueEntry]:
        """All dispatch candidates (queued / deferred / retrying)."""
        return self.list_queue(states=PENDING_STATES, limit=1_000_000)

    def active_entries(self) -> list[QueueEntry]:
        """All in-flight entries (admitted / submitted / running) -- occupy capacity."""
        return self.list_queue(states=ACTIVE_STATES, limit=1_000_000)

    # ------------------------------------------------------------------ #
    # ScheduleStore (docs/06 section 3)
    # ------------------------------------------------------------------ #
    def add_schedule(self, schedule: Schedule) -> None:
        self._save_schedule(schedule)

    def update_schedule(self, schedule: Schedule) -> None:
        self._save_schedule(schedule)

    def _save_schedule(self, schedule: Schedule) -> None:
        row = (
            schedule.id,
            1 if schedule.enabled else 0,
            schedule.next_run,
            schedule.created_at,
            schedule.model_dump_json(),
        )
        with self._conn:
            self._conn.execute(
                "INSERT INTO schedules (id, enabled, next_run, created_at, json) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "  enabled=excluded.enabled,"
                "  next_run=excluded.next_run,"
                "  json=excluded.json",
                row,
            )

    def get_schedule(self, schedule_id: str) -> Schedule | None:
        row = self._conn.execute(
            "SELECT json FROM schedules WHERE id = ?", (schedule_id,)
        ).fetchone()
        return Schedule.model_validate_json(row[0]) if row else None

    def list_schedules(self, *, enabled_only: bool = False) -> list[Schedule]:
        sql = "SELECT json FROM schedules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY next_run ASC, created_at ASC"
        rows = self._conn.execute(sql).fetchall()
        return [Schedule.model_validate_json(r[0]) for r in rows]

    def remove_schedule(self, schedule_id: str) -> bool:
        with self._conn:
            cur = self._conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # NativeCronStore (docs/06 section 3, docs/08 C4)
    # ------------------------------------------------------------------ #
    def record_native_cron(self, cron: NativeCron) -> None:
        """Upsert a deployed native cron by ``key`` (redeploy updates in place)."""
        row = (cron.key, cron.provider, cron.created_at, cron.model_dump_json())
        with self._conn:
            self._conn.execute(
                "INSERT INTO native_crons (key, provider, created_at, json) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "  provider=excluded.provider,"
                "  json=excluded.json",
                row,
            )

    def list_native_crons(self) -> list[NativeCron]:
        rows = self._conn.execute(
            "SELECT json FROM native_crons ORDER BY created_at ASC, key ASC"
        ).fetchall()
        return [NativeCron.model_validate_json(r[0]) for r in rows]

    def remove_native_cron(self, key: str) -> bool:
        with self._conn:
            cur = self._conn.execute("DELETE FROM native_crons WHERE key = ?", (key,))
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """Close the underlying connection (best-effort; store is unusable after)."""
        self._conn.close()
