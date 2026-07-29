"""hwsched -- provider-agnostic compute decision + orchestration layer.

Public surface is intentionally small and stable. The heavy entrypoints
(:func:`plan`, :func:`run`) are imported lazily so that ``import hwsched`` stays
cheap and never pulls in a provider SDK.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hwsched.spec import (
    Capabilities,
    CostEstimate,
    Device,
    GpuSpec,
    JobSpec,
    Objective,
    PipelineSpec,
    Precision,
    ResourcePlan,
    RunRecord,
    RunResult,
    Signals,
    WorkloadType,
)

__version__ = "0.1.0"

__all__ = [
    "JobSpec",
    "PipelineSpec",
    "ResourcePlan",
    "Signals",
    "CostEstimate",
    "RunRecord",
    "RunResult",
    "Capabilities",
    "GpuSpec",
    "WorkloadType",
    "Device",
    "Objective",
    "Precision",
    "plan",
    "run",
    "__version__",
]

if TYPE_CHECKING:  # pragma: no cover
    from hwsched.api import plan, run


def __getattr__(name: str) -> Any:
    # Lazy re-export so the top-level import doesn't drag in scheduler/providers.
    if name in {"plan", "run"}:
        from hwsched import api

        return getattr(api, name)
    raise AttributeError(f"module 'hwsched' has no attribute {name!r}")
