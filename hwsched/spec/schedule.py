"""Schedule -- a recurring JobSpec managed by hwsched (docs/06 section 3, docs/08 E1).

Wraps a JobSpec (whose ``schedule`` field holds the cron/period ``expr``) with the
management state the hwsched-managed scheduler needs: the next expected fire, the last
fire, a catch-up policy for missed ticks, and a timezone. Persisted in the store so a
restart resumes without double-firing. ``next_run``/``last_run`` are stored as UTC ISO.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from hwsched.spec.enums import CatchupPolicy
from hwsched.spec.job import JobSpec, PipelineSpec


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Schedule(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: uuid4().hex)
    # A recurring single job OR a whole pipeline/DAG (B5). Both carry ``.name``/``.schedule``;
    # the two are structurally distinct so the union round-trips through the store cleanly.
    spec: JobSpec | PipelineSpec
    expr: str  # cron ("0 8 * * *") or period ("6h") -- mirrors spec.schedule
    timezone: str = "UTC"
    catchup: CatchupPolicy = CatchupPolicy.skip
    enabled: bool = True

    created_at: str = Field(default_factory=_now_iso)
    last_run: str | None = None
    next_run: str  # UTC ISO of the next expected fire (computed by the scheduler)
    runs_count: int = 0

    @property
    def is_pipeline(self) -> bool:
        return isinstance(self.spec, PipelineSpec)


class NativeCron(BaseModel):
    """A cron/period deployed to the provider natively (``modal.Cron``/``Period``), as
    opposed to an hwsched-managed :class:`Schedule`. Tracked in the store so hwsched can
    honor the provider's deployed-cron cap (Modal Starter = 5) without discovering it by
    a failed deploy (docs/06 section 3, docs/08 C4). ``key`` is the stable identity (the
    JobSpec name) so redeploying the same cron updates in place rather than consuming a
    new slot."""

    model_config = ConfigDict(validate_assignment=True)

    key: str
    name: str
    expr: str
    provider: str = "modal"
    created_at: str = Field(default_factory=_now_iso)
    last_deployed_at: str = Field(default_factory=_now_iso)
