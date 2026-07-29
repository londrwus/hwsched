"""Budget guard -- the gate between plan and submit (docs/05).

The $30/month hard-stops, so cost is a gate, not a report. The guard compares a
plan's *conservative* ``est.high`` against what's available (remaining monthly budget
and the per-job cap), then APPROVES, DOWNGRADES (walk the ladder, re-estimate) or
REFUSES with the cheapest feasible alternative. It can downgrade or refuse but is
never bypassed (docs/08 invariant 1).

The ladder here covers preemptible + cheaper-GPU + bigger-chunks + (opt-in) scope cut.
GPU->CPU is a *planner* re-plan (Stage 4): converting a GPU-timed task to CPU would
mis-estimate here, so the guard only *suggests* it on refusal.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from hwsched.config import HwschedConfig
from hwsched.spec import Capabilities, CostEstimate, ResourcePlan
from hwsched.spec.enums import BudgetDecision, Device
from hwsched.store.base import LedgerState

ReEstimate = Callable[[ResourcePlan], CostEstimate]


@dataclass(frozen=True)
class _Transform:
    reason: str
    apply: Callable[[ResourcePlan, Capabilities], ResourcePlan | None]


class GuardOutcome:
    """Result of a guard evaluation."""

    def __init__(
        self,
        decision: BudgetDecision,
        plan: ResourcePlan,
        estimate: CostEstimate,
        *,
        cap: float,
        remaining: float,
        conservative_mode: bool,
        applied: list[str],
        message: str,
    ) -> None:
        self.decision = decision
        self.plan = plan
        self.estimate = estimate
        self.cap = cap
        self.remaining = remaining
        self.conservative_mode = conservative_mode
        self.applied = applied
        self.message = message

    @property
    def approved(self) -> bool:
        return self.decision in (BudgetDecision.approve, BudgetDecision.downgrade)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"GuardOutcome({self.decision.value}, cap=${self.cap:.2f}, {self.message!r})"


# --------------------------------------------------------------------------- #
# ladder transforms
# --------------------------------------------------------------------------- #
def _enable_preemptible(plan: ResourcePlan, caps: Capabilities) -> ResourcePlan | None:
    if plan.preemptible:
        return None
    return plan.with_changes(preemptible=True)


def _cheaper_gpu(plan: ResourcePlan, caps: Capabilities) -> ResourcePlan | None:
    if plan.device is not Device.gpu or not plan.gpu_type_primary:
        return None
    cheaper = caps.cheaper_gpu_than(plan.gpu_type_primary, plan.gpu_mem_gb_needed or 0.0)
    if cheaper is None:
        return None
    return plan.with_changes(gpu_type=cheaper.name)


def _bigger_chunks(plan: ResourcePlan, caps: Capabilities) -> ResourcePlan | None:
    if plan.n_tasks <= 1 or plan.chunk_size >= plan.n_tasks:
        return None
    new_chunk = min(plan.n_tasks, plan.chunk_size * 2)
    new_invocations = math.ceil(plan.n_tasks / new_chunk)
    new_workers = max(1, min(plan.n_workers, new_invocations))
    return plan.with_changes(chunk_size=new_chunk, n_workers=new_workers, waves=0)


def _scope_cut(plan: ResourcePlan, caps: Capabilities) -> ResourcePlan | None:
    # Only reached when explicitly opted in. Halve the task count.
    if plan.n_tasks <= 1:
        return None
    new_n = max(1, plan.n_tasks // 2)
    if new_n == plan.n_tasks:
        return None
    new_invocations = math.ceil(new_n / max(1, plan.chunk_size))
    return plan.with_changes(n_tasks=new_n, n_workers=max(1, min(plan.n_workers, new_invocations)))


class BudgetGuard:
    def __init__(self, config: HwschedConfig, caps: Capabilities) -> None:
        self.config = config
        self.caps = caps

    # ------------------------------------------------------------------ #
    def _ladder(self, conservative: bool, allow_scope_cut: bool) -> Iterator[_Transform]:
        yield _Transform("enable preemptible (base rate)", _enable_preemptible)
        # Step down the GPU ladder repeatedly (each call steps one rung).
        for _ in range(len(self.caps.gpus)):
            yield _Transform("downgrade to a cheaper GPU that still fits", _cheaper_gpu)
        # Fewer cold starts by using larger chunks (a few doublings).
        for _ in range(4):
            yield _Transform("use larger chunks (fewer cold starts)", _bigger_chunks)
        if allow_scope_cut:
            for _ in range(3):
                yield _Transform("cut sweep scope (opt-in: partial grid)", _scope_cut)

    def _caps_and_budget(
        self, ledger: LedgerState, job_budget_max_usd: float | None
    ) -> tuple[float, float]:
        monthly_cap = math.inf if self.config.budget.allow_overage else ledger.remaining
        job_cap = (
            job_budget_max_usd
            if job_budget_max_usd is not None
            else self.config.budget.per_job_max_usd
        )
        return min(monthly_cap, job_cap), job_cap

    def evaluate(
        self,
        plan: ResourcePlan,
        estimate: CostEstimate,
        ledger: LedgerState,
        *,
        reestimate: ReEstimate,
        job_budget_max_usd: float | None = None,
        allow_scope_cut: bool = False,
    ) -> GuardOutcome:
        cap, job_cap = self._caps_and_budget(ledger, job_budget_max_usd)
        conservative = ledger.used_fraction >= self.config.budget.conservative_fraction

        if estimate.high <= cap:
            return GuardOutcome(
                BudgetDecision.approve,
                plan,
                estimate,
                cap=cap,
                remaining=ledger.remaining,
                conservative_mode=conservative,
                applied=[],
                message=(
                    f"approved: est high ${estimate.high:.2f} <= cap ${cap:.2f} "
                    f"(remaining ${ledger.remaining:.2f})"
                ),
            )

        # Walk the downgrade ladder, re-estimating after each cumulative step.
        candidate = plan
        est = estimate
        applied: list[str] = []
        for transform in self._ladder(conservative, allow_scope_cut):
            new = transform.apply(candidate, self.caps)
            if new is None:
                continue
            candidate = new
            est = reestimate(candidate)
            applied.append(transform.reason)
            if est.high <= cap:
                final = candidate.with_changes(downgraded=True)
                final.add_reason(
                    "Budget downgrade [" + "; ".join(applied) + f"] to fit ${cap:.2f} cap "
                    f"(est high ${est.high:.2f})"
                )
                return GuardOutcome(
                    BudgetDecision.downgrade,
                    final,
                    est,
                    cap=cap,
                    remaining=ledger.remaining,
                    conservative_mode=conservative,
                    applied=applied,
                    message=(
                        f"downgraded to fit ${cap:.2f}: " + "; ".join(applied)
                    ),
                )

        # Nothing fit -> refuse with the cheapest alternative + concrete suggestions.
        suggestions: list[str] = []
        if plan.device is Device.gpu:
            suggestions.append("switch to CPU if the workload allows (planner GPU->CPU)")
        if job_cap < ledger.remaining:
            suggestions.append(f"raise this job's budget.max_usd above ${job_cap:.2f}")
        else:
            suggestions.append("defer to next month's budget reset, or raise monthly_budget_usd")
        if not allow_scope_cut and plan.n_tasks > 1:
            suggestions.append("re-run with a coarser grid (explicit scope cut)")
        message = (
            f"REFUSED: cheapest feasible plan still ${est.high:.2f} > cap ${cap:.2f} "
            f"(remaining ${ledger.remaining:.2f}, job cap ${job_cap:.2f}). "
            f"Options: {'; '.join(suggestions)}."
        )
        return GuardOutcome(
            BudgetDecision.refuse,
            candidate,
            est,
            cap=cap,
            remaining=ledger.remaining,
            conservative_mode=conservative,
            applied=applied,
            message=message,
        )
