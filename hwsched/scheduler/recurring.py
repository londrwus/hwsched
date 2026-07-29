"""hwsched-managed recurring scheduler (docs/06 section 3; docs/08 E1).

A JobSpec with a ``schedule`` (cron/period) becomes a recurring ``Schedule``. On each
``tick`` the scheduler materializes a run per due fire and *enqueues* it on the priority
queue, so the dispatcher applies the budget guard and concurrency caps per tick (a cron
job auto-defers when the month is nearly spent). ``last_run``/``next_run`` persist, so a
restart resumes without double-firing; a per-fire idempotency key makes re-ticking the
same moment safe (the dispatcher skips the duplicate).

This is the *hwsched-managed* backend (no native-cron slot, unlike Modal's 5-schedule
Starter cap). Native Modal cron is available separately via the normal submit path
(a JobSpec with ``schedule`` deploys ``modal.Cron``/``modal.Period``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo

from hwsched.budget import standing_alerts
from hwsched.config import HwschedConfig
from hwsched.providers.base import Provider
from hwsched.scheduler.cron import fires_between, next_fire
from hwsched.spec import CatchupPolicy, JobSpec, PipelineSpec, QueueEntry, Schedule
from hwsched.store.base import RunStore


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_iso(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class RecurringReport:
    """What a ``tick`` did. Ids are schedule ids / queue entry ids."""

    fired: list[str] = field(default_factory=list)
    enqueued: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)  # pipeline fires executed inline (B5)
    warnings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)  # standing budget alerts (B1)


class RecurringScheduler:
    def __init__(
        self, config: HwschedConfig, store: RunStore, provider: Provider | None = None
    ) -> None:
        self.config = config
        self.store = store
        # Needed only to RUN pipeline schedules inline on a tick (B5); single-job
        # schedules are enqueued and run later by the dispatcher, so ``provider`` is optional.
        self.provider = provider

    # ------------------------------------------------------------------ #
    def add(
        self,
        spec: JobSpec | PipelineSpec,
        *,
        catchup: CatchupPolicy | None = None,
        timezone: str | None = None,
        now: datetime | None = None,
    ) -> Schedule:
        """Register a recurring single job or pipeline. Requires ``spec.schedule``."""
        if not spec.schedule:
            raise ValueError(
                "spec has no `schedule`; set a cron ('0 8 * * *') or period ('6h') to "
                "make it recurring"
            )
        tz_name = timezone or "UTC"
        now = now or _now()
        first_next = next_fire(spec.schedule, now.astimezone(self._tz(tz_name)))
        schedule = Schedule(
            spec=spec,
            expr=spec.schedule,
            timezone=tz_name,
            catchup=catchup or CatchupPolicy.skip,
            next_run=first_next.astimezone(UTC).isoformat(),
        )
        self.store.add_schedule(schedule)
        return schedule

    def list(self) -> list[Schedule]:
        return self.store.list_schedules()

    def remove(self, schedule_id: str) -> bool:
        return self.store.remove_schedule(schedule_id)

    def due(self, now: datetime | None = None) -> list[Schedule]:
        now = now or _now()
        return [
            s
            for s in self.store.list_schedules(enabled_only=True)
            if now >= _parse_iso(s.next_run)
        ]

    # ------------------------------------------------------------------ #
    def tick(self, now: datetime | None = None) -> RecurringReport:
        """Enqueue a run for every due fire (per catch-up policy) and advance schedules.

        Enqueue-only: the dispatcher runs the queued jobs under the budget guard + caps,
        so a schedule is naturally budget-deferred when the month is nearly spent.
        """
        now = now or _now()
        report = RecurringReport()
        for schedule in self.store.list_schedules(enabled_only=True):
            if now < _parse_iso(schedule.next_run):
                continue
            fires = self._fires_to_run(schedule, now)
            for fire in fires:
                if schedule.is_pipeline:
                    self._run_pipeline_fire(schedule, fire, report)
                else:
                    entry = self._materialize(schedule, fire)
                    self.store.enqueue(entry)
                    report.enqueued.append(entry.id)
            self._advance(schedule, now, len(fires))
            report.fired.append(schedule.id)
        # Surface any standing budget alert so a nightly tick warns before the dispatcher
        # budget-defers the enqueued runs (docs/08 B1). Enqueue itself does not spend.
        report.alerts = [
            a.message
            for a in standing_alerts(
                self.store.ledger_state(),
                self.config.budget.alert_thresholds,
                conservative_fraction=self.config.budget.conservative_fraction,
            )
        ]
        return report

    # ------------------------------------------------------------------ #
    def _fires_to_run(self, schedule: Schedule, now: datetime) -> list[datetime]:
        tz = self._tz(schedule.timezone)
        now_local = now.astimezone(tz)
        if schedule.last_run:
            fires = fires_between(schedule.expr, _parse_iso(schedule.last_run).astimezone(tz), now_local)
        else:
            first = _parse_iso(schedule.next_run).astimezone(tz)
            fires = [first, *fires_between(schedule.expr, first, now_local)]
        if not fires:
            return []
        if schedule.catchup is CatchupPolicy.backfill:
            return fires
        return fires[-1:]  # skip / run_once collapse missed ticks into one run

    def _materialize(self, schedule: Schedule, fire: datetime) -> QueueEntry:
        """One concrete run for *fire*. A per-fire idempotency key keeps distinct ticks
        distinct while making a re-tick of the same moment a no-op (dispatcher skips it).

        The materialized run is a plain one-shot execution -- clear ``schedule`` so it does
        not deploy (and consume a slot of) a provider-native cron: recurrence is already
        handled here by the hwsched-managed scheduler (docs/06 section 3, docs/08 C4)."""
        spec = schedule.spec.model_copy(deep=True)
        spec.schedule = None
        spec.idempotency_key = f"{schedule.id}:{fire.astimezone(UTC).isoformat()}"
        return QueueEntry.of(spec)

    # ------------------------------------------------------------------ #
    # pipeline schedules (B5): run the whole DAG inline on each due fire, through the
    # whole-DAG budget guard. A per-fire, per-node idempotency key makes a re-tick of the
    # same moment a no-op (each node idempotent-skips) while distinct fires re-run.
    # ------------------------------------------------------------------ #
    def _run_pipeline_fire(
        self, schedule: Schedule, fire: datetime, report: RecurringReport
    ) -> None:
        if self.provider is None:
            report.warnings.append(
                f"schedule {schedule.id}: pipeline fire skipped (no provider set to run it)"
            )
            return
        from hwsched.scheduler.dag import DagRunner  # local import avoids an import cycle

        pipeline = self._materialize_pipeline(schedule, fire)
        result = DagRunner(self.config, self.provider, self.store).run_dag(pipeline)
        report.ran.append(schedule.id)
        if result.status in ("refused", "failed"):
            report.warnings.append(
                f"pipeline {pipeline.name}: {result.status} ({result.message})"
            )

    def _materialize_pipeline(self, schedule: Schedule, fire: datetime) -> PipelineSpec:
        assert isinstance(schedule.spec, PipelineSpec)
        pipeline = schedule.spec.model_copy(deep=True)
        fire_key = fire.astimezone(UTC).isoformat()
        for job in pipeline.jobs:
            job.schedule = None  # nodes are one-shot, never native crons (docs/08 C4)
            job.idempotency_key = f"{schedule.id}:{fire_key}:{job.name}"
        return pipeline

    def _advance(self, schedule: Schedule, now: datetime, ran: int) -> None:
        tz = self._tz(schedule.timezone)
        new_next = next_fire(schedule.expr, now.astimezone(tz)).astimezone(UTC)
        schedule.last_run = now.isoformat()
        schedule.next_run = new_next.isoformat()
        schedule.runs_count += ran
        self.store.update_schedule(schedule)

    @staticmethod
    def _tz(name: str) -> tzinfo:
        if name.upper() == "UTC":
            return UTC
        try:
            from zoneinfo import ZoneInfo  # noqa: PLC0415 - optional, lazy

            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - missing tzdata etc.: fall back to UTC
            return UTC
