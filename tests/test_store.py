"""SqliteStore tests: run round-trip, history aggregation, ledger accounting,
commit/reconcile, idempotency lookup and list ordering.

Imports only the frozen contract (hwsched.spec / hwsched.store.base) and the module
under test, so it stands alone while sibling leaf modules are half-built.
"""

from __future__ import annotations

import pytest

from hwsched.spec import ResourcePlan, RunRecord
from hwsched.spec.enums import Device, Outcome
from hwsched.store.base import LedgerState, RunStore, current_billing_window
from hwsched.store.sqlite import SqliteStore


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def make_record(
    run_id: str,
    *,
    signature: str = "sig",
    outcome: Outcome = Outcome.succeeded,
    actual_cost_usd: float | None = None,
    n_tasks: int = 1,
    peak_mem_mib: float | None = None,
    cpu_util: float | None = None,
    gpu_util: float | None = None,
    duration_s: float | None = None,
    idempotency_key: str | None = None,
    handle_id: str | None = None,
    created_at: str | None = None,
    finished_at: str | None = None,
    plan: ResourcePlan | None = None,
) -> RunRecord:
    fields: dict[str, object] = {
        "id": run_id,
        "name": f"job-{run_id}",
        "signature": signature,
        "outcome": outcome,
        "actual_cost_usd": actual_cost_usd,
        "n_tasks": n_tasks,
        "peak_mem_mib": peak_mem_mib,
        "cpu_util": cpu_util,
        "gpu_util": gpu_util,
        "duration_s": duration_s,
        "idempotency_key": idempotency_key,
        "handle_id": handle_id,
        "plan": plan,
    }
    if created_at is not None:
        fields["created_at"] = created_at
    if finished_at is not None:
        fields["finished_at"] = finished_at
    return RunRecord(**fields)


def stamp(day: int) -> str:
    """Deterministic, lexicographically-orderable UTC timestamp in the current window."""
    window = current_billing_window()  # "YYYY-MM"
    return f"{window}-{day:02d}T00:00:00+00:00"


@pytest.fixture
def store(tmp_path) -> SqliteStore:
    return SqliteStore(str(tmp_path / "runs.db"), monthly_budget_usd=30.0, reserve_usd=3.0)


# --------------------------------------------------------------------------- #
# Construction / protocol
# --------------------------------------------------------------------------- #
def test_satisfies_runstore_protocol(store: SqliteStore) -> None:
    assert isinstance(store, RunStore)


def test_creates_parent_directory(tmp_path) -> None:
    nested = tmp_path / "deep" / "nested" / "runs.db"
    assert not nested.parent.exists()
    s = SqliteStore(str(nested))
    assert nested.parent.exists()
    s.record_run(make_record("r1"))
    assert s.get_run("r1") is not None


def test_in_memory_store_roundtrips() -> None:
    s = SqliteStore(":memory:")
    s.record_run(make_record("m1", actual_cost_usd=1.0))
    got = s.get_run("m1")
    assert got is not None
    assert got.id == "m1"


# --------------------------------------------------------------------------- #
# Round-trip
# --------------------------------------------------------------------------- #
def test_record_and_get_run_roundtrip(store: SqliteStore) -> None:
    plan = ResourcePlan(device=Device.gpu, gpu_type="L4", gpu_count=1, memory_mib=8192)
    rec = make_record(
        "r1",
        signature="abc",
        actual_cost_usd=2.5,
        peak_mem_mib=4096.0,
        cpu_util=0.6,
        gpu_util=0.3,
        duration_s=120.0,
        idempotency_key="key-1",
        plan=plan,
    )
    store.record_run(rec)
    got = store.get_run("r1")
    assert got is not None
    # Full pydantic round-trip through the JSON column, including the nested plan.
    assert got.model_dump() == rec.model_dump()
    assert got.plan is not None
    assert got.plan.gpu_type == "L4"


def test_get_missing_returns_none(store: SqliteStore) -> None:
    assert store.get_run("nope") is None


def test_record_run_upserts_by_id(store: SqliteStore) -> None:
    store.record_run(make_record("r1", actual_cost_usd=1.0, signature="v1"))
    store.record_run(make_record("r1", actual_cost_usd=9.0, signature="v2"))
    got = store.get_run("r1")
    assert got is not None
    assert got.actual_cost_usd == 9.0
    assert got.signature == "v2"
    assert len(store.list_runs(limit=100)) == 1  # still a single row


# --------------------------------------------------------------------------- #
# History aggregation
# --------------------------------------------------------------------------- #
def test_lookup_history_empty(store: SqliteStore) -> None:
    hist = store.lookup_history("missing")
    assert hist.n_runs == 0
    assert hist.has_data is False
    assert hist.p95_peak_mem_mib is None
    assert hist.mean_cpu_util is None
    assert hist.last_outcome is None


def test_lookup_history_p95_is_not_just_max(store: SqliteStore) -> None:
    # 20 samples => p95 index = ceil(0.95*20)-1 = 18 => the 19th value, not the max.
    for i in range(20):
        store.record_run(
            make_record(
                f"p{i}",
                signature="sigP",
                peak_mem_mib=float((i + 1) * 100),  # 100..2000
                duration_s=float(i + 1),  # 1..20
                cpu_util=0.5,
                created_at=stamp(i + 1),
            )
        )
    hist = store.lookup_history("sigP")
    assert hist.n_runs == 20
    assert hist.p95_peak_mem_mib == 1900.0  # index 18 of sorted 100..2000
    assert hist.p95_duration_s == 19.0
    assert hist.mean_cpu_util == pytest.approx(0.5)


def test_lookup_history_means_ignore_none(store: SqliteStore) -> None:
    # cpu_util present on 3/4; gpu_util present on 2/4.
    store.record_run(make_record("a", signature="sigM", cpu_util=0.5, gpu_util=None,
                                 actual_cost_usd=1.0, n_tasks=2, created_at=stamp(1)))
    store.record_run(make_record("b", signature="sigM", cpu_util=0.7, gpu_util=None,
                                 actual_cost_usd=2.0, n_tasks=2, created_at=stamp(2)))
    store.record_run(make_record("c", signature="sigM", cpu_util=None, gpu_util=0.2,
                                 actual_cost_usd=None, n_tasks=2, created_at=stamp(3)))
    store.record_run(make_record("d", signature="sigM", cpu_util=0.9, gpu_util=0.4,
                                 actual_cost_usd=3.0, n_tasks=3, outcome=Outcome.failed,
                                 created_at=stamp(4)))
    hist = store.lookup_history("sigM")
    assert hist.n_runs == 4
    assert hist.mean_cpu_util == pytest.approx((0.5 + 0.7 + 0.9) / 3)
    assert hist.mean_gpu_util == pytest.approx((0.2 + 0.4) / 2)
    # cost_per_task = actual_cost / n_tasks; None costs are skipped.
    # a: 1.0/2=0.5, b: 2.0/2=1.0, d: 3.0/3=1.0 -> mean 2.5/3
    assert hist.mean_cost_per_task_usd == pytest.approx((0.5 + 1.0 + 1.0) / 3)
    # last_outcome is the most-recently-created record (d, failed).
    assert hist.last_outcome == "failed"


def test_lookup_history_scoped_to_signature(store: SqliteStore) -> None:
    store.record_run(make_record("x", signature="A", peak_mem_mib=100.0))
    store.record_run(make_record("y", signature="B", peak_mem_mib=999.0))
    assert store.lookup_history("A").n_runs == 1
    assert store.lookup_history("A").p95_peak_mem_mib == 100.0


# --------------------------------------------------------------------------- #
# Ledger
# --------------------------------------------------------------------------- #
def test_ledger_sums_spend_and_remaining(store: SqliteStore) -> None:
    store.record_run(make_record("s1", actual_cost_usd=5.0, outcome=Outcome.succeeded))
    store.record_run(make_record("s2", actual_cost_usd=3.0, outcome=Outcome.failed))
    store.record_run(make_record("s3", actual_cost_usd=None))  # no cost -> ignored
    state = store.ledger_state()
    assert isinstance(state, LedgerState)
    assert state.window == current_billing_window()
    assert state.spent_this_month == pytest.approx(8.0)
    assert state.committed == pytest.approx(0.0)
    assert state.monthly_budget_usd == 30.0
    assert state.reserve_usd == 3.0
    # remaining = budget - spent - committed - reserve = 30 - 8 - 0 - 3
    assert state.remaining == pytest.approx(19.0)


def test_ledger_excludes_other_billing_windows(store: SqliteStore) -> None:
    # A run finished in a prior window must not count toward this month's spend (B6).
    store.record_run(make_record("old", actual_cost_usd=7.0, finished_at="2000-01-15T00:00:00+00:00"))
    store.record_run(make_record("new", actual_cost_usd=2.0))
    assert store.ledger_state().spent_this_month == pytest.approx(2.0)


def test_commit_then_reconcile_moves_committed_to_spent(store: SqliteStore) -> None:
    # Pre-existing settled spend.
    store.record_run(make_record("done", actual_cost_usd=8.0))
    # Commit an in-flight estimate.
    store.commit("job-x", 4.0)
    state = store.ledger_state()
    assert state.spent_this_month == pytest.approx(8.0)
    assert state.committed == pytest.approx(4.0)
    assert state.remaining == pytest.approx(30.0 - 8.0 - 4.0 - 3.0)  # 15.0

    # Reconcile-on-finish: commitment gone, actual cost booked.
    store.reconcile(make_record("job-x", actual_cost_usd=4.5))
    state = store.ledger_state()
    assert state.committed == pytest.approx(0.0)
    assert state.spent_this_month == pytest.approx(12.5)
    assert store.get_run("job-x") is not None


def test_commit_is_upsert(store: SqliteStore) -> None:
    store.commit("job-x", 4.0)
    store.commit("job-x", 6.0)  # replaces, not accumulates
    assert store.ledger_state().committed == pytest.approx(6.0)


def test_reconcile_matches_commitment_by_handle_id(store: SqliteStore) -> None:
    store.commit("handle-1", 5.0)
    assert store.ledger_state().committed == pytest.approx(5.0)
    # Record's id differs from the committed job_id, but handle_id matches.
    store.reconcile(make_record("run-1", handle_id="handle-1", actual_cost_usd=4.0))
    assert store.ledger_state().committed == pytest.approx(0.0)
    assert store.ledger_state().spent_this_month == pytest.approx(4.0)


# --------------------------------------------------------------------------- #
# Idempotency (D3)
# --------------------------------------------------------------------------- #
def test_completed_run_for_key_returns_succeeded_and_skips_failed(store: SqliteStore) -> None:
    store.record_run(make_record("ok", idempotency_key="k1", outcome=Outcome.succeeded,
                                 created_at=stamp(1)))
    store.record_run(make_record("bad", idempotency_key="k1", outcome=Outcome.failed,
                                 created_at=stamp(2)))
    got = store.completed_run_for_key("k1")
    assert got is not None
    assert got.id == "ok"


def test_completed_run_for_key_returns_most_recent_success(store: SqliteStore) -> None:
    store.record_run(make_record("old", idempotency_key="k1", outcome=Outcome.succeeded,
                                 created_at=stamp(1)))
    store.record_run(make_record("new", idempotency_key="k1", outcome=Outcome.succeeded,
                                 created_at=stamp(5)))
    got = store.completed_run_for_key("k1")
    assert got is not None
    assert got.id == "new"


def test_completed_run_for_key_missing_returns_none(store: SqliteStore) -> None:
    store.record_run(make_record("bad", idempotency_key="k1", outcome=Outcome.failed))
    assert store.completed_run_for_key("k1") is None
    assert store.completed_run_for_key("absent") is None


# --------------------------------------------------------------------------- #
# Listing
# --------------------------------------------------------------------------- #
def test_list_runs_is_most_recent_first_and_respects_limit(store: SqliteStore) -> None:
    store.record_run(make_record("r1", created_at=stamp(1)))
    store.record_run(make_record("r2", created_at=stamp(2)))
    store.record_run(make_record("r3", created_at=stamp(3)))
    ids = [r.id for r in store.list_runs()]
    assert ids == ["r3", "r2", "r1"]
    limited = store.list_runs(limit=2)
    assert [r.id for r in limited] == ["r3", "r2"]


def test_list_runs_empty(store: SqliteStore) -> None:
    assert store.list_runs() == []


# --------------------------------------------------------------------------- #
# Persistence across connections
# --------------------------------------------------------------------------- #
def test_data_persists_across_store_instances(tmp_path) -> None:
    path = str(tmp_path / "runs.db")
    s1 = SqliteStore(path)
    s1.record_run(make_record("r1", actual_cost_usd=2.0))
    s1.commit("c1", 1.0)
    s1.close()

    s2 = SqliteStore(path)
    assert s2.get_run("r1") is not None
    ledger = s2.ledger_state()
    assert ledger.spent_this_month == pytest.approx(2.0)
    assert ledger.committed == pytest.approx(1.0)
