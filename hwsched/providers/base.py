"""The Provider interface (docs/04). The core reasons in abstract ResourcePlan +
Capabilities terms; each provider translates that to its own SDK. Adding a cloud =
one new class implementing this Protocol, zero core changes.

IMPORTANT: no provider SDK (e.g. ``modal``) may be imported outside
``hwsched/providers/<name>/``. Enforced by import-linter + tests/test_provider_isolation.py.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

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


class ProviderJob(BaseModel):
    """A translated, ready-to-submit job. ``native_config`` holds provider-native
    kwargs (for Modal: ``@app.function`` kwargs); ``task_inputs`` is the fan-out
    payload already chunked; ``waves`` is how many sequential batches are needed to
    respect concurrency caps."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    provider: str
    spec_name: str
    plan: ResourcePlan
    native_config: dict[str, Any] = Field(default_factory=dict)
    task_inputs: list[Any] = Field(default_factory=list)
    chunks: list[list[Any]] = Field(default_factory=list)
    waves: int = 1
    fanout_api: str = "map"  # "map" | "spawn" | "single"
    notes: list[str] = Field(default_factory=list)


@runtime_checkable
class Provider(Protocol):
    """Contract every adapter implements. See ``FakeProvider`` for the reference impl."""

    name: str

    def capabilities(self) -> Capabilities: ...

    def validate(self, plan: ResourcePlan) -> list[Violation]: ...

    def estimate_cost(self, plan: ResourcePlan) -> CostEstimate: ...

    def translate(self, plan: ResourcePlan, spec: JobSpec) -> ProviderJob: ...

    def submit(self, pjob: ProviderJob) -> Handle: ...

    def status(self, handle: Handle) -> JobStatus: ...

    def logs(self, handle: Handle) -> Iterable[str]: ...

    def cancel(self, handle: Handle) -> None: ...

    def collect_telemetry(self, handle: Handle) -> RunRecord: ...

    def results(self, handle: Handle) -> list[Any]:
        """Return the fan-out's per-task RETURN VALUES, in task order, for a TERMINAL job.

        The counterpart to ``collect_telemetry`` (which yields cost/outcome, not data):
        this yields the actual objects the user's entrypoint returned, so a research
        fan-out can get its outputs back without hand-rolling a Volume round-trip. Called
        only after the run settled (``run(..., collect_results=True)``); may block briefly
        fetching stored results. Best-effort: a provider that cannot recover a given task's
        value should fill it with ``None`` rather than raise, so a partial failure still
        returns a full-length, index-aligned list. Payloads must be picklable/JSON-able --
        this is not a place to stream gigabytes; large artifacts still belong on a Volume.
        """
        ...

    def cleanup(self, handle: Handle) -> None:
        """Release provider resources once a run is TERMINAL (e.g. stop a deployed Modal
        app so a one-shot run leaves nothing lingering -- docs/08 E4 follow-up, backlog
        B7). Called only after the run settled, so it never orphans in-flight work. Must
        be best-effort: it must never raise into the run path."""
        ...
