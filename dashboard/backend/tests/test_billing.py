"""Tests for the month-to-date billing window (dashboard/backend/modal_live.py).

Two regressions live here:

* Modal's *daily* billing report omits the current, still-open day, so a job run today
  contributed $0 to spend and never appeared in the breakdown. Today is now covered by
  an hourly window; Modal caps that at 7 days, hence the daily/hourly split.
* The split must not double-count. Cost correctness is a hard requirement in this repo
  (a $30 budget that hard-stops), so an interval appearing in both windows would be a
  real bug, not a rounding nit.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dashboard.backend.modal_live import _fetch_billing_rows  # noqa: E402


class _FakeTs:
    def __init__(self) -> None:
        self.dt: datetime | None = None

    def FromDatetime(self, dt: datetime) -> None:  # noqa: N802 -- protobuf spelling
        self.dt = dt


class _FakeReq:
    def __init__(self, resolution: str = "") -> None:
        self.resolution = resolution
        self.start_timestamp = _FakeTs()
        self.end_timestamp = _FakeTs()


class _FakeApiPb2:
    WorkspaceBillingReportRequest = _FakeReq


class _FakeInterval:
    def __init__(self, dt: datetime) -> None:
        self._dt = dt

    def ToDatetime(self, tzinfo=None):  # noqa: N802 -- protobuf spelling
        return self._dt.astimezone(tzinfo) if tzinfo else self._dt


class _FakeItem:
    def __init__(self, object_id: str, when: datetime, cost: float) -> None:
        self.object_id = object_id
        self.description = object_id
        self.environment_name = "main"
        self.interval = _FakeInterval(when)
        self.cost = str(cost)
        self.cost_by_resource = {"CPU": str(cost)}

    def HasField(self, _name: str) -> bool:  # noqa: N802 -- protobuf spelling
        return True


class _FakeReportMethod:
    def __init__(self, stub: _FakeStub) -> None:
        self._stub = stub

    def unary_stream(self, req: _FakeReq):
        self._stub.calls.append((req.resolution, req.start_timestamp.dt, req.end_timestamp.dt))
        items = self._stub.items_by_resolution.get(req.resolution, [])

        async def _gen():
            for item in items:
                yield item

        return _gen()


class _FakeStub:
    def __init__(self, items_by_resolution: dict[str, list[_FakeItem]]) -> None:
        self.items_by_resolution = items_by_resolution
        self.calls: list[tuple] = []
        self.WorkspaceBillingReport = _FakeReportMethod(self)


NOW = datetime(2026, 7, 24, 18, 30, tzinfo=UTC)
MONTH_START = datetime(2026, 7, 1, tzinfo=UTC)
# _fetch_billing_rows splits on the midnight 6 days back: 2026-07-18.
SPLIT = datetime(2026, 7, 18, tzinfo=UTC)


def _fetch(stub, prev=None):
    return asyncio.run(_fetch_billing_rows(stub, _FakeApiPb2, MONTH_START, NOW, prev))


def test_today_is_covered_by_the_hourly_window():
    stub = _FakeStub({
        "d": [_FakeItem("ap-old", datetime(2026, 7, 12, tzinfo=UTC), 0.01)],
        "h": [_FakeItem("ap-today", NOW.replace(minute=0), 0.25)],
    })
    rows, _daily, split = _fetch(stub)

    assert split == SPLIT
    resolutions = [c[0] for c in stub.calls]
    assert resolutions == ["d", "h"]
    # the hourly window must reach past "now", or the open hour is lost
    hourly_end = next(c[2] for c in stub.calls if c[0] == "h")
    assert hourly_end > NOW
    days = {r.interval_start.strftime("%Y-%m-%d") for r in rows}
    assert "2026-07-24" in days, "today must be billed"
    assert round(sum(r.cost for r in rows), 6) == 0.26


def test_overlapping_intervals_are_not_double_counted():
    """Both windows returning the same day must still bill it once."""
    dup_day = datetime(2026, 7, 19, tzinfo=UTC)  # after the split -> hourly owns it
    stub = _FakeStub({
        "d": [
            _FakeItem("ap-a", datetime(2026, 7, 12, tzinfo=UTC), 0.01),
            _FakeItem("ap-dup", dup_day, 0.50),  # daily also reports it: must be dropped
        ],
        "h": [_FakeItem("ap-dup", dup_day, 0.50)],
    })
    rows, _daily, _split = _fetch(stub)

    assert round(sum(r.cost for r in rows), 6) == 0.51, "0.50 counted twice would be 1.01"


def test_closed_days_are_reused_instead_of_refetched():
    """The daily half covers finished days; refetching it every cycle wastes a
    rate-limited RPC for data that cannot change."""
    stub = _FakeStub({
        "d": [_FakeItem("ap-old", datetime(2026, 7, 12, tzinfo=UTC), 0.01)],
        "h": [_FakeItem("ap-today", NOW.replace(minute=0), 0.25)],
    })
    rows1, daily1, split1 = _fetch(stub)
    assert [c[0] for c in stub.calls] == ["d", "h"]

    from dashboard.backend.modal_live import _BillingEntry

    prev = _BillingEntry(rows=rows1, ok=True, error=None, fetched_at=0.0,
                         daily=daily1, daily_split=split1)
    rows2, _daily2, _split2 = _fetch(stub, prev)

    assert [c[0] for c in stub.calls] == ["d", "h", "h"], "second pass must skip the daily call"
    assert round(sum(r.cost for r in rows2), 6) == 0.26, "reused days still count"


def test_early_in_the_month_skips_the_daily_call_entirely():
    """When the whole month fits in the 7-day hourly window there is nothing to split."""
    now = datetime(2026, 7, 3, 9, 0, tzinfo=UTC)
    stub = _FakeStub({"h": [_FakeItem("ap-x", datetime(2026, 7, 2, tzinfo=UTC), 0.02)]})
    rows, daily, split = asyncio.run(
        _fetch_billing_rows(stub, _FakeApiPb2, MONTH_START, now, None)
    )
    assert [c[0] for c in stub.calls] == ["h"]
    assert daily == []
    assert split == MONTH_START
    assert round(sum(r.cost for r in rows), 6) == 0.02


def test_hourly_span_stays_within_modals_seven_day_limit():
    """Modal rejects hourly reports spanning more than 7 days."""
    stub = _FakeStub({"d": [], "h": []})
    _fetch(stub)
    _res, h_start, h_end = next(c for c in stub.calls if c[0] == "h")
    assert h_end - h_start <= timedelta(days=7)
