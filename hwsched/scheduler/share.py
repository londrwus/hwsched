"""Fair share of the workspace container cap across concurrent jobs (docs/12 L3).

Problem (field): several clients fan out on ONE workspace (cap 100 containers). One big
job split into hundreds of small calls grabbed every container and the others queued
FIFO behind it; parallel jobs added no throughput. Per-task cost does not depend on
concurrency (container-seconds are the same), so an idle slot is pure lost wall time and
a hogged slot is someone else's lost wall time.

Fix: every job that is ACTUALLY RUNNING remote work holds a lease (a small JSON file per
process in a per-workspace directory). Its share is the max-min fair (water-filling)
level of the cap over the active leases: one job alone gets the whole cap, five equal jobs
get 20 each, and a job that declares ``want`` (it can use at most N containers) leaves the
rest to the others. Count jobs that play, not agents that are thinking or coding.

Leases die with their process (pid check) or after ``ttl_s``; orphan leases from killed
jobs would otherwise hold shares forever.

    from hwsched.scheduler.share import ShareBoard
    board = ShareBoard(workspace="my-profile")
    with board.lease("sweep-42", want=len(chunks)):
        width = board.share(want=len(chunks))     # spawn at most `width` calls at once

Process-local and dependency-free; works across unrelated processes on one machine.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULT_CAP = 100  # Modal Starter workspace container cap (hwsched/constants.py)
MIN_SHARE = 4
DEFAULT_TTL_S = 6 * 3600


def fair_level(demands: list[int], cap: int) -> float:
    """Max-min fair (water-filling) level: each job gets ``min(demand, level)`` and the
    allocations sum to ``cap`` (or every demand is met)."""
    ds = sorted(max(0, int(d)) for d in demands)
    left, n = float(cap), len(ds)
    for i, d in enumerate(ds):
        lvl = left / (n - i)
        if d >= lvl:
            return lvl
        left -= d
    return float(cap)  # every demand fits: nobody is limited


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    except OSError:
        return False
    return True


def _safe(name: str) -> str:
    return "".join(c for c in name if c.isalnum() or c in "-_") or "default"


class ShareBoard:
    """Lease directory for one workspace (container caps are per workspace/account)."""

    def __init__(
        self,
        workspace: str = "default",
        *,
        root: str | Path | None = None,
        cap: int | None = None,
        min_share: int = MIN_SHARE,
        ttl_s: float = DEFAULT_TTL_S,
    ) -> None:
        base = Path(root or os.environ.get("HWSCHED_LEASE_DIR") or ".hwsched_runs/leases")
        self.dir = base / _safe(workspace)
        self.cap = int(cap if cap is not None else os.environ.get("HWSCHED_CONTAINER_CAP", DEFAULT_CAP))
        self.min_share = min_share
        self.ttl_s = ttl_s

    # ------------------------------------------------------------------ #
    def active(self) -> list[dict[str, Any]]:
        """Live leases; dead or expired ones are removed on the way."""
        out: list[dict[str, Any]] = []
        if not self.dir.exists():
            return out
        now = time.time()
        for f in self.dir.glob("*.json"):
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if _alive(int(d.get("pid", 0))) and now - float(d.get("t", 0)) < self.ttl_s:
                d["_file"] = f.name
                out.append(d)
            else:
                f.unlink(missing_ok=True)
        return out

    def share(self, *, want: int | None = None, extra: int = 0) -> int:
        """Containers this job may use now (computed at call time; call it once at job
        start and size the fan-out to it). ``want`` caps the result at this job's own
        demand; ``extra`` counts jobs about to start with unlimited demand.

        ``HWSCHED_SHARE`` overrides (fixed share)."""
        fixed = os.environ.get("HWSCHED_SHARE")
        if fixed:
            return max(1, int(fixed))
        demands = [max(1, int(d.get("want") or self.cap)) for d in self.active()]
        demands += [self.cap] * max(0, extra)
        if not demands:
            demands = [self.cap]
        lvl = fair_level(demands, self.cap)
        mine = lvl if want is None else min(lvl, max(1, int(want)))
        return max(self.min_share, int(mine))

    def acquire(self, label: str, want: int | None = None) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        f = self.dir / f"{os.getpid()}-{time.time_ns()}.json"
        d: dict[str, Any] = {"pid": os.getpid(), "t": time.time(), "label": label[:80]}
        if want:
            d["want"] = max(1, int(want))
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(f)  # atomic: readers never see a half-written lease
        return f

    @staticmethod
    def release(lease_file: str | Path) -> None:
        Path(lease_file).unlink(missing_ok=True)

    @contextlib.contextmanager
    def lease(self, label: str, want: int | None = None) -> Iterator[Path]:
        """Hold while the job is running remote work."""
        f = self.acquire(label, want)
        try:
            yield f
        finally:
            self.release(f)

    def chunk_for(self, n_tasks: int, lo: int, hi: int | None = None) -> int:
        """Tasks per call so the job runs on ~share() containers (one call each), at
        least ``lo`` per call (cold start amortised), at most ``hi`` if given."""
        s = self.share()
        c = max(lo, -(-n_tasks // max(1, s)))
        return min(c, hi) if hi else c

    def status_lines(self) -> list[str]:
        act = self.active()
        lines = [f"cap {self.cap}, {len(act)} active job(s) -> share {self.share()} each"]
        now = time.time()
        for d in act:
            lines.append(
                f"  pid {d['pid']:<8} {now - float(d['t']):>6.0f}s  want {d.get('want', '-'):>4}  {d['label']}"
            )
        return lines
