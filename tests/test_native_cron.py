"""B2: native Modal cron cap tracking (docs/06 section 3, docs/08 C4).

The pure admission policy is stubbed with a count; the end-to-end path deploys native
crons through the runner (FakeProvider, whose Modal-derived caps set ``cron_limit=5``)
and asserts the 6th is refused and steered to the hwsched-managed scheduler.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import RecurringScheduler
from hwsched.scheduler.native_cron import evaluate_native_cron
from hwsched.scheduler.runner import OnDemandRunner
from hwsched.spec import JobSpec
from hwsched.spec.enums import JobState
from hwsched.store.sqlite import SqliteStore

CAP = 5


def _cron_spec(name: str, expr: str = "0 8 * * *") -> JobSpec:
    return JobSpec.model_validate(
        {"name": name, "entrypoint": "m:f", "workload": "param_sweep", "schedule": expr}
    )


def _runner(tmp_path) -> tuple[OnDemandRunner, SqliteStore]:
    store = SqliteStore(str(tmp_path / "n.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    return OnDemandRunner(HwschedConfig.defaults(), FakeProvider(), store=store), store


# --------------------------------------------------------------------------- #
# pure policy (stubbed count)
# --------------------------------------------------------------------------- #
def test_policy_allows_below_cap():
    d = evaluate_native_cron({"a", "b"}, "c", CAP)
    assert d.allowed and d.is_new and d.count_after == 3 and d.warning is None


def test_policy_warns_at_last_slots():
    d4 = evaluate_native_cron({"a", "b", "c"}, "d", CAP)  # -> 4/5
    assert d4.allowed and d4.warning and "4/5" in d4.warning
    d5 = evaluate_native_cron({"a", "b", "c", "d"}, "e", CAP)  # -> 5/5
    assert d5.allowed and d5.warning and "5/5" in d5.warning


def test_policy_refuses_sixth():
    d = evaluate_native_cron({"a", "b", "c", "d", "e"}, "f", CAP)
    assert d.allowed is False
    assert "limit reached" in d.message
    assert "schedule add" in d.message


def test_policy_redeploy_is_not_a_new_slot():
    # 'a' is already deployed at the cap -> redeploying it is allowed (update in place).
    d = evaluate_native_cron({"a", "b", "c", "d", "e"}, "a", CAP)
    assert d.allowed is True and d.is_new is False and d.count_after == CAP


# --------------------------------------------------------------------------- #
# end-to-end through the runner + store
# --------------------------------------------------------------------------- #
def test_deploying_native_crons_tracks_and_refuses_sixth(tmp_path):
    runner, store = _runner(tmp_path)
    for i in range(CAP):
        result = runner.run(_cron_spec(f"cron{i}"))
        assert result.status is JobState.succeeded
    assert len(store.list_native_crons()) == CAP

    # The 6th distinct native cron is refused (deferred), nothing deployed.
    refused = runner.run(_cron_spec("cron5"))
    assert refused.status is JobState.deferred
    assert "limit reached" in (refused.message or "")
    assert len(store.list_native_crons()) == CAP


def test_redeploying_same_cron_does_not_consume_a_slot(tmp_path):
    runner, store = _runner(tmp_path)
    for i in range(CAP):
        runner.run(_cron_spec(f"cron{i}"))
    # Re-running an already-deployed cron (force past idempotency) stays at the cap.
    again = runner.run(_cron_spec("cron0"), force=True)
    assert again.status is JobState.succeeded
    assert len(store.list_native_crons()) == CAP


def test_warns_when_approaching_cap(tmp_path):
    runner, _ = _runner(tmp_path)
    for i in range(3):
        runner.run(_cron_spec(f"cron{i}"))
    result = runner.run(_cron_spec("cron3"))  # the 4th -> warn
    assert any("4/5" in w for w in result.warnings)


def test_managed_schedule_fires_do_not_consume_native_slots(tmp_path):
    """A hwsched-managed schedule's per-fire runs are one-shot -- they must NOT register
    as native crons even though the parent spec has a `schedule` (docs/08 C4)."""
    store = SqliteStore(str(tmp_path / "m.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    sched = RecurringScheduler(HwschedConfig.defaults(), store)
    t0 = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)
    sched.add(_cron_spec("managed", "1h"), now=t0)
    sched.tick(now=t0 + timedelta(hours=1, minutes=1))

    entry = store.pending_entries()[0]
    assert entry.spec.schedule is None  # cleared on materialization
    from hwsched.scheduler import Dispatcher

    Dispatcher(HwschedConfig.defaults(), FakeProvider(), store).run_until_idle()
    assert store.list_native_crons() == []  # managed fires never deployed a native cron
