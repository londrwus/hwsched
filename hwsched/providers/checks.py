"""Shared, provider-agnostic capability validation (docs/04 validate()).

Both adapters delegate here so the checks can't drift. Pure: depends only on the
abstract ResourcePlan + Capabilities. Returns errors (block submit) and warnings
(surface but allow). Concurrency over-caps are *warnings* here because the provider's
``translate`` waves the fan-out to respect them; per-container / type limits are hard
errors surfaced BEFORE any network call (fail fast, docs/04 rule 5)."""

from __future__ import annotations

from hwsched.spec import Capabilities, ResourcePlan, Violation
from hwsched.spec.enums import Device


def _gpu_names(plan: ResourcePlan) -> list[str]:
    if plan.gpu_type is None:
        return []
    if isinstance(plan.gpu_type, list):
        return list(plan.gpu_type)
    return [plan.gpu_type]


def validate_plan(plan: ResourcePlan, caps: Capabilities) -> list[Violation]:
    """Validate an abstract plan against a provider's capabilities."""
    out: list[Violation] = []

    if plan.device is Device.gpu:
        names = _gpu_names(plan)
        if not names:
            out.append(
                Violation(code="gpu_missing_type", field="gpu_type",
                          message="device=gpu but no gpu_type specified")
            )
        for name in names:
            spec = caps.gpu_by_name(name)
            if spec is None:
                out.append(
                    Violation(
                        code="gpu_unknown", field="gpu_type",
                        message=f"GPU {name!r} not offered by provider "
                                f"(available: {[g.name for g in caps.gpus]})",
                    )
                )
        if plan.gpu_count < 1:
            out.append(
                Violation(code="gpu_count_low", field="gpu_count",
                          message="device=gpu requires gpu_count >= 1")
            )
        primary = caps.gpu_by_name(plan.gpu_type_primary or "")
        if primary is not None and plan.gpu_count > primary.max_per_container:
            out.append(
                Violation(
                    code="gpu_count_high", field="gpu_count",
                    message=f"{plan.gpu_count} x {primary.name} exceeds "
                            f"max_per_container={primary.max_per_container}",
                )
            )
        if plan.gpu_count > 2:
            out.append(
                Violation(
                    code="gpu_count_wait", field="gpu_count", severity="warn",
                    message=f">2 GPUs/container ({plan.gpu_count}) usually means longer "
                            "scheduling waits; prefer a bigger single GPU",
                )
            )
        concurrent_gpus = plan.gpu_count * max(1, plan.n_workers)
        if concurrent_gpus > caps.max_gpu_concurrency:
            out.append(
                Violation(
                    code="gpu_concurrency", field="n_workers", severity="warn",
                    message=f"{concurrent_gpus} concurrent GPUs exceeds cap "
                            f"{caps.max_gpu_concurrency}; scheduler must wave the fan-out",
                )
            )
    else:
        if plan.cpu_cores < caps.min_cpu_cores:
            out.append(
                Violation(
                    code="cpu_below_min", field="cpu_cores",
                    message=f"cpu_cores {plan.cpu_cores} below provider min "
                            f"{caps.min_cpu_cores}",
                )
            )

    # Container concurrency: over-cap is handled by waving -> warning, not error.
    workers = max(plan.n_workers, plan.max_containers)
    if workers > caps.max_container_concurrency:
        out.append(
            Violation(
                code="container_concurrency", field="n_workers", severity="warn",
                message=f"{workers} containers exceeds cap {caps.max_container_concurrency}; "
                        "scheduler must wave the fan-out",
            )
        )

    if plan.timeout_s > caps.max_timeout_s:
        out.append(
            Violation(
                code="timeout_high", field="timeout_s",
                message=f"timeout {plan.timeout_s}s exceeds provider max {caps.max_timeout_s}s",
            )
        )

    if plan.n_tasks > caps.max_total_inputs:
        out.append(
            Violation(
                code="total_inputs", field="n_tasks", severity="warn",
                message=f"{plan.n_tasks} tasks exceeds per-function total input ceiling "
                        f"{caps.max_total_inputs}; split across function invocations",
            )
        )

    if plan.region and caps.regions and plan.region not in caps.regions:
        out.append(
            Violation(
                code="region_unknown", field="region",
                message=f"region {plan.region!r} not in provider regions {caps.regions}",
            )
        )

    if not plan.preemptible and not caps.supports_preemptible:
        # provider can't honor a non-preemptible request meaningfully; informational
        out.append(
            Violation(
                code="preemptible_unsupported", field="preemptible", severity="warn",
                message="provider does not model preemptible execution",
            )
        )

    return out
