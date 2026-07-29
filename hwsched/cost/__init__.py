"""Cost estimator: ResourcePlan -> CostEstimate (provider pricing math)."""

from __future__ import annotations

from hwsched.cost.estimator import DEFAULT_TASK_TIME_S, estimate_cost

__all__ = ["estimate_cost", "DEFAULT_TASK_TIME_S"]
