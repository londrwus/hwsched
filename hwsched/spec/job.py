"""JobSpec -- the single declarative input to hwsched (docs/02-job-spec.md).

Says *what to run* and the constraints, never the hardware directly (that is the
planner's job) -- with optional ``resources.*`` overrides as hard pins. YAML/TOML
(CLI) and the Python API both parse into this one model.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hwsched.spec.durations import parse_duration
from hwsched.spec.enums import (
    DataLocality,
    Device,
    Objective,
    OnFailure,
    Precision,
    WorkloadType,
)


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class DataHints(_Base):
    """Data hints that help sizing and data-locality decisions."""

    size_gb: float = 0.0
    rows: int | None = None
    source: str | None = None
    locality: DataLocality = DataLocality.auto

    @model_validator(mode="after")
    def _infer_locality(self) -> DataHints:
        if self.locality is DataLocality.auto and self.source:
            s = self.source.lower()
            if s.startswith("volume://"):
                object.__setattr__(self, "locality", DataLocality.volume)
            elif s.startswith(("s3://", "gs://", "https://", "http://")):
                object.__setattr__(self, "locality", DataLocality.remote)
            elif s.startswith("local://") or s.startswith("file://"):
                object.__setattr__(self, "locality", DataLocality.upload)
        return self


class ResourceOverrides(_Base):
    """Escape hatch: any field set here is a HARD PIN the planner must honor
    (validated against provider capabilities early -- fail fast, not at submit)."""

    device: Device | None = None
    gpu_type: str | list[str] | None = None
    gpu_count: int | None = Field(default=None, ge=1)
    cpu: float | list[float] | None = None  # cores, or [request, limit]
    memory_gb: float | None = Field(default=None, gt=0)
    disk_gb: float | None = Field(default=None, gt=0)

    @property
    def is_empty(self) -> bool:
        return all(
            getattr(self, f) is None
            for f in ("device", "gpu_type", "gpu_count", "cpu", "memory_gb", "disk_gb")
        )


class BudgetSpec(_Base):
    max_usd: float | None = Field(default=None, gt=0)


class JobSpec(_Base):
    # --- identity & entrypoint ---
    name: str
    entrypoint: str  # "module:function" or "path/to/script.py:function"
    args: dict[str, Any] = Field(default_factory=dict)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    image: str | None = None
    # Extra pip requirements layered on the base image (registry ``image`` or the default
    # debian-slim). Lets a job bring its research deps -- ``["pandas", "yfinance"]`` -- without
    # pre-baking a custom registry image, so real dependency-bearing fan-outs run on Modal.
    pip: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    secrets: list[str] = Field(default_factory=list)

    # --- workload classification (drives sizing) ---
    workload: WorkloadType
    framework: str | None = None
    precision: Precision = Precision.auto

    # --- fan-out / parallelism ---
    params: dict[str, list[Any]] = Field(default_factory=dict)
    tasks: list[Any] | None = None
    n_tasks: int | None = Field(default=None, ge=1)
    chunk_size: int | None = Field(default=None, ge=1)
    max_parallel: int | None = Field(default=None, ge=1)

    # --- data hints ---
    data: DataHints = Field(default_factory=DataHints)

    # --- optional resource overrides (hard pins) ---
    resources: ResourceOverrides = Field(default_factory=ResourceOverrides)

    # --- objective, budget & policy ---
    objective: Objective | None = None  # None => fall back to config default
    deadline: int | None = None  # seconds (parsed from "1h" etc.)
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    priority: int = 0
    preemptible: bool | None = None  # None => provider/planner default (True for batch)
    retries: int = Field(default=2, ge=0)
    timeout: int | None = None  # seconds; None => planner sets from estimate
    region: str | None = None
    provider: str | None = None  # None => config default

    # --- scheduling & orchestration ---
    schedule: str | None = None  # cron "0 8 * * *" or period "6h"
    depends_on: list[str] = Field(default_factory=list)
    outputs: dict[str, str] = Field(default_factory=dict)
    # Artifact inputs (DAG stage passing, B4). Usually filled by the DAG engine from an
    # upstream node's ``outputs`` (keyed by output name); an explicit entry here wins.
    inputs: dict[str, str] = Field(default_factory=dict)
    on_failure: OnFailure | None = None  # DAG node failure policy
    idempotency_key: str | None = None

    # --------------------------------------------------------------------- #
    # validators
    # --------------------------------------------------------------------- #
    @field_validator("deadline", "timeout", mode="before")
    @classmethod
    def _parse_durations(cls, v: Any) -> int | None:
        return parse_duration(v)

    @field_validator("params", mode="before")
    @classmethod
    def _normalize_params(cls, v: Any) -> Any:
        # Allow a scalar in the grid to mean a single-element axis.
        if isinstance(v, dict):
            return {k: (val if isinstance(val, list) else [val]) for k, val in v.items()}
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> JobSpec:
        if self.tasks is not None and self.params:
            raise ValueError("specify either `params` (grid) or `tasks` (explicit list), not both")
        return self

    # --------------------------------------------------------------------- #
    # derived helpers
    # --------------------------------------------------------------------- #
    @property
    def module(self) -> str:
        return self.entrypoint.split(":", 1)[0]

    @property
    def function(self) -> str:
        parts = self.entrypoint.split(":", 1)
        return parts[1] if len(parts) == 2 else ""

    @property
    def resolved_n_tasks(self) -> int:
        """Number of fan-out tasks: explicit list, grid product, n_tasks, else 1."""
        if self.tasks is not None:
            return len(self.tasks)
        if self.params:
            n = 1
            for vals in self.params.values():
                n *= max(1, len(vals))
            return n
        if self.n_tasks is not None:
            return self.n_tasks
        return 1

    def enumerate_tasks(self) -> list[dict[str, Any]] | list[Any]:
        """Materialize the task inputs (Cartesian product of the grid, or the list).

        For ``n_tasks``-only specs (non-enumerable), returns an index list.
        """
        if self.tasks is not None:
            return list(self.tasks)
        if self.params:
            keys = list(self.params.keys())
            return [
                dict(zip(keys, combo, strict=True))
                for combo in itertools.product(*self.params.values())
            ]
        if self.n_tasks is not None:
            return list(range(self.n_tasks))
        return [self.kwargs or {}]

    def signature(self) -> str:
        """History-lookup key: name + workload + framework + rounded data size."""
        size_bucket = round(self.data.size_gb, 1)
        raw = f"{self.name}|{self.workload.value}|{self.framework or '-'}|{size_bucket}"
        return raw

    def compute_idempotency_key(self) -> str:
        """Dedup key = hash(spec-that-affects-results + image). A code/image change
        must invalidate the cache (docs/02, docs/08 D3). If the user pinned an
        ``idempotency_key`` we honor it verbatim."""
        if self.idempotency_key:
            return self.idempotency_key
        payload = {
            "name": self.name,
            "entrypoint": self.entrypoint,
            "workload": self.workload.value,
            "framework": self.framework,
            "precision": self.precision.value,
            "args": self.args,
            "kwargs": self.kwargs,
            "params": self.params,
            "tasks": self.tasks,
            "n_tasks": self.n_tasks,
            "image": self.image,
            "pip": sorted(self.pip),  # a dependency-set change can change results -> new run
            "env": self.env,  # non-secret env can change results -> invalidates the cache
            "secrets": sorted(self.secrets),  # names only; a changed secret set is a new run
            "data": self.data.model_dump(mode="json"),
            "inputs": self.inputs,  # upstream artifact paths change results (B4)
        }
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    # --------------------------------------------------------------------- #
    # loaders
    # --------------------------------------------------------------------- #
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobSpec:
        return cls.model_validate(data)


class PipelineSpec(_Base):
    """A multi-stage DAG of JobSpecs (docs/06 Phase 4). Loaded when a YAML has a
    top-level ``jobs:`` list. Phase 1 only *runs* single JobSpecs, but we parse and
    validate pipelines now for forward-compat and the `validate` command."""

    name: str
    schedule: str | None = None
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    jobs: list[JobSpec]

    @model_validator(mode="after")
    def _validate_dag(self) -> PipelineSpec:
        names = [j.name for j in self.jobs]
        if len(names) != len(set(names)):
            raise ValueError("duplicate job names in pipeline")
        known = set(names)
        for j in self.jobs:
            for dep in j.depends_on:
                if dep not in known:
                    raise ValueError(f"job {j.name!r} depends on unknown job {dep!r}")
        self._assert_acyclic()
        return self

    def _assert_acyclic(self) -> None:
        graph = {j.name: set(j.depends_on) for j in self.jobs}
        state: dict[str, int] = {}  # 0=unvisited,1=in-stack,2=done

        def visit(node: str) -> None:
            if state.get(node) == 2:
                return
            if state.get(node) == 1:
                raise ValueError(f"circular dependency detected at {node!r}")
            state[node] = 1
            for dep in graph[node]:
                visit(dep)
            state[node] = 2

        for n in graph:
            visit(n)

    def topological_order(self) -> list[JobSpec]:
        by_name = {j.name: j for j in self.jobs}
        graph = {j.name: set(j.depends_on) for j in self.jobs}
        ordered: list[str] = []
        seen: set[str] = set()

        def visit(node: str) -> None:
            if node in seen:
                return
            for dep in sorted(graph[node]):
                visit(dep)
            seen.add(node)
            ordered.append(node)

        for n in sorted(graph):
            visit(n)
        return [by_name[n] for n in ordered]


def load_spec_file(path: str | Path) -> JobSpec | PipelineSpec:
    """Parse a YAML/JSON spec file into a JobSpec, or a PipelineSpec if it has ``jobs:``."""
    import yaml  # local import keeps the top-level import light

    p = Path(path)
    text = p.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{p}: expected a mapping at the top level")
    if "jobs" in data:
        return PipelineSpec.model_validate(data)
    return JobSpec.model_validate(data)
