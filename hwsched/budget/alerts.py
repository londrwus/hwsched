"""Proactive budget alerts + conservative-mode helper (docs/05, docs/08 B1).

Pure and I/O-free: given ledger snapshots these decide which alert thresholds were
crossed and whether spend has entered the *conservative band* (>= the top threshold,
0.95 by default). The runner, dispatcher and recurring scheduler call these so a
threshold crossing surfaces on the *next* command -- not only when the user runs
``budget``. Conservative mode then clamps planning (force ``min_cost``, no GPU/LLM
upgrades) and defers low-priority queued work to the next budget reset (docs/08 B1).

Crossings are computed from a *before -> after* fraction transition, so with monotonic
spend each threshold fires exactly once over the month -- the "one-time alert" the
backlog asks for, achieved without persisting an alerted-set (no I/O).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from hwsched.store.base import LedgerState

# Fraction of the monthly budget at/above which the system gets conservative. Kept as a
# module default so the pure helpers stand alone; the config value (``budget
# .conservative_fraction``) is threaded in by the runner/dispatcher.
DEFAULT_CONSERVATIVE_FRACTION = 0.95


@dataclass(frozen=True)
class BudgetAlert:
    """One threshold crossing. ``conservative`` marks the top band (>= 95%)."""

    threshold: float  # e.g. 0.8
    used_fraction: float  # the fraction that tripped it
    remaining_usd: float
    conservative: bool

    @property
    def message(self) -> str:
        tail = " -- conservative mode (min_cost, no GPU/LLM upgrades)" if self.conservative else ""
        return (
            f"BUDGET ALERT: past {self.threshold:.0%} of the monthly budget "
            f"({self.used_fraction:.0%} used, ${self.remaining_usd:.2f} left){tail}"
        )


def crossed_thresholds(
    before_fraction: float, after_fraction: float, thresholds: Iterable[float]
) -> list[float]:
    """Thresholds newly crossed going ``before -> after`` (``before < t <= after``).

    Ascending. With monotonically increasing spend, each threshold is reported exactly
    once across the month, so callers need not remember which alerts already fired.
    """
    return sorted(t for t in thresholds if before_fraction < t <= after_fraction + 1e-12)


def alerts_for_transition(
    before: LedgerState | float,
    after: LedgerState,
    thresholds: Iterable[float],
    *,
    conservative_fraction: float = DEFAULT_CONSERVATIVE_FRACTION,
) -> list[BudgetAlert]:
    """Alerts for the thresholds crossed between two ledger snapshots (or a prior fraction)."""
    before_frac = before if isinstance(before, (int, float)) else before.used_fraction
    after_frac = after.used_fraction
    return [
        BudgetAlert(
            threshold=t,
            used_fraction=after_frac,
            remaining_usd=after.remaining,
            conservative=t >= conservative_fraction,
        )
        for t in crossed_thresholds(before_frac, after_frac, thresholds)
    ]


def standing_alerts(
    ledger: LedgerState,
    thresholds: Iterable[float],
    *,
    conservative_fraction: float = DEFAULT_CONSERVATIVE_FRACTION,
) -> list[BudgetAlert]:
    """Every threshold *currently* exceeded -- for state-report commands (``budget``,
    ``schedule tick``) that have no meaningful before-state."""
    frac = ledger.used_fraction
    return [
        BudgetAlert(
            threshold=t,
            used_fraction=frac,
            remaining_usd=ledger.remaining,
            conservative=t >= conservative_fraction,
        )
        for t in sorted(thresholds)
        if frac >= t
    ]


def is_conservative(
    ledger: LedgerState, *, conservative_fraction: float = DEFAULT_CONSERVATIVE_FRACTION
) -> bool:
    """True once spend + committed reach the conservative band (docs/08 B1)."""
    return ledger.used_fraction >= conservative_fraction
