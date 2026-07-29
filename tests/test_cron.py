"""Cron + period evaluation unit tests (docs/06 section 3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hwsched.scheduler.cron import (
    CronError,
    fires_between,
    is_cron,
    next_fire,
    parse_period,
)

T0 = datetime(2026, 7, 24, 10, 15, 30, tzinfo=UTC)  # a Friday


def test_is_cron_vs_period():
    assert is_cron("0 8 * * *")
    assert not is_cron("6h")


@pytest.mark.parametrize(
    ("token", "delta"),
    [("30s", timedelta(seconds=30)), ("15m", timedelta(minutes=15)),
     ("6h", timedelta(hours=6)), ("1d", timedelta(days=1)), ("1w", timedelta(weeks=1))],
)
def test_parse_period(token, delta):
    assert parse_period(token) == delta


@pytest.mark.parametrize("bad", ["6x", "h", "0h", "-3h", "abc"])
def test_parse_period_rejects_garbage(bad):
    with pytest.raises(CronError):
        parse_period(bad)


def test_next_fire_period_adds_delta():
    assert next_fire("6h", T0) == T0 + timedelta(hours=6)


def test_next_fire_every_minute():
    # strictly after T0 (10:15:30) -> 10:16:00
    assert next_fire("* * * * *", T0) == datetime(2026, 7, 24, 10, 16, tzinfo=UTC)


def test_next_fire_daily_at_eight():
    # 08:00 already passed today -> tomorrow 08:00
    assert next_fire("0 8 * * *", T0) == datetime(2026, 7, 25, 8, 0, tzinfo=UTC)


def test_next_fire_same_day_later():
    assert next_fire("30 14 * * *", T0) == datetime(2026, 7, 24, 14, 30, tzinfo=UTC)


def test_next_fire_step_field():
    # */15 on the minute -> next quarter hour after 10:15:30 is 10:30
    assert next_fire("*/15 * * * *", T0) == datetime(2026, 7, 24, 10, 30, tzinfo=UTC)


def test_next_fire_day_of_week_monday():
    # T0 is Friday 2026-07-24; next Monday 09:00 is 2026-07-27
    assert next_fire("0 9 * * 1", T0) == datetime(2026, 7, 27, 9, 0, tzinfo=UTC)


def test_next_fire_first_of_month():
    assert next_fire("0 0 1 * *", T0) == datetime(2026, 8, 1, 0, 0, tzinfo=UTC)


def test_dom_and_dow_are_ored_when_both_restricted():
    # "1st OR Sunday" at 00:00. From T0 (Fri Jul 24), the next Sunday (Jul 26) comes
    # before the 1st (Aug 1).
    assert next_fire("0 0 1 * 0", T0) == datetime(2026, 7, 26, 0, 0, tzinfo=UTC)


def test_fires_between_counts_hourly():
    start = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)
    end = datetime(2026, 7, 24, 13, 0, tzinfo=UTC)
    fires = fires_between("0 * * * *", start, end)
    assert fires == [
        datetime(2026, 7, 24, 11, 0, tzinfo=UTC),
        datetime(2026, 7, 24, 12, 0, tzinfo=UTC),
        datetime(2026, 7, 24, 13, 0, tzinfo=UTC),
    ]


@pytest.mark.parametrize("bad", ["61 * * * *", "0 25 * * *", "0 0 0 * *", "0 0 * 13 *", "* * *"])
def test_bad_cron_raises(bad):
    with pytest.raises(CronError):
        next_fire(bad, T0)
