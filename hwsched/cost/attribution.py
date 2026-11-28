"""Per-job billed container-seconds on a SHARED deployed service (docs/12 L2, L6).

Once several clients share one deployment (providers/service.py), a container serves
calls of many jobs. Charging a job "container uptime at return" bills it for everything
the container ever ran (field: the ledger ran 4.4x above the real bill, partly because
container-seconds were counted once per caller).

Rule: per container, a job pays for its own call spans, the short dispatch gaps between
two of its calls (<= ``gap_max_s``), the boot when ITS call started the container
(first call entered within ``boot_max_s`` of container start), and one scaledown window
after its last call. The remote function reports, per call, the container id and its
uptime at entry and exit:

    @app.function(...)
    def work(x):
        t_in = time.monotonic() - _BOOT   # _BOOT set at import (container start)
        ...
        return result, {"cid": os.environ.get("MODAL_TASK_ID"), "t_entry_uptime": t_in,
                        "t_exit_uptime": time.monotonic() - _BOOT}
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

BOOT_MAX_S = 60.0
GAP_MAX_S = 5.0


@dataclass(frozen=True)
class Billed:
    billed_s: float
    busy_s: float
    boot_s: float
    gap_s: float
    scaledown_s: float
    containers: int

    def usd(self, rate_per_container_s: float) -> float:
        return self.billed_s * rate_per_container_s

    @property
    def utilisation(self) -> float:
        return self.busy_s / self.billed_s if self.billed_s > 0 else 0.0


def job_billed(
    infos: Iterable[Mapping[str, float | str]],
    *,
    scaledown_s: float = 2.0,
    boot_max_s: float = BOOT_MAX_S,
    gap_max_s: float = GAP_MAX_S,
) -> Billed:
    """Container-seconds attributable to ONE job from its per-call infos
    (``{"cid", "t_entry_uptime", "t_exit_uptime"}``)."""
    by: dict[str, list[tuple[float, float]]] = {}
    for i in infos:
        by.setdefault(str(i["cid"]), []).append(
            (float(i["t_entry_uptime"]), float(i["t_exit_uptime"]))
        )
    busy = boot = gap = 0.0
    for spans in by.values():
        spans.sort()
        if spans[0][0] <= boot_max_s:
            boot += spans[0][0]
        for k, (a, e) in enumerate(spans):
            busy += max(0.0, e - a)
            if k:
                g = a - spans[k - 1][1]
                if 0 < g <= gap_max_s:
                    gap += g
    sd = scaledown_s * len(by)
    return Billed(busy + boot + gap + sd, busy, boot, gap, sd, len(by))
