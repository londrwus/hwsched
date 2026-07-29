"""On-demand runner -- the Phase 1 vertical slice (docs/06 section 1).

profile -> plan -> cost -> budget guard  (dry-run stops here) -> translate -> commit
-> submit -> poll -> collect_telemetry -> reconcile ledger -> RunResult.

``plan`` and ``run`` share this one code path; ``run`` = ``plan`` + submit. Every path
can produce a ResourcePlan + cost estimate without launching (docs/08 invariant 6).
Provider concurrency caps and the budget guard are honored on every path.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hwsched.budget import BudgetGuard, GuardOutcome, alerts_for_transition, is_conservative
from hwsched.config import HwschedConfig
from hwsched.cost import estimate_cost
from hwsched.planner import plan_resources
from hwsched.planner.llm import DeepSeekClient, LLMClient, RefineResult, refine_plan
from hwsched.profiler import build_signals
from hwsched.providers.base import Provider
from hwsched.scheduler.native_cron import evaluate_native_cron
from hwsched.spec import (
    Capabilities,
    CostEstimate,
    JobSpec,
    NativeCron,
    ResourcePlan,
    RunRecord,
    RunResult,
    Signals,
    Violation,
)
from hwsched.spec.enums import BudgetDecision, JobState, Objective
from hwsched.store.base import LedgerState, RunStore, current_billing_window


@dataclass
class PlanReport:
    """Everything a dry-run produces: the plan, its cost, the guard's decision."""

    spec: JobSpec
    signals: Signals
    plan: ResourcePlan
    cost: CostEstimate
    outcome: GuardOutcome
    violations: list[Violation]
    llm_used: bool = False
    llm_prompt: str | None = None
    llm_response: str | None = None

    @property
    def refused(self) -> bool:
        return self.outcome.decision is BudgetDecision.refuse

    @property
    def has_errors(self) -> bool:
        return any(v.is_error for v in self.violations)

    def to_dict(self) -> dict[str, Any]:
        """Stable JSON output contract (docs/10 "Output contract")."""
        return {
            "spec": self.spec.model_dump(mode="json"),
            "plan": self.plan.model_dump(mode="json"),
            "cost": {
                "low": self.cost.low,
                "expected": self.cost.expected,
                "high": self.cost.high,
                "breakdown": self.cost.breakdown.model_dump(mode="json"),
                "duration_s": self.cost.duration_s,
                "assumptions": self.cost.assumptions,
            },
            "budget": {
                "decision": self.outcome.decision.value,
                "remaining": self.outcome.remaining,
                "cap": self.outcome.cap,
                "conservative_mode": self.outcome.conservative_mode,
                "message": self.outcome.message,
            },
            "violations": [v.model_dump(mode="json") for v in self.violations],
            "rationale": self.plan.rationale,
            "confidence": self.plan.confidence,
        }


class OnDemandRunner:
    def __init__(
        self,
        config: HwschedConfig,
        provider: Provider,
        store: RunStore | None = None,
        *,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.caps: Capabilities = provider.capabilities()
        self.store = store
        self.guard = BudgetGuard(config, self.caps)
        self._llm_client_obj = llm_client  # injected for tests; else built lazily from config

    # ------------------------------------------------------------------ #
    def _ledger(self) -> LedgerState:
        if self.store is not None:
            return self.store.ledger_state()
        return LedgerState(
            window=current_billing_window(),
            monthly_budget_usd=self.config.budget.monthly_usd,
            reserve_usd=self.config.budget.reserve_usd,
        )

    def _effective_job_cap(self, spec: JobSpec, max_spend: float | None) -> float | None:
        caps_list = [c for c in (spec.budget.max_usd, max_spend) if c is not None]
        return min(caps_list) if caps_list else None

    def _reestimate(self, history: Signals) -> Any:
        safety = self.config.budget.safety_multiplier
        hist = history.history
        return lambda p: estimate_cost(p, self.caps, safety_multiplier=safety, history=hist)

    # ------------------------------------------------------------------ #
    def plan(
        self,
        spec: JobSpec,
        *,
        objective: Objective | None = None,
        max_spend: float | None = None,
        project_root: str | Path | None = None,
        allow_scope_cut: bool = False,
        force_llm: bool = False,
    ) -> PlanReport:
        """Profile, plan, cost and budget-guard a spec WITHOUT launching."""
        history_store = self.store if self.config.planner.use_history else None
        signals = build_signals(
            spec, self.config, history=history_store, project_root=project_root
        )
        # Snapshot the ledger ONCE: the same view gates conservative mode, the LLM stage
        # and the budget guard, so they cannot disagree within a single plan.
        ledger = self._ledger()
        conservative = is_conservative(
            ledger, conservative_fraction=self.config.budget.conservative_fraction
        )
        obj = objective or spec.objective or self.config.general.objective
        if conservative and obj is not Objective.min_cost:
            obj = Objective.min_cost  # near the ceiling, cost dominates (docs/08 B1)

        plan = plan_resources(
            signals,
            self.caps,
            self.config,
            objective=obj,
            budget_max_usd=spec.budget.max_usd,
            chunk_size=spec.chunk_size,
            max_parallel=spec.max_parallel,
        )
        if conservative:
            plan.add_reason(
                "Conservative mode (>=95% of monthly budget used): forced min_cost "
                "objective and suppressed GPU/LLM upgrades."
            )

        # Stage 3: optional LLM refinement (clamped; never bypasses the budget guard below).
        # Suppressed in conservative mode -- no upgrade proposals near the ceiling (B1).
        llm = self._maybe_llm_refine(
            signals, plan, spec, max_spend, force_llm, conservative=conservative
        )
        plan = llm.plan

        estimate = estimate_cost(
            plan,
            self.caps,
            safety_multiplier=self.config.budget.safety_multiplier,
            history=signals.history,
        )
        plan.est_cost_usd = estimate.expected
        plan.est_duration_s = estimate.duration_s

        job_cap = self._effective_job_cap(spec, max_spend)
        outcome = self.guard.evaluate(
            plan,
            estimate,
            ledger,
            reestimate=self._reestimate(signals),
            job_budget_max_usd=job_cap,
            allow_scope_cut=allow_scope_cut,
        )
        final_plan = outcome.plan
        final_plan.est_cost_usd = outcome.estimate.expected
        final_plan.est_duration_s = outcome.estimate.duration_s

        violations = self.provider.validate(final_plan)
        return PlanReport(
            spec, signals, final_plan, outcome.estimate, outcome, violations,
            llm_used=llm.used, llm_prompt=llm.prompt or None, llm_response=llm.response,
        )

    # ------------------------------------------------------------------ #
    def _maybe_llm_refine(
        self, signals: Signals, plan: ResourcePlan, spec: JobSpec,
        max_spend: float | None, force_llm: bool, *, conservative: bool = False,
    ) -> RefineResult:
        """Stage 3 gate: run the guardrailed LLM refinement only when enabled and either
        forced or the rule plan's confidence is low. Always returns a RefineResult."""
        pc = self.config.planner
        if conservative:
            # Conservative mode wins over an explicit --llm: no upgrade proposals near the
            # ceiling (docs/08 B1). Keep the deterministic rule plan.
            plan.add_reason("LLM stage skipped (conservative mode >=95% budget).")
            return RefineResult(plan, used=False, prompt="", response=None, note="conservative")
        if not (pc.use_llm or force_llm):
            return RefineResult(plan, used=False, prompt="", response=None, note="")
        if not force_llm and plan.confidence >= pc.llm_confidence_threshold:
            return RefineResult(plan, used=False, prompt="", response=None,
                                note="confidence above LLM threshold")
        client = self._llm_client()
        if client is None:
            plan.add_reason("LLM requested but unavailable (no DEEPSEEK_API_KEY); kept rule plan.")
            return RefineResult(plan, used=False, prompt="", response=None, note="no client")
        safety = self.config.budget.safety_multiplier
        history = signals.history

        def estimate_fn(candidate: ResourcePlan) -> Any:
            return estimate_cost(candidate, self.caps, safety_multiplier=safety, history=history)

        return refine_plan(
            signals, plan, self.caps, self.config,
            budget_remaining=self._ledger().remaining,
            job_budget=self._effective_job_cap(spec, max_spend),
            client=client, estimate_fn=estimate_fn,
        )

    def _llm_client(self) -> LLMClient | None:
        if self._llm_client_obj is not None:
            return self._llm_client_obj
        pc = self.config.planner
        client = DeepSeekClient(
            model=pc.llm_model, base_url=pc.llm_base_url,
            timeout_s=pc.llm_timeout_s, max_tokens=pc.llm_max_tokens,
        )
        return client if client.available else None

    # ------------------------------------------------------------------ #
    def run(
        self,
        spec: JobSpec,
        *,
        objective: Objective | None = None,
        dry_run: bool = False,
        max_spend: float | None = None,
        force: bool = False,
        project_root: str | Path | None = None,
        allow_scope_cut: bool = False,
        force_llm: bool = False,
        poll_interval_s: float = 1.0,
        max_wait_s: float = 86_400.0,
        collect_results: bool = False,
    ) -> RunResult:
        """Plan then submit (unless dry-run/refused). Records telemetry + reconciles.

        ``collect_results``: when True and the run finishes terminally, fetch the fan-out's
        per-task return values (``provider.results``) onto ``RunResult.results``. Off by
        default so the common "fire-and-forget / persist-to-Volume" path pays no ``fc.get()``
        round-trip; turn it on for research fan-outs that want their outputs back in-process.
        """
        # Budget fraction BEFORE this run's spend -> one-time threshold alerts on finish (B1).
        before_frac = self._ledger().used_fraction
        report = self.plan(
            spec,
            objective=objective,
            max_spend=max_spend,
            project_root=project_root,
            allow_scope_cut=allow_scope_cut,
            force_llm=force_llm,
        )
        plan, cost = report.plan, report.cost
        run_id: str | None = None
        warnings_out: list[str] = []

        def _result(**kw: Any) -> RunResult:
            base: dict[str, Any] = {
                "spec_name": spec.name,
                "plan": plan,
                "cost": cost,
                "run_id": run_id,
                "budget_decision": report.outcome.decision.value,
                "warnings": list(warnings_out),
            }
            base.update(kw)
            return RunResult(**base)

        if report.refused:
            return _result(submitted=False, status=JobState.deferred, message=report.outcome.message)

        if report.has_errors:
            errs = "; ".join(v.message for v in report.violations if v.is_error)
            return _result(submitted=False, status=JobState.failed,
                           message=f"provider validation failed: {errs}")

        if dry_run:
            return _result(submitted=False, dry_run=True, status=JobState.queued,
                           message=report.outcome.message)

        # Idempotency: skip an identical completed run unless forced (docs/08 D3).
        idem_key = spec.compute_idempotency_key()
        if self.store is not None and not force:
            cached = self.store.completed_run_for_key(idem_key)
            if cached is not None:
                # Same spec => same declared outputs; return them (not the stale empty dict).
                return _result(
                    submitted=False,
                    status=JobState.succeeded,
                    actual_cost_usd=cached.actual_cost_usd,
                    run_record=cached,
                    outputs=dict(spec.outputs),
                    message=f"idempotent skip: identical run {cached.id} already succeeded",
                )

        # Native-cron cap: a spec with a `schedule` deployed on a cron-capable provider
        # consumes one of the provider's deployed-cron slots (Modal Starter = 5). Refuse a
        # NEW cron past the cap and steer to the hwsched-managed scheduler (docs/08 C4).
        native_cron = bool(spec.schedule) and self.caps.supports_cron and self.store is not None
        existing_crons = self.store.list_native_crons() if native_cron else []
        if native_cron:
            decision = evaluate_native_cron(
                (c.key for c in existing_crons), spec.name, self.caps.cron_limit
            )
            if not decision.allowed:
                return _result(submitted=False, status=JobState.deferred,
                               message=decision.message)
            if decision.warning:
                warnings_out.append(decision.warning)

        # Submit (commit-on-submit). Keep the submit failure domain SEPARATE from the poll
        # failure domain: once a handle exists a container may be live, so an error there must
        # not release the budget or drop the handle -- that would orphan + double-pay (E4).
        pjob = self.provider.translate(plan, spec)
        run_id = uuid.uuid4().hex
        if self.store is not None:
            self.store.commit(run_id, cost.high)  # commit-on-submit (docs/05 B3)

        try:
            handle = self.provider.submit(pjob)
        except Exception as exc:  # noqa: BLE001 - submit itself failed: nothing is running
            if self.store is not None:
                self.store.commit(run_id, 0.0)  # release the reservation
            return _result(submitted=False, status=JobState.failed,
                           message=f"submit error: {exc}")

        if native_cron and self.store is not None:
            prior = next((c for c in existing_crons if c.key == spec.name), None)
            now_iso = datetime.now(UTC).isoformat()
            self.store.record_native_cron(NativeCron(
                key=spec.name, name=spec.name, expr=spec.schedule or "",
                provider=self.provider.name,
                created_at=prior.created_at if prior else now_iso, last_deployed_at=now_iso,
            ))

        try:
            final_status = self._await_terminal(handle, poll_interval_s, max_wait_s)
        except Exception as exc:  # noqa: BLE001 - polling failed, but the job may be running
            return _result(
                submitted=True, handle=handle, status=JobState.running,
                message=f"submitted; status polling failed ({exc}); job may still be running "
                        "-- commitment kept, reconnect later",
            )

        if not final_status.is_terminal:
            # Hit the wait bound while still running: do NOT record the estimate as an actual
            # or cache it as succeeded. Keep the commitment; the run is genuinely in flight.
            return _result(
                submitted=True, handle=handle, status=final_status.state,
                message=f"still running after {max_wait_s:g}s wait bound; commitment kept, "
                        "telemetry pending (reconnect to finish)",
            )

        record = self._finalize(handle, run_id, spec, plan,
                                llm_prompt=report.llm_prompt, llm_response=report.llm_response)
        # Opt-in: pull the fan-out's per-task return values back in-process. Best-effort and
        # AFTER finalize (the job is terminal), so a slow/failed ``fc.get()`` can never orphan
        # the run or corrupt the recorded telemetry -- the run already succeeded.
        collected: list[Any] | None = None
        if collect_results:
            with contextlib.suppress(Exception):
                collected = self.provider.results(handle)
        return _result(
            submitted=True,
            handle=handle,
            status=final_status.state,
            actual_cost_usd=record.actual_cost_usd,
            run_record=record,
            outputs=dict(spec.outputs),
            message=final_status.message,
            alerts=self._alerts_since(before_frac),
            results=collected,
        )

    # ------------------------------------------------------------------ #
    def _alerts_since(self, before_fraction: float) -> list[str]:
        """One-time budget-threshold alert messages crossed since *before_fraction* (B1)."""
        if self.store is None:
            return []
        crossed = alerts_for_transition(
            before_fraction,
            self._ledger(),
            self.config.budget.alert_thresholds,
            conservative_fraction=self.config.budget.conservative_fraction,
        )
        return [a.message for a in crossed]

    # ------------------------------------------------------------------ #
    def reap(
        self, run_id: str, handle: Any, spec: JobSpec, plan: ResourcePlan
    ) -> RunRecord | None:
        """Poll a detached, in-flight job once; finalize it if terminal.

        The scheduler's dispatcher submits jobs non-blocking (``max_wait_s=0``) so many
        can run concurrently under the caps; ``reap`` reconnects to one -- matching the
        commitment on ``run_id`` -- and, on terminal, records telemetry and reconciles
        the ledger. Returns the RunRecord when finalized, ``None`` while still running.
        """
        status = self.provider.status(handle)
        if not status.is_terminal:
            return None
        return self._finalize(handle, run_id, spec, plan)

    def _finalize(
        self, handle: Any, run_id: str | None, spec: JobSpec, plan: ResourcePlan,
        *, llm_prompt: str | None = None, llm_response: str | None = None,
    ) -> RunRecord:
        """Collect telemetry into a RunRecord and reconcile the ledger (docs/05 B3).

        Shared by the synchronous ``run`` path and the dispatcher's ``reap`` path so
        the commitment->actuals accounting lives in exactly one place.
        """
        record = self.provider.collect_telemetry(handle)
        record.id = run_id or record.id
        record.name = spec.name
        record.signature = spec.signature()
        record.idempotency_key = spec.compute_idempotency_key()
        record.handle_id = handle.id
        record.plan = plan
        record.image = spec.image
        record.llm_prompt = llm_prompt  # audit: the Stage-3 prompt+response (docs/03)
        record.llm_response = llm_response
        if not record.finished_at:
            record.finished_at = datetime.now(UTC).isoformat()
        if self.store is not None:
            self.store.reconcile(record)  # replace commitment with actuals
        # The run is terminal here (both the sync and the reap paths finalize only after a
        # terminal status), so releasing provider resources cannot orphan in-flight work
        # (docs/08 E4). Best-effort: a cleanup failure must not corrupt the recorded run.
        with contextlib.suppress(Exception):
            self.provider.cleanup(handle)
        return record

    # ------------------------------------------------------------------ #
    def _await_terminal(self, handle: Any, poll_interval_s: float, max_wait_s: float) -> Any:
        """Poll status until terminal. FakeProvider returns terminal immediately;
        Modal will actually wait. Bounded so a stuck job can't hang forever."""
        waited = 0.0
        status = self.provider.status(handle)
        while not status.is_terminal and waited < max_wait_s:
            time.sleep(poll_interval_s)
            waited += poll_interval_s
            status = self.provider.status(handle)
        return status
