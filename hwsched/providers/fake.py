"""FakeProvider -- the in-memory testing / dry-run adapter (docs/01 "Testing seam",
docs/04 Provider interface).

Implements the full ``Provider`` Protocol with pure Python: no Modal SDK, no
credentials, no network, no user code execution. It lets the whole plan -> submit ->
status -> telemetry flow run in tests and local dry-run demos. All capability checks
delegate to the shared ``validate_plan`` and all pricing to ``hwsched.cost`` so the
fake can never drift from the real numbers. Deterministic: the only non-reproducible
value is the ``uuid4`` handle id (submitted-job identity); every echoed actual is a
fixed function of the plan.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost as _estimate_cost
from hwsched.providers.base import ProviderJob
from hwsched.providers.checks import validate_plan
from hwsched.spec import (
    Capabilities,
    CostEstimate,
    Handle,
    JobSpec,
    JobStatus,
    ResourcePlan,
    RunRecord,
    Violation,
)
from hwsched.spec.enums import Device, ErrorClass, JobState, Outcome


@dataclass
class _FakeRun:
    """In-memory record of one submitted job. Mutable so ``cancel`` can flip state.

    The failure decision is SNAPSHOTTED here at submit time (not read from the shared
    provider fields at telemetry time) so concurrent submissions -- e.g. a DAG wave --
    each keep their own outcome even though tests mutate the provider between submits."""

    pjob: ProviderJob
    state: JobState = JobState.succeeded
    logs: list[str] = field(default_factory=list)
    fail_with: ErrorClass | None = None
    fail_indices: list[int] = field(default_factory=list)
    fail_message: str | None = None


class FakeProvider:
    """Reference in-memory ``Provider`` implementation (name = ``"fake"``).

    Construct with the Modal-derived capabilities by default, or inject custom
    ``capabilities`` (tests exercise unusual caps) and a ``fail_tasks`` count to
    synthesize a partial-failure outcome.
    """

    name: str = "fake"

    def __init__(
        self,
        config: HwschedConfig | None = None,
        *,
        capabilities: Capabilities | None = None,
        fail_tasks: int = 0,
        fail_indices: set[int] | None = None,
        fail_with: ErrorClass | None = None,
        fail_message: str | None = None,
    ) -> None:
        self._caps: Capabilities = capabilities or modal_capabilities()
        self._safety: float = (config or HwschedConfig.defaults()).budget.safety_multiplier
        # ``fail_indices`` fails specific task positions (drives D5 per-task retry with a
        # non-prefix failure set); ``fail_tasks`` fails the first N. They compose.
        self._fail_indices: set[int] | None = fail_indices
        self._fail_tasks: int = max(0, fail_tasks)
        # ``fail_with`` forces every run to fail with a classified error (drives the
        # dispatcher's retry/escalation ladder in tests); independent of ``fail_tasks``.
        self._fail_with: ErrorClass | None = fail_with
        self._fail_message: str | None = fail_message
        self._jobs: dict[str, _FakeRun] = {}

    # ------------------------------------------------------------------ #
    # discovery + planning support
    # ------------------------------------------------------------------ #
    def capabilities(self) -> Capabilities:
        return self._caps

    def validate(self, plan: ResourcePlan) -> list[Violation]:
        return validate_plan(plan, self.capabilities())

    def estimate_cost(self, plan: ResourcePlan) -> CostEstimate:
        return _estimate_cost(plan, self.capabilities(), safety_multiplier=self._safety)

    # ------------------------------------------------------------------ #
    # execution
    # ------------------------------------------------------------------ #
    def translate(self, plan: ResourcePlan, spec: JobSpec) -> ProviderJob:
        """Abstract plan + spec -> ready-to-submit ``ProviderJob`` (no submission)."""
        task_inputs = list(spec.enumerate_tasks())
        chunk = max(1, plan.chunk_size)
        chunks = [task_inputs[i : i + chunk] for i in range(0, len(task_inputs), chunk)]
        waves = math.ceil(len(chunks) / max(1, plan.n_workers)) if chunks else 1
        fanout_api = "single" if plan.n_tasks <= 1 else "map"

        return ProviderJob(
            provider=self.name,
            spec_name=spec.name,
            plan=plan,
            native_config=self._native_config(plan),
            task_inputs=task_inputs,
            chunks=chunks,
            waves=max(1, waves),
            fanout_api=fanout_api,
        )

    def _failed_indices(self, total: int) -> list[int]:
        """Which task positions fail: an explicit ``fail_indices`` set, else the first N."""
        if total <= 0:
            return []
        if self._fail_indices is not None:
            return sorted(i for i in self._fail_indices if 0 <= i < total)
        return list(range(min(self._fail_tasks, total)))

    def submit(self, pjob: ProviderJob) -> Handle:
        """Record the job in memory and return a handle. Runs NO user code."""
        hid = uuid4().hex
        # Snapshot the failure decision now (per-job), so a later provider mutation for a
        # sibling job in the same DAG wave cannot change this job's outcome.
        failed_idx = self._failed_indices(pjob.plan.n_tasks)
        # State and outcome must agree: a run whose every task fails is failed, not succeeded.
        all_failed = self._fail_with is not None or len(failed_idx) >= max(1, pjob.plan.n_tasks)
        run = _FakeRun(
            pjob=pjob,
            state=JobState.failed if all_failed else JobState.succeeded,
            fail_with=self._fail_with,
            fail_indices=failed_idx,
            fail_message=self._fail_message,
        )
        run.logs = self._synth_logs(hid, pjob)
        self._jobs[hid] = run
        return Handle(
            id=hid,
            provider=self.name,
            native_ref="fake://" + hid,
            n_workers=pjob.plan.n_workers,
            gpu_count=pjob.plan.gpu_count,
        )

    def status(self, handle: Handle) -> JobStatus:
        run = self._get(handle)
        plan = run.pjob.plan
        total = max(0, plan.n_tasks)
        if run.fail_with is not None:
            failed_idx = list(range(max(1, total)))  # forced full failure
        else:
            failed_idx = [i for i in run.fail_indices if i < total]
        failed = len(failed_idx)
        completed = max(0, total - failed)
        return JobStatus(
            state=run.state,
            running_workers=0,
            completed_tasks=completed,
            failed_tasks=failed,
            failed_task_indices=failed_idx,
            total_tasks=total,
            running_cost_usd=plan.est_cost_usd,
        )

    def logs(self, handle: Handle) -> Iterable[str]:
        return list(self._get(handle).logs)

    def cancel(self, handle: Handle) -> None:
        self._get(handle).state = JobState.canceled

    def cleanup(self, handle: Handle) -> None:
        """No-op: the in-memory fake has no deployed app to stop (docs/04 testing seam)."""
        return None

    def results(self, handle: Handle) -> list[Any]:
        """Echo the task inputs as stand-in per-task results (testing seam).

        The fake runs NO user code, so it has no real return values; it echoes the job's
        ``task_inputs`` in order (a fixed function of the spec, like every other fake
        actual) so the ``collect_results`` plumbing -- provider.results -> runner ->
        ``RunResult.results`` -- can be exercised end-to-end with no Modal. A failed task
        position (``fail_indices``/``fail_tasks``) echoes ``None`` there, mirroring the
        real adapter's pad-on-failure behaviour so index alignment is testable too."""
        run = self._get(handle)
        inputs = list(run.pjob.task_inputs)
        failed = set(self._failed_indices(len(inputs)))
        if run.fail_with is not None:
            failed = set(range(len(inputs)))
        return [None if i in failed else v for i, v in enumerate(inputs)]

    def collect_telemetry(self, handle: Handle) -> RunRecord:
        """Synthesize realistic actuals that echo the plan (docs/04 rule 4)."""
        run = self._get(handle)
        pjob = run.pjob
        plan = pjob.plan
        is_gpu = plan.device is Device.gpu

        duration_s = plan.est_duration_s if plan.est_duration_s is not None else 60.0
        actual_cost = (
            plan.est_cost_usd
            if plan.est_cost_usd is not None
            else self.estimate_cost(plan).expected
        )
        failed_idx = [i for i in run.fail_indices if i < plan.n_tasks]
        n_failed = len(failed_idx)
        completed = max(0, plan.n_tasks - n_failed)
        if n_failed == 0:
            outcome = Outcome.succeeded
        elif completed == 0:
            outcome = Outcome.failed  # every task failed -> failed, not partial
        else:
            outcome = Outcome.partial

        error_class = ErrorClass.none
        error_message = None
        if run.fail_with is not None:  # forced, classified failure (retry-ladder tests)
            outcome = Outcome.failed
            n_failed = max(1, plan.n_tasks)
            completed = 0
            failed_idx = list(range(n_failed))
            error_class = run.fail_with
            error_message = run.fail_message or f"fake {run.fail_with.value} failure"

        return RunRecord(
            id=f"run-{handle.id}",
            name=pjob.spec_name,
            signature="",
            provider=self.name,
            handle_id=handle.id,
            plan=plan,
            peak_mem_mib=round(0.7 * plan.memory_mib),
            cpu_util=0.6,
            gpu_util=0.5 if is_gpu else None,
            duration_s=duration_s,
            task_time_s=plan.est_task_time_s,  # measured per-task runtime (echoed)
            actual_cost_usd=actual_cost,
            n_tasks=plan.n_tasks,
            n_failed_tasks=n_failed,
            failed_task_indices=failed_idx,
            outcome=outcome,
            error_class=error_class,
            error_message=error_message,
        )

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _get(self, handle: Handle) -> _FakeRun:
        run = self._jobs.get(handle.id)
        if run is None:
            raise KeyError(f"unknown fake handle: {handle.id!r}")
        return run

    @staticmethod
    def _native_config(plan: ResourcePlan) -> dict[str, Any]:
        """Plain-dict echo of the plan's per-container resources (no SDK objects)."""
        gpu: str | None = None
        if plan.device is Device.gpu and plan.gpu_type_primary:
            gpu = plan.gpu_type_primary
            if plan.gpu_count > 1:
                gpu = f"{gpu}:{plan.gpu_count}"
        return {
            "device": plan.device.value,
            "gpu": gpu,
            "cpu": plan.cpu_cores,
            "memory_mib": plan.memory_mib,
            "timeout_s": plan.timeout_s,
            "retries": plan.retries,
        }

    @staticmethod
    def _synth_logs(hid: str, pjob: ProviderJob) -> list[str]:
        plan = pjob.plan
        return [
            f"[fake] submitted {pjob.spec_name} as fake://{hid}",
            f"[fake] fanout={pjob.fanout_api} chunks={len(pjob.chunks)} waves={pjob.waves}",
            f"[fake] resources device={plan.device.value} workers={plan.n_workers}",
            f"[fake] completed {plan.n_tasks} task(s)",
        ]
