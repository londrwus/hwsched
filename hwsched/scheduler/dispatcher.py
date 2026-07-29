"""Priority queue dispatcher (docs/06 section 2).

A persisted queue for when more work is submitted than the free tier can run at once,
or when the user wants to cap spend rate. The dispatcher admits jobs only while all
three invariants hold at once:

  * ``running_gpu + plan.concurrent_gpus <= max_gpu_concurrency - reserved_gpu``
  * ``running_containers + plan.concurrent_containers <= max_container_concurrency - reserved_containers``
  * ``est.high <= budget remaining`` (the budget guard still runs per job)

Ordering is priority-descending, then earliest-deadline-first, with an aging bump so a
long-waiting low-priority job is not starved. Admission is *backpressure*: rather than
trip ``ResourceExhausted`` or overspend, a job that cannot be admitted is held and the
head of the queue blocks (no lower-priority job jumps the shared pool -- priority
inversion). Jobs are submitted non-blocking so many run concurrently under the caps;
``reap`` reconnects to finished ones and reconciles the ledger.

Provider-agnostic: reads only ``Capabilities`` + the store; never imports an SDK.
"""

from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hwsched.budget import alerts_for_transition, is_conservative
from hwsched.config import HwschedConfig
from hwsched.failure import classify_failure, decide_retry
from hwsched.providers.base import Provider
from hwsched.scheduler.partial_retry import build_partial_retry_spec
from hwsched.scheduler.runner import OnDemandRunner
from hwsched.spec import (
    Capabilities,
    JobSpec,
    QueueEntry,
    ResourcePlan,
    RunRecord,
    RunResult,
)
from hwsched.spec.enums import ErrorClass, JobState, Outcome
from hwsched.store.base import RunStore


def _now_epoch() -> float:
    return datetime.now(UTC).timestamp()


def _parse_epoch(iso: str) -> float:
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return _now_epoch()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


@dataclass
class _Capacity:
    gpu: int
    containers: int
    budget: float


@dataclass
class DispatchReport:
    """What a dispatch pass (or ``run_until_idle``) did. Ids are queue entry ids."""

    admitted: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    retried: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    reaped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)  # budget-threshold crossings (B1)
    passes: int = 0

    @property
    def progressed(self) -> bool:
        """True if this pass changed anything (drives ``run_until_idle`` termination).

        A retry counts as progress: the job goes back to pending and is re-admitted next
        pass -- bounded by the retry budget, so this always terminates."""
        return bool(self.admitted or self.reaped or self.failed or self.retried)

    def _merge(self, other: DispatchReport) -> None:
        self.admitted += other.admitted
        self.completed += other.completed
        self.failed += other.failed
        self.retried += other.retried
        self.reaped += other.reaped
        self.warnings += other.warnings
        self.alerts += other.alerts
        # ``deferred`` is a point-in-time snapshot, not cumulative: keep the last pass's.
        self.deferred = other.deferred
        self.passes += other.passes


class Dispatcher:
    def __init__(
        self, config: HwschedConfig, provider: Provider, store: RunStore
    ) -> None:
        self.config = config
        self.provider = provider
        self.store = store
        self.runner = OnDemandRunner(config, provider, store=store)
        self.caps: Capabilities = self.runner.caps
        # ``scheduler.reserved_*`` wins; fall back to the older ``modal.reserved_*``.
        self.reserved_gpu = config.scheduler.reserved_gpu or config.modal.reserved_gpu
        self.reserved_containers = (
            config.scheduler.reserved_containers or config.modal.reserved_containers
        )
        self.aging_period_s = config.scheduler.aging_period_s

    # ------------------------------------------------------------------ #
    # enqueue / cancel
    # ------------------------------------------------------------------ #
    def enqueue(self, spec: JobSpec) -> QueueEntry:
        """Persist a spec as a queued entry awaiting dispatch."""
        entry = QueueEntry.of(spec)
        self.store.enqueue(entry)
        return entry

    def cancel(self, entry_id: str) -> bool:
        """Cancel a queued or in-flight entry. Releases any budget commitment."""
        entry = self.store.get_queue_entry(entry_id)
        if entry is None or entry.is_terminal:
            return False
        if entry.is_active and entry.handle is not None:
            with contextlib.suppress(Exception):  # best-effort; still release + mark canceled
                self.provider.cancel(entry.handle)
            if entry.run_id is not None:
                self.store.commit(entry.run_id, 0.0)  # release the reservation
        self._mark(entry, JobState.canceled, message="canceled by user")
        return True

    # ------------------------------------------------------------------ #
    # dispatch loop
    # ------------------------------------------------------------------ #
    def tick(self) -> DispatchReport:
        """One pass: reap finished jobs, then admit as many pending jobs as fit."""
        report = DispatchReport(passes=1)
        # Budget fraction BEFORE this pass (reap may add spend) -> one-time alerts (B1).
        before_frac = self.store.ledger_state().used_fraction
        report.reaped = self.reap(report)

        conservative = is_conservative(
            self.store.ledger_state(),
            conservative_fraction=self.config.budget.conservative_fraction,
        )
        cap = self._capacity()
        for entry in self._ordered_pending():
            # Conservative mode (>=95% budget): defer non-urgent (priority <= 0) jobs to the
            # next budget reset rather than admit them (docs/08 B1). Urgent jobs still run.
            if conservative and entry.priority <= 0:
                self._mark(entry, JobState.deferred,
                           message="deferred: conservative mode (>=95% budget), low priority "
                                   "-> next reset")
                report.deferred.append(entry.id)
                continue

            plan_report = self.runner.plan(entry.spec)
            plan, est = plan_report.plan, plan_report.cost

            # Permanent refusal (over budget even alone) / validation error: never let it
            # block the queue head -- skip it and keep dispatching others.
            if plan_report.refused:
                self._mark(entry, JobState.deferred, message=plan_report.outcome.message)
                report.deferred.append(entry.id)
                continue
            if plan_report.has_errors:
                errs = "; ".join(v.message for v in plan_report.violations if v.is_error)
                self._mark(entry, JobState.failed, last_error=errs,
                           message=f"provider validation failed: {errs}")
                report.failed.append(entry.id)
                continue

            gpus, containers, high = plan.concurrent_gpus, plan.concurrent_containers, est.high
            fits_caps = gpus <= cap.gpu and containers <= cap.containers
            fits_budget = high <= cap.budget
            if not (fits_caps and fits_budget):
                # Head-of-line backpressure: hold this (next-to-run) job and everything
                # lower rather than overshoot a cap or let a lower job take the pool.
                self._mark(entry, JobState.queued,
                           message=self._wait_reason(fits_caps, fits_budget, gpus, containers, high, cap))
                report.deferred.append(entry.id)
                self._deadline_warn(entry, plan, report)
                break

            # Admit: submit non-blocking (max_wait_s=0) so it detaches and more can run.
            entry.attempts += 1
            result = self.runner.run(entry.spec, max_wait_s=0.0, poll_interval_s=0.0)
            self._apply_result(entry, result, plan, est.high, report)
            self._deadline_warn(entry, plan, report)
            cap = self._capacity()  # refresh: an instant-complete job just freed capacity

        report.alerts = [
            a.message
            for a in alerts_for_transition(
                before_frac,
                self.store.ledger_state(),
                self.config.budget.alert_thresholds,
                conservative_fraction=self.config.budget.conservative_fraction,
            )
        ]
        return report

    def run_until_idle(self, max_passes: int | None = None) -> DispatchReport:
        """Tick until a pass makes no progress (or ``max_passes``). For synchronous
        providers this drains the queue; for async ones it fills the caps then returns
        so the caller can loop as jobs finish."""
        limit = max_passes if max_passes is not None else self.config.scheduler.max_passes
        total = DispatchReport()
        for _ in range(max(1, limit)):
            rep = self.tick()
            total._merge(rep)
            if not rep.progressed:
                break
        return total

    def reap(self, report: DispatchReport | None = None) -> list[str]:
        """Poll in-flight entries; finalize + reconcile any that reached a terminal state.

        A ``partial`` outcome (some fan-out tasks failed) spawns a follow-up run over only
        the failed tasks (docs/08 D5) rather than rerunning the whole sweep."""
        reaped: list[str] = []
        for entry in self.store.active_entries():
            if entry.handle is None or entry.run_id is None or entry.plan is None:
                continue
            record = self.runner.reap(entry.run_id, entry.handle, entry.spec, entry.plan)
            if record is None:
                continue  # still running
            if record.outcome is Outcome.failed:
                self._on_failure(entry, record.error_message, record.error_class, entry.plan)
            else:
                retry_id = self._maybe_partial_retry(entry, record)
                message = f"reaped: {record.outcome.value}"
                if retry_id is not None:
                    message += (
                        f"; per-task retry of {record.n_failed_tasks} failed task(s) "
                        f"enqueued ({retry_id})"
                    )
                    if report is not None:
                        report.retried.append(retry_id)
                self._mark(entry, _state_for_outcome(record.outcome), run_id=record.id,
                           message=message)
            reaped.append(entry.id)
        return reaped

    def _maybe_partial_retry(self, entry: QueueEntry, record: RunRecord) -> str | None:
        """Enqueue a follow-up run over only the failed tasks of a partial sweep (D5).

        Returns the new entry id, or None when the outcome is not partial, the per-task
        retry budget is spent, or there is nothing enumerable to retry. Bounded by
        ``partial_generation`` vs ``scheduler.max_partial_retries`` so a deterministically
        failing subset does not loop (invariant #3)."""
        if record.outcome is not Outcome.partial:
            return None
        if entry.partial_generation >= self.config.scheduler.max_partial_retries:
            return None
        indices = record.failed_task_indices or list(range(record.n_failed_tasks))
        retry_spec = build_partial_retry_spec(
            entry.spec, indices, generation=entry.partial_generation + 1
        )
        if retry_spec is None:
            return None
        new_entry = QueueEntry.of(retry_spec)
        new_entry.partial_generation = entry.partial_generation + 1
        self.store.enqueue(new_entry)
        return new_entry.id

    # ------------------------------------------------------------------ #
    # capacity + ordering
    # ------------------------------------------------------------------ #
    def _capacity(self) -> _Capacity:
        used_gpu = used_containers = 0
        for entry in self.store.active_entries():
            if entry.plan is not None:
                used_gpu += entry.plan.concurrent_gpus
                used_containers += entry.plan.concurrent_containers
        gpu = self.caps.max_gpu_concurrency - self.reserved_gpu - used_gpu
        containers = self.caps.max_container_concurrency - self.reserved_containers - used_containers
        return _Capacity(
            gpu=max(0, gpu),
            containers=max(0, containers),
            budget=self.store.ledger_state().remaining,
        )

    def _ordered_pending(self) -> list[QueueEntry]:
        now = _now_epoch()
        return sorted(self.store.pending_entries(), key=lambda e: self._order_key(e, now))

    def _order_key(self, entry: QueueEntry, now: float) -> tuple[int, float, float]:
        effective_priority = entry.priority + self._aging_bump(entry, now)
        return (-effective_priority, self._abs_deadline(entry), _parse_epoch(entry.enqueued_at))

    def _aging_bump(self, entry: QueueEntry, now: float) -> int:
        if self.aging_period_s <= 0:
            return 0
        waited = max(0.0, now - _parse_epoch(entry.enqueued_at))
        return int(waited // self.aging_period_s)

    def _abs_deadline(self, entry: QueueEntry) -> float:
        if entry.deadline_s is None:
            return math.inf
        return _parse_epoch(entry.enqueued_at) + entry.deadline_s

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _apply_result(
        self, entry: QueueEntry, result: RunResult, plan: ResourcePlan,
        est_high: float, report: DispatchReport,
    ) -> None:
        report.admitted.append(entry.id)  # we submitted it this tick regardless of outcome

        # A run that failed synchronously (instant provider) or errored on submit: classify
        # and decide retry vs terminal fail. Async jobs settle later, in ``reap``.
        if result.status is JobState.failed:
            hint = result.run_record.error_class if result.run_record else ErrorClass.none
            message = (
                result.run_record.error_message
                if result.run_record and result.run_record.error_message
                else result.message
            )
            if self._on_failure(entry, message, hint, plan):
                report.retried.append(entry.id)
            else:
                report.failed.append(entry.id)
            return

        entry.touch(
            state=result.status,
            plan=plan,
            handle=result.handle,
            handle_id=result.handle.id if result.handle else None,
            run_id=result.run_id,
            est_cost_high=est_high,
            message=result.message,
        )
        self.store.update_queue_entry(entry)
        if entry.state is JobState.succeeded:
            report.completed.append(entry.id)
            # An instant (synchronous) provider settles the run here rather than in reap;
            # spawn the per-task retry for a partial sweep from the same code path (D5).
            if result.run_record is not None and result.run_record.outcome is Outcome.partial:
                retry_id = self._maybe_partial_retry(entry, result.run_record)
                if retry_id is not None:
                    report.retried.append(retry_id)

    def _on_failure(
        self, entry: QueueEntry, message: str | None, hint: ErrorClass,
        plan: ResourcePlan | None,
    ) -> bool:
        """Classify a failed run and either re-enqueue it (returns True) or fail it
        terminally (returns False), per docs/08 D2/A1 + invariant #3."""
        error_class = classify_failure(message, hint=hint)
        base_mib = entry.oom_base_mib or (plan.memory_mib if plan else None)
        decision = decide_retry(
            error_class=error_class,
            attempts=entry.attempts,
            max_retries=entry.spec.retries,
            oom_retries=entry.oom_retries,
            base_mib=base_mib,
            memory_ladder=self.config.scheduler.oom_memory_ladder,
        )
        last_error = f"{error_class.value}: {message}" if message else error_class.value

        if not decision.retry:
            self._mark(entry, JobState.failed, last_error=last_error, message=decision.reason)
            return False

        # Re-enqueue as retrying; clear the in-flight linkage so it re-plans fresh.
        fields: dict[str, object] = {
            "state": JobState.retrying,
            "last_error": last_error,
            "message": decision.reason,
            "plan": None,
            "handle": None,
            "handle_id": None,
            "run_id": None,
        }
        if decision.escalate_memory_mib is not None:
            # Pin the escalated memory (a hard pin the planner honors) for the retry.
            new_spec = entry.spec.model_copy(deep=True)
            new_spec.resources.memory_gb = decision.escalate_memory_mib / 1024.0
            fields["spec"] = new_spec
            fields["oom_retries"] = entry.oom_retries + 1
            fields["oom_base_mib"] = decision.oom_base_mib
        entry.touch(**fields)
        self.store.update_queue_entry(entry)
        return True

    def _mark(self, entry: QueueEntry, state: JobState, **fields: object) -> None:
        entry.touch(state=state, **fields)
        self.store.update_queue_entry(entry)

    def _deadline_warn(self, entry: QueueEntry, plan: ResourcePlan, report: DispatchReport) -> None:
        deadline = self._abs_deadline(entry)
        if deadline == math.inf:
            return
        now = _now_epoch()
        eta = now + (plan.est_duration_s or 0.0)
        if now > deadline:
            report.warnings.append(f"{entry.spec.name}: deadline already passed")
        elif eta > deadline:
            report.warnings.append(
                f"{entry.spec.name}: at risk of missing deadline "
                f"(eta ~{int(eta - now)}s > {int(deadline - now)}s slack)"
            )

    @staticmethod
    def _wait_reason(
        fits_caps: bool, fits_budget: bool, gpus: int, containers: int,
        high: float, cap: _Capacity,
    ) -> str:
        parts: list[str] = []
        if not fits_caps:
            if gpus > cap.gpu:
                parts.append(f"needs {gpus} GPU ({cap.gpu} free)")
            if containers > cap.containers:
                parts.append(f"needs {containers} containers ({cap.containers} free)")
        if not fits_budget:
            parts.append(f"needs ${high:.2f} (${cap.budget:.2f} left)")
        return "waiting: " + "; ".join(parts)


def _state_for_outcome(outcome: Outcome) -> JobState:
    if outcome is Outcome.failed:
        return JobState.failed
    if outcome is Outcome.canceled:
        return JobState.canceled
    return JobState.succeeded  # succeeded or partial (ran; some tasks may have failed)
