"""Live-bill reconciliation + budget policies (docs/12 L2, L5)."""

from __future__ import annotations

import json

import pytest

from hwsched.budget.billing import BillReader, reconcile
from hwsched.budget.policy import (
    CapExceeded,
    LaneCaps,
    WarnOnce,
    bill_to_estimate_ratio,
    burn_rate,
    check_reserve,
    measured_unit_cost,
    pace,
    priority_reserve,
    runway_hours,
)
from hwsched.store.base import LedgerState


def _ledger(spent=2.0, committed=1.0):
    return LedgerState(window="2026-11", monthly_budget_usd=30.0, reserve_usd=3.0,
                       spent_this_month=spent, committed=committed)


def test_bill_reader_caches_and_sums_past_plus_today(tmp_path):
    calls = []

    def fetch(start, end):
        calls.append((start, end))
        return 5.0 if end else 1.25

    r = BillReader(fetch, cache_path=tmp_path / "c.json", account="a")
    read = r.since("2000-01-01")
    assert read.ok and read.usd == pytest.approx(6.25) and read.source == "bill"
    again = r.since("2000-01-01")
    assert again.usd == pytest.approx(6.25) and again.source.startswith("bill (cached")
    assert len(calls) == 2  # second read served from cache


def test_unreadable_bill_is_loud_never_silent_zero(tmp_path):
    warnings = []

    def fetch(start, end):
        raise TimeoutError("billing API slow")

    r = BillReader(fetch, cache_path=tmp_path / "c.json", account="acct", warn=warnings.append)
    read = r.since("2026-11-01")
    assert not read.ok and read.usd is None
    assert "UNREADABLE" in warnings[0] and "LEDGER FALLBACK" in warnings[0]
    r.since("2026-11-01")
    assert len(warnings) == 1  # once per account and process
    rec = reconcile(_ledger(spent=2.0), read)
    assert rec.used == 2.0 and rec.source.startswith("LEDGER FALLBACK")


def test_reconcile_takes_max_and_scales_commitments(tmp_path):
    r = BillReader(lambda s, e: 9.0 if e is None else 0.0, cache_path=None)
    read = r.since("2099-01-01")  # start in the future -> today only
    rec = reconcile(_ledger(spent=2.0, committed=4.0), read, estimate_ratio=0.25)
    assert rec.used == 9.0 and rec.ledger.spent_this_month == 9.0
    assert rec.ledger.committed == pytest.approx(1.0)
    under = reconcile(_ledger(spent=12.0), read)  # ledger above the bill still wins
    assert under.used == 12.0
    floor = reconcile(_ledger(committed=4.0), read, estimate_ratio=0.0)
    assert floor.ledger.committed == pytest.approx(0.4)  # ratio clamped to >= 0.1


def test_measured_unit_cost():
    usd, why = measured_unit_cost([0.01] * 5, ceiling=0.09)
    assert usd == 0.09 and "static ceiling" in why
    hist = [0.004 + 0.0001 * i for i in range(60)]
    usd, why = measured_unit_cost(hist, ceiling=0.09)
    assert 0.004 < usd < 0.02 and "p90" in why
    assert measured_unit_cost(hist, ceiling=0.09, safety=10)[0] <= 2 * max(hist)  # safety capped at 2x
    assert measured_unit_cost([1.0] * 30, ceiling=0.5)[0] == 0.5  # never above the ceiling


def test_priority_reserve_and_check():
    totals = {"release-1": 2.0, "release-2": 4.0, "release-3": 3.0, "explore-9": 50.0, "final-a": 0.01}
    usd, why = priority_reserve(totals, classes={"release": "release", "final": "final"},
                                fallback={"release": 1.0, "final": 0.5})
    assert usd == pytest.approx(4.5)  # p75(2,3,4)=4 + final fallback 0.5 (tiny lane ignored)
    assert "fallback" in why
    check_reserve(5.0, left=10.0, reserve=4.5, priority=False, label="x")
    with pytest.raises(CapExceeded):
        check_reserve(6.0, left=10.0, reserve=4.5, priority=False, label="x")
    check_reserve(9.0, left=10.0, reserve=4.5, priority=True, label="x")


def test_lane_caps_raise_only_override_reread_each_check(tmp_path):
    ov = tmp_path / "caps.json"
    caps = LaneCaps(lane_caps={"rl-run1": 10.0}, program_caps={"rl": 8.0}, override_path=ov)
    spent = {"rl-run1": 4.0, "rl-run2": 3.0}
    caps.check("rl-run1", 0.5, spent)
    with pytest.raises(CapExceeded, match="program 'rl'"):
        caps.check("rl-run1", 1.5, spent)
    ov.write_text(json.dumps({"rl": 20.0, "rl-run1": 1.0}))  # raise program, try to LOWER lane
    caps.check("rl-run1", 0.9, spent)  # program raise reached the running checker
    with pytest.raises(CapExceeded, match="lane 'rl-run1'.*scope"):
        caps.check("rl-run1", 6.5, spent)  # lowering ignored: lane cap still 10.0


def test_pace_and_rates():
    p = pace(20.0, reserve=4.0, running=3, new=1)
    assert p.batch_cap == pytest.approx(4.0) and not p.blocked
    assert pace(5.0, reserve=4.0, running=0, one_batch=2.0).blocked
    assert burn_rate([(0, 1.0), (3600, 2.0), (7000, 1.0)], now=7200) == pytest.approx(2.0)
    assert bill_to_estimate_ratio(48.0, 108.0) == pytest.approx(48 / 108)
    assert bill_to_estimate_ratio(1.0, 2.0) == 0.5  # too little estimate: default
    assert runway_hours(10, 0) == float("inf")


def test_warn_once_per_day(tmp_path):
    got = []
    w = WarnOnce(tmp_path / "w.json", got.append, frac=0.7)
    assert not w.check("a", "credit", 6.0, 10.0)
    assert w.check("a", "credit", 7.5, 10.0)
    assert not w.check("a", "credit", 9.0, 10.0)
    assert w.check("a", "daily", 8.0, 10.0)
    assert len(got) == 2
