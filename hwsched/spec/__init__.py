"""The frozen data contract. Everything downstream speaks in these types."""

from __future__ import annotations

from hwsched.spec.capabilities import Capabilities, GpuSpec, Violation
from hwsched.spec.cost import CostBreakdown, CostEstimate
from hwsched.spec.durations import format_duration, parse_duration
from hwsched.spec.enums import (
    CPU_FRAMEWORKS,
    GPU_FRAMEWORKS,
    TREE_FRAMEWORKS,
    BudgetDecision,
    CatchupPolicy,
    DataLocality,
    Device,
    ErrorClass,
    JobState,
    Objective,
    OnFailure,
    Outcome,
    Precision,
    WorkloadType,
)
from hwsched.spec.job import (
    BudgetSpec,
    DataHints,
    JobSpec,
    PipelineSpec,
    ResourceOverrides,
    load_spec_file,
)
from hwsched.spec.plan import ResourcePlan
from hwsched.spec.queue import (
    ACTIVE_STATES,
    PENDING_STATES,
    TERMINAL_STATES,
    QueueEntry,
)
from hwsched.spec.schedule import NativeCron, Schedule
from hwsched.spec.signals import (
    DeclaredSignals,
    HistorySignals,
    Signals,
    StaticSignals,
)
from hwsched.spec.telemetry import Handle, JobStatus, RunRecord, RunResult

__all__ = [
    # enums
    "WorkloadType",
    "Device",
    "Objective",
    "Precision",
    "DataLocality",
    "Outcome",
    "ErrorClass",
    "BudgetDecision",
    "JobState",
    "OnFailure",
    "CatchupPolicy",
    "GPU_FRAMEWORKS",
    "CPU_FRAMEWORKS",
    "TREE_FRAMEWORKS",
    # durations
    "parse_duration",
    "format_duration",
    # job
    "JobSpec",
    "PipelineSpec",
    "DataHints",
    "ResourceOverrides",
    "BudgetSpec",
    "load_spec_file",
    # plan
    "ResourcePlan",
    # queue
    "QueueEntry",
    "PENDING_STATES",
    "ACTIVE_STATES",
    "TERMINAL_STATES",
    # schedule
    "Schedule",
    "NativeCron",
    # signals
    "Signals",
    "DeclaredSignals",
    "StaticSignals",
    "HistorySignals",
    # cost
    "CostEstimate",
    "CostBreakdown",
    # capabilities
    "Capabilities",
    "GpuSpec",
    "Violation",
    # telemetry
    "RunRecord",
    "RunResult",
    "Handle",
    "JobStatus",
]
