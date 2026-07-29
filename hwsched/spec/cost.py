"""CostEstimate -- output of the cost estimator (docs/05).

A range, never a point: ``(low, expected, high)``. The budget guard compares
against ``high`` (conservative). ``breakdown`` attributes spend to gpu/cpu/mem/overhead.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class CostBreakdown(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    gpu: float = 0.0
    cpu: float = 0.0
    mem: float = 0.0
    overhead: float = 0.0  # cold start, data upload/egress, keep-warm idle

    @property
    def total(self) -> float:
        return self.gpu + self.cpu + self.mem + self.overhead


class CostEstimate(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    low: float
    expected: float
    high: float
    breakdown: CostBreakdown = Field(default_factory=CostBreakdown)
    duration_s: float = 0.0
    currency: str = "usd"
    assumptions: list[str] = Field(default_factory=list)
    from_history: bool = False  # True when measured $/task drove the estimate

    def one_line(self) -> str:
        return f"${self.low:.2f} / ${self.expected:.2f} / ${self.high:.2f} (low/exp/high)"
