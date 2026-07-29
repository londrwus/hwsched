"""DAG pipeline engine (docs/06 section 4; docs/08 E2/E3/E6).

Runs a ``PipelineSpec`` -- a set of JobSpecs wired by ``depends_on`` -- as one command.
Each node keeps its OWN ResourcePlan (right hardware per stage). The whole-DAG cost is
estimated and budget-guarded BEFORE anything runs (E3), so you never get 80% through a
pipeline and hit the wall. A failed node blocks its descendants while independent
branches continue (E2); ``on_failure`` selects retry / skip_descendants (default) /
fail_fast. Re-running resumes from the failed node because already-succeeded nodes
idempotent-skip (D3) when a store is present.

**Parallel execution (B3):** independent branches run concurrently. Ready nodes (all
deps succeeded) are enqueued on the priority queue and admitted by the ``Dispatcher``
under the SAME workspace caps + budget as everything else -- one admission-control path,
never over the GPU/container caps. When no store is available the engine falls back to
serial topological execution.

Cross-node data flows through each node's declared ``outputs`` (e.g. a Modal Volume path)
which are threaded to a dependent's ``inputs`` (B4): the engine wires the context; the
provider's volumes carry the bytes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hwsched.config import HwschedConfig
from hwsched.providers.base import Provider
from hwsched.scheduler.dispatcher import Dispatcher
from hwsched.scheduler.runner import OnDemandRunner, PlanReport
from hwsched.spec import JobSpec, PipelineSpec, RunResult
from hwsched.spec.enums import JobState, OnFailure
from hwsched.store.base import RunStore

_SUCCEEDED = "succeeded"
_FAILED = "failed"
_SKIPPED = "skipped"
_PENDING = "pending"
_RUNNING = "running"
_TERMINAL_NODE = frozenset({_SUCCEEDED, _FAILED, _SKIPPED})


@dataclass
class DagNodePlan:
    name: str
    report: PlanReport


@dataclass
class DagPlan:
    pipeline_name: str
    nodes: list[DagNodePlan]
    total_expected: float
    total_high: float
    total_duration_s: float
    cap: float | None
    remaining: float
    message: str

    @property
    def node_refused(self) -> list[str]:
        return [n.name for n in self.nodes if n.report.refused or n.report.has_errors]

    @property
    def over_budget(self) -> bool:
        cap = self.cap if self.cap is not None else float("inf")
        return self.total_high > min(cap, self.remaining) + 1e-9

    @property
    def refused(self) -> bool:
        return self.over_budget or bool(self.node_refused)


@dataclass
class DagNodeResult:
    name: str
    state: str  # succeeded | failed | skipped
    result: RunResult | None = None
    message: str = ""


@dataclass
class DagResult:
    pipeline_name: str
    status: str  # succeeded | partial | failed | refused
    nodes: list[DagNodeResult] = field(default_factory=list)
    total_cost_usd: float = 0.0
    message: str = ""


class DagRunner:
    def __init__(
        self, config: HwschedConfig, provider: Provider, store: RunStore | None = None
    ) -> None:
        self.config = config
        self.provider = provider
        self.store = store
        self.runner = OnDemandRunner(config, provider, store=store)

    # ------------------------------------------------------------------ #
    def plan_dag(self, pipeline: PipelineSpec) -> DagPlan:
        """Plan every node (no spend) and sum the conservative cost for the whole-DAG guard."""
        nodes = [DagNodePlan(job.name, self.runner.plan(job)) for job in pipeline.topological_order()]
        total_expected = sum(n.report.cost.expected for n in nodes)
        total_high = sum(n.report.cost.high for n in nodes)
        total_duration = sum(n.report.cost.duration_s for n in nodes)
        remaining = self.runner._ledger().remaining
        cap = pipeline.budget.max_usd
        plan = DagPlan(
            pipeline_name=pipeline.name, nodes=nodes,
            total_expected=total_expected, total_high=total_high,
            total_duration_s=total_duration, cap=cap, remaining=remaining, message="",
        )
        plan.message = self._dag_plan_message(plan)
        return plan

    def run_dag(self, pipeline: PipelineSpec, *, dry_run: bool = False) -> DagResult:
        """Whole-DAG budget guard (E3), then run the DAG under E2 failure rules.

        With a store, independent branches run concurrently through the dispatcher's
        admission control (B3); without one, execution falls back to serial topological
        order. Either way: a failed node blocks its descendants, independent branches
        continue, ``fail_fast`` aborts, and re-runs idempotent-skip succeeded nodes."""
        dag_plan = self.plan_dag(pipeline)
        if dag_plan.refused:
            return DagResult(pipeline.name, status="refused", message=dag_plan.message,
                             nodes=[DagNodeResult(n.name, _SKIPPED, message="pipeline refused")
                                    for n in dag_plan.nodes])
        if dry_run:
            return DagResult(pipeline.name, status="planned", message=dag_plan.message,
                             nodes=[DagNodeResult(n.name, "planned") for n in dag_plan.nodes])

        if self.store is None:
            return self._run_serial(pipeline)
        return self._run_parallel(pipeline)

    # ------------------------------------------------------------------ #
    # parallel execution via the dispatcher (B3)
    # ------------------------------------------------------------------ #
    def _run_parallel(self, pipeline: PipelineSpec) -> DagResult:
        """Enqueue ready nodes and let the dispatcher admit them concurrently under caps +
        budget. One admission-control path for the whole system (docs/06, docs/08 C2)."""
        assert self.store is not None
        dispatcher = Dispatcher(self.config, self.provider, self.store)
        jobs = {j.name: j for j in pipeline.topological_order()}
        order = list(jobs)
        deps = {n: list(jobs[n].depends_on) for n in jobs}

        state: dict[str, str] = dict.fromkeys(order, _PENDING)
        entry_id: dict[str, str] = {}
        results: dict[str, DagNodeResult] = {}
        total_cost = 0.0
        aborted = False

        for _ in range(max(1, self.config.scheduler.max_passes)):
            # 1) Resolve pending nodes that can no longer run: aborted, or an upstream
            #    node failed/was skipped (block descendants; independent branches continue).
            for n in order:
                if state[n] != _PENDING:
                    continue
                if aborted:
                    state[n] = _SKIPPED
                    results[n] = DagNodeResult(n, _SKIPPED, message="pipeline aborted (fail_fast)")
                    continue
                bad = [d for d in deps[n] if state.get(d) in (_FAILED, _SKIPPED)]
                if bad:
                    state[n] = _SKIPPED
                    results[n] = DagNodeResult(
                        n, _SKIPPED,
                        message=f"skipped: upstream {', '.join(bad)} did not succeed")

            # 2) Enqueue every node whose deps have all succeeded (a whole ready wave).
            for n in order:
                if state[n] == _PENDING and n not in entry_id and all(
                    state[d] == _SUCCEEDED for d in deps[n]
                ):
                    node_spec = self._with_upstream_inputs(jobs[n], jobs, results)
                    # The whole-DAG budget guard already approved this pipeline, so its nodes
                    # must not be caught by the dispatcher's conservative-mode deferral of
                    # low-priority (<=0) jobs (B1) -- that would stall a budget-approved DAG.
                    if node_spec.priority <= 0:
                        node_spec = node_spec.model_copy(update={"priority": 1})
                    entry_id[n] = dispatcher.enqueue(node_spec).id
                    state[n] = _RUNNING

            if all(state[n] in _TERMINAL_NODE for n in order):
                break

            # 3) One dispatcher pass: admit the ready wave under caps + budget, reap finished.
            dispatcher.tick()

            # 4) Settle any node whose queue entry reached a terminal state.
            for n in order:
                if state[n] != _RUNNING:
                    continue
                entry = self.store.get_queue_entry(entry_id[n])
                if entry is None or not entry.is_terminal:
                    continue
                node_result, cost = self._settle_node(jobs[n], entry)
                results[n] = node_result
                state[n] = node_result.state
                total_cost += cost
                if node_result.state != _SUCCEEDED and jobs[n].on_failure is OnFailure.fail_fast:
                    aborted = True

        # Any node still not settled (pathological -- exceeded the pass budget) is reported.
        for n in order:
            results.setdefault(n, DagNodeResult(
                n, _FAILED, message="did not settle within the dispatch pass budget"))

        ordered = [results[n] for n in order]
        return DagResult(
            pipeline.name, status=self._overall_status(ordered),
            nodes=ordered, total_cost_usd=total_cost,
            message=f"{sum(r.state == _SUCCEEDED for r in ordered)}/{len(ordered)} nodes succeeded",
        )

    def _settle_node(self, job: JobSpec, entry) -> tuple[DagNodeResult, float]:
        """Turn a terminal queue entry into a node result + its actual cost."""
        if entry.state is JobState.succeeded:
            cost = 0.0
            if entry.run_id:
                rec = self.store.get_run(entry.run_id) if self.store else None
                cost = rec.actual_cost_usd if rec and rec.actual_cost_usd else 0.0
            return DagNodeResult(job.name, _SUCCEEDED, message=entry.message or ""), cost
        return DagNodeResult(
            job.name, _FAILED, message=entry.last_error or entry.message or ""), 0.0

    # ------------------------------------------------------------------ #
    # serial fallback (no store -> no queue) -- preserves the original semantics
    # ------------------------------------------------------------------ #
    def _run_serial(self, pipeline: PipelineSpec) -> DagResult:
        jobs = {j.name: j for j in pipeline.topological_order()}
        state: dict[str, str] = {}
        results: dict[str, DagNodeResult] = {}
        total_cost = 0.0
        aborted = False

        for job in pipeline.topological_order():
            if aborted:
                state[job.name] = _SKIPPED
                results[job.name] = DagNodeResult(job.name, _SKIPPED,
                                                  message="pipeline aborted (fail_fast)")
                continue
            blocked_by = [d for d in job.depends_on if state.get(d) != _SUCCEEDED]
            if blocked_by:
                state[job.name] = _SKIPPED
                results[job.name] = DagNodeResult(
                    job.name, _SKIPPED,
                    message=f"skipped: upstream {', '.join(blocked_by)} did not succeed")
                continue
            node_result = self._run_node(self._with_upstream_inputs(job, jobs, results))
            if node_result.result and node_result.result.actual_cost_usd:
                total_cost += node_result.result.actual_cost_usd
            state[job.name] = node_result.state
            results[job.name] = node_result
            if node_result.state != _SUCCEEDED and job.on_failure is OnFailure.fail_fast:
                aborted = True

        ordered = [results[j.name] for j in pipeline.topological_order()]
        return DagResult(
            pipeline.name, status=self._overall_status(ordered),
            nodes=ordered, total_cost_usd=total_cost,
            message=f"{sum(r.state == _SUCCEEDED for r in ordered)}/{len(ordered)} nodes succeeded",
        )

    def _run_node(self, job: JobSpec) -> DagNodeResult:
        result = self.runner.run(job)
        # on_failure=retry: one more attempt, ignoring the idempotency cache.
        if result.status is not JobState.succeeded and job.on_failure is OnFailure.retry:
            result = self.runner.run(job, force=True)
        state = _SUCCEEDED if result.status is JobState.succeeded else _FAILED
        return DagNodeResult(job.name, state, result=result, message=result.message or "")

    # ------------------------------------------------------------------ #
    # artifact passing (B4): a node receives its upstream deps' declared outputs as
    # ``inputs`` (keyed by output name), so a downstream stage can read what an upstream
    # stage produced. The node's own explicit ``inputs`` win. Provider-agnostic: the paths
    # are opaque here (e.g. ``volume://pipeline/features``); the provider materializes them.
    # ------------------------------------------------------------------ #
    def _with_upstream_inputs(
        self, job: JobSpec, jobs: dict[str, JobSpec], results: dict[str, DagNodeResult]
    ) -> JobSpec:
        if not job.depends_on:
            return job
        upstream: dict[str, str] = {}
        for dep in job.depends_on:
            dep_job = jobs.get(dep)
            if dep_job is not None:
                upstream.update(dep_job.outputs)
        if not upstream:
            return job
        merged = {**upstream, **job.inputs}  # the node's explicit inputs override upstream
        if merged == job.inputs:
            return job
        return job.model_copy(update={"inputs": merged})

    @staticmethod
    def _overall_status(results: list[DagNodeResult]) -> str:
        succeeded = sum(r.state == _SUCCEEDED for r in results)
        if succeeded == len(results):
            return "succeeded"
        if succeeded == 0:
            return "failed"
        return "partial"

    @staticmethod
    def _dag_plan_message(plan: DagPlan) -> str:
        if plan.node_refused:
            return f"pipeline refused: node(s) {', '.join(plan.node_refused)} over budget/invalid"
        if plan.over_budget:
            budget = min(plan.cap if plan.cap is not None else float("inf"), plan.remaining)
            return (f"pipeline refused: whole-DAG est high ${plan.total_high:.2f} exceeds "
                    f"available ${budget:.2f}")
        return (f"pipeline OK: {len(plan.nodes)} stages, est ${plan.total_expected:.2f} "
                f"(high ${plan.total_high:.2f})")
