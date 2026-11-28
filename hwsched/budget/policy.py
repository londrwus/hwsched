"""Budget policies learned the hard way (docs/12 L2, L5). Pure functions, no I/O except the
explicit override file in :class:`LaneCaps`.

* :func:`measured_unit_cost` -- size a reservation from what this kind of unit REALLY cost
  before (high quantile of settled history x a capped safety), not from a static worst case.
  Field: a static ceiling reserved ~$0.089 per build while builds settled at $0.004-0.010,
  so lane caps refused whole build batches and work fell back to slow local paths.
* :func:`priority_reserve` -- keep back the money that DECIDES things. Field: the account
  ran dry at ~$9.8/h of exploratory work and the final release reads were unfunded. Reserve
  = p75 of what the priority lanes measurably cost, clamped; only priority jobs may spend it.
* :class:`LaneCaps` -- per-lane and per-program caps with a RAISE-ONLY override file that is
  re-read at every check. Field: a program cap was an env var fixed at daemon start; five
  raises in two days never reached the running daemons. And the program sum covered all
  days and all accounts, so a run planned on a fresh account was charged with yesterday's
  account -- every refusal now states the cap's scope.
* :func:`pace` -- new batch cap = (left - reserve) / (running + new) / horizon, so N lanes
  launched together cannot each plan on the whole remaining credit.
* :func:`bill_to_estimate_ratio` -- the measured bill/estimate ratio; padding belongs in the
  forecast, not in the cut-off (field: caps checked against the x1.3-padded ledger cut 5 of
  22 runs at their decisive step while real money was left).
* :class:`WarnOnce` -- one warning per (account, limit, day), at 70% of any limit.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path


class CapExceeded(RuntimeError):
    """A lane / program / reserve limit refuses this reservation."""


# --------------------------------------------------------------------------- #
# measured per-unit reservation
# --------------------------------------------------------------------------- #
UNIT_SAFETY_MAX = 2.0


def measured_unit_cost(
    settled_per_unit: Iterable[float],
    ceiling: float,
    *,
    q: float = 0.9,
    safety: float = 1.5,
    min_samples: int = 20,
    window: int = 200,
) -> tuple[float, str]:
    """Per-unit reservation = ``q``-quantile of the last ``window`` settled per-unit costs
    x ``safety`` (capped at 2x), never above ``ceiling``. Too little history -> ``ceiling``
    (fail closed to the static estimate). Returns ``(usd_per_unit, why)``."""
    if ceiling <= 0:
        return ceiling, "ceiling<=0"
    safety = min(max(float(safety), 1.0), UNIT_SAFETY_MAX)
    xs = [float(x) for x in settled_per_unit if x is not None and x >= 0][-window:]
    if len(xs) < min_samples:
        return ceiling, f"{len(xs)} < {min_samples} settled samples: static ceiling"
    xs.sort()
    qv = xs[min(len(xs) - 1, int(q * len(xs)))]
    usd = min(ceiling, qv * safety)
    return usd, f"p{int(q * 100)} ${qv:.4f} x {safety:g} over {len(xs)} settles (ceiling ${ceiling:.4f})"


# --------------------------------------------------------------------------- #
# priority reserve
# --------------------------------------------------------------------------- #
def p75(xs: list[float]) -> float:
    ys = sorted(xs)
    return ys[max(0, -(-3 * len(ys) // 4) - 1)]  # nearest-rank


def priority_reserve(
    lane_totals: dict[str, float],
    *,
    classes: dict[str, str],
    fallback: dict[str, float],
    floor: float = 1.0,
    ceil: float = 6.0,
    min_lane_usd: float = 0.05,
) -> tuple[float, str]:
    """Reserve = sum over reserve classes of p75(total cost of past lanes in that class).

    ``classes`` maps a class name to a regex on lane names (e.g. ``{"release":
    "ship|release", "final": "final|stack"}``); a class with < 2 measured lanes uses
    ``fallback[class]``. Clamped to ``[floor, ceil]``. Returns ``(usd, why)``."""
    total, why = 0.0, []
    for cls, pat in classes.items():
        rx = re.compile(pat, re.I)
        xs = [u for lane, u in lane_totals.items() if u >= min_lane_usd and rx.search(lane)]
        if len(xs) >= 2:
            v = p75(xs)
            why.append(f"{cls} p75 ${v:.2f} of {len(xs)} lanes")
        else:
            v = float(fallback.get(cls, 0.0))
            why.append(f"{cls} fallback ${v:.2f} ({len(xs)} lanes)")
        total += v
    return min(ceil, max(floor, total)), " + ".join(why)


def check_reserve(usd: float, left: float, reserve: float, *, priority: bool, label: str) -> None:
    """Refuse a non-priority job whose estimate would eat into the reserve."""
    if priority:
        return
    if usd > left - reserve:
        raise CapExceeded(
            f"{label}: estimate ${usd:.2f} > ${max(0.0, left - reserve):.2f} = remaining "
            f"${left:.2f} minus the priority RESERVE ${reserve:.2f}; only priority jobs may "
            "spend it. Shrink the job or add credit."
        )


# --------------------------------------------------------------------------- #
# lane / program caps with a raise-only override re-read at every check
# --------------------------------------------------------------------------- #
@dataclass
class LaneCaps:
    """Caps per lane (one run / workflow) and per program (all lanes ``<program>-*``).

    ``override_path`` (JSON ``{"program_or_lane": usd}``) is read at EVERY check and may only
    RAISE a cap (a lower value is ignored), so a logged decision reaches running daemons
    without a restart and a typo can never silently starve them."""

    lane_caps: dict[str, float] = field(default_factory=dict)
    program_caps: dict[str, float] = field(default_factory=dict)
    override_path: str | Path | None = None
    scope: str = "all days, this account"  # stated in every refusal

    def _overrides(self) -> dict[str, float]:
        if not self.override_path:
            return {}
        try:
            data = json.loads(Path(self.override_path).read_text())
        except (OSError, ValueError):
            return {}
        out: dict[str, float] = {}
        if isinstance(data, dict):
            for k, v in data.items():
                try:
                    out[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
        return out

    def cap_for(self, key: str, base: float | None) -> float | None:
        ov = self._overrides().get(key)
        if base is None:
            return ov
        return max(base, ov) if ov is not None else base

    @staticmethod
    def program_of(lane: str) -> str:
        return lane.split("-", 1)[0] if "-" in lane else lane

    def check(self, lane: str, usd: float, spent_by_lane: dict[str, float]) -> None:
        """Raise :class:`CapExceeded` if ``usd`` more on ``lane`` breaks its lane or program cap."""
        lc = self.cap_for(lane, self.lane_caps.get(lane))
        if lc is not None:
            used = spent_by_lane.get(lane, 0.0)
            if used + usd > lc:
                raise CapExceeded(
                    f"lane {lane!r}: ${used:.2f} spent + ${usd:.2f} > lane cap ${lc:.2f} "
                    f"(scope: {self.scope})"
                )
        prog = self.program_of(lane)
        pc = self.cap_for(prog, self.program_caps.get(prog))
        if pc is not None:
            used = sum(u for k, u in spent_by_lane.items() if self.program_of(k) == prog)
            if used + usd > pc:
                raise CapExceeded(
                    f"program {prog!r}: ${used:.2f} spent over its lanes + ${usd:.2f} > program "
                    f"cap ${pc:.2f} (scope: {self.scope}; raise via {self.override_path or 'config'})"
                )


# --------------------------------------------------------------------------- #
# pacing and calibration
# --------------------------------------------------------------------------- #
@dataclass
class Pace:
    batch_cap: float
    blocked: bool
    why: str


def pace(
    left: float,
    *,
    reserve: float,
    running: int,
    new: int = 1,
    horizon_batches: float = 1.0,
    one_batch: float | None = None,
) -> Pace:
    """Cap for each NEW batch so ``running + new`` concurrent lanes cannot each plan on the
    whole remaining credit. ``horizon_batches`` > 1 spreads money over later rounds too.
    ``blocked`` when ``left - reserve`` is below one typical batch (``one_batch``)."""
    free = max(0.0, left - reserve)
    lanes = max(1, running + new)
    cap = free / lanes / max(1.0, horizon_batches)
    blocked = one_batch is not None and free < one_batch
    why = (
        f"(left ${left:.2f} - reserve ${reserve:.2f}) / {lanes} lanes / {max(1.0, horizon_batches):g}"
        + (f"; BLOCKED: free ${free:.2f} < one batch ${one_batch:.2f}" if blocked else "")
    )
    return Pace(cap, blocked, why)


def burn_rate(rows: Iterable[tuple[float, float]], *, window_s: float = 7200.0,
              now: float | None = None) -> float:
    """USD per hour over the last ``window_s`` from ``(ts, usd)`` rows."""
    now = time.time() if now is None else now
    s = sum(u for ts, u in rows if ts >= now - window_s)
    return s / (window_s / 3600.0)


def bill_to_estimate_ratio(billed: float, estimated: float, *, min_estimated: float = 5.0,
                           default: float = 0.5) -> float:
    """Measured bill / estimate over the same period, clamped to [0.1, 1.0]; ``default``
    until ``estimated`` is large enough to be a measurement."""
    if estimated < min_estimated or billed <= 0:
        return default
    return min(1.0, max(0.1, billed / estimated))


def runway_hours(left: float, burn_usd_h: float) -> float:
    return math.inf if burn_usd_h <= 0 else left / burn_usd_h


# --------------------------------------------------------------------------- #
# one warning per (account, limit, day)
# --------------------------------------------------------------------------- #
class WarnOnce:
    """Emit each (account, limit) warning at most once per UTC day, persisted on disk so
    many short-lived processes do not spam the same channel."""

    def __init__(self, path: str | Path, emit: Callable[[str], None], *, frac: float = 0.7) -> None:
        self.path = Path(path)
        self.emit = emit
        self.frac = frac

    def check(self, account: str, limit: str, used: float, cap: float) -> bool:
        if cap <= 0 or used < self.frac * cap:
            return False
        day = time.strftime("%Y-%m-%d", time.gmtime())
        key = f"{account}:{limit}:{day}"
        try:
            seen = json.loads(self.path.read_text())
        except (OSError, ValueError):
            seen = {}
        if not isinstance(seen, dict):
            seen = {}
        if key in seen:
            return False
        seen = {k: v for k, v in seen.items() if k.endswith(day)}
        seen[key] = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(seen))
        except OSError:
            pass
        self.emit(f"{account}: {limit} at {used / cap:.0%} (${used:.2f} of ${cap:.2f})")
        return True
